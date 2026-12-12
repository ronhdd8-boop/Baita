"""
Baita listings engine, shared by the API (main.py) and the importer (scraper.py).

- the listings schema and its migrations
- Tel Aviv neighbourhoods, and how any source's name maps onto them
- saving a listing (new or updated) and knowing whether it is new
- the alerts: every new listing is matched against each member's search,
  and a push notification goes to their phone (Expo push service)
"""
import os
import re
import json
import hashlib
import threading
import urllib.request
from datetime import date

import psycopg2
import psycopg2.extras

DATABASE_URL = os.environ.get("DATABASE_URL")


def get_db():
    # All times are stored in UTC, whatever the database's own setting
    return psycopg2.connect(DATABASE_URL, options="-c timezone=UTC")


# ── NEIGHBOURHOODS ──────────────────────────────────────────────────────
# The canonical names are the ones members pick in their search (account.html).
# Each one lists the names sources use for it, in English and Hebrew.
HOODS = [
    ("Florentin", "פלורנטין", ["florentin", "פלורנטין"]),
    ("Lev Ha'ir", "לב העיר", ["lev hair", "lev ha'ir", "lev hair", "lev tel aviv", "city center", "לב העיר", "לב תל אביב", "רוטשילד", "rothschild",
                               "כרם", "שינקין", "sheinkin", "אלנבי", "allenby", "בית ספר", "גן מאיר"]),
    ("Neve Tzedek", "נווה צדק", ["neve tzedek", "neve tsedek", "נווה צדק", "נוה צדק"]),
    ("Old North", "הצפון הישן", ["old north", "הצפון הישן", "צפון ישן", "הצפון הישן - צפון", "הצפון הישן - דרום", "הצפון הישן-צפון",
                                 "הצפון הישן-דרום", "basel", "בזל", "gordon", "גורדון", "dizengoff", "דיזנגוף", "כיכר המדינה הישנה"]),
    ("New North", "הצפון החדש", ["new north", "הצפון החדש", "צפון חדש", "הצפון החדש - צפון", "הצפון החדש - דרום", "הצפון החדש-סביבת ככר המדינה",
                                 "ככר המדינה", "כיכר המדינה", "kikar hamedina", "בבלי"]),
    ("Jaffa", "יפו", ["jaffa", "yafo", "יפו", "יפו העתיקה", "עג'מי", "עגמי", "ajami", "יפו ד", "יפו ג", "יפו א", "יפו ב", "נוגה", "noga",
                      "צהלון", "שיכוני חסכון", "גבעת עליה", "גבעת התמרים", "לב יפו", "jaffa port"]),
    ("Kerem HaTeimanim", "כרם התימנים", ["kerem hateimanim", "kerem hatemanim", "כרם התימנים", "kerem"]),
    ("Montefiore", "מונטיפיורי", ["montefiore", "מונטיפיורי", "מונטיפיורי - הרכבת", "sarona", "שרונה"]),
    ("Ramat Aviv", "רמת אביב", ["ramat aviv", "רמת אביב", "רמת אביב החדשה", "רמת אביב ג", "אוניברסיטה", "נווה אביבים", "neve avivim", "אפקה", "afeka"]),
    ("Bavli", "בבלי", ["bavli", "בבלי"]),
    ("Yad Eliyahu", "יד אליהו", ["yad eliyahu", "יד אליהו", "ביצרון", "bitzaron", "נחלת יצחק", "nahalat yitzhak"]),
    ("Shapira", "שפירא", ["shapira", "שפירא", "נווה שאנן", "neve shaanan", "התקווה", "hatikva", "קרית שלום", "kiryat shalom"]),
]
HOOD_NAMES = [h[0] for h in HOODS]


def _norm(s):
    s = (s or "").lower().replace("–", "-").replace("׳", "'").replace("״", '"')
    return re.sub(r"\s+", " ", s).strip()


def canonical_hood(*names):
    """Maps whatever names a source gives (neighbourhood, street, area) to one of HOODS, or ''."""
    for raw in names:
        n = _norm(raw)
        if not n:
            continue
        # exact match first, then the longest alias found inside the text
        for canon, he, aliases in HOODS:
            if n in (_norm(canon), _norm(he)) or n in [_norm(a) for a in aliases]:
                return canon
        best, best_len = "", 0
        for canon, he, aliases in HOODS:
            for a in aliases + [canon, he]:
                a = _norm(a)
                if len(a) >= 4 and a in n and len(a) > best_len:
                    best, best_len = canon, len(a)
        if best:
            return best
    return ""


# ── SCHEMA ──────────────────────────────────────────────────────────────
MIGRATIONS = [
    """CREATE TABLE IF NOT EXISTS listings (id TEXT PRIMARY KEY, title TEXT, neighborhood TEXT, city TEXT, rooms FLOAT,
       floor INTEGER, sqm INTEGER, price INTEGER, source TEXT, url TEXT, description TEXT,
       created_at TIMESTAMP DEFAULT NOW(), updated_at TIMESTAMP DEFAULT NOW(), is_active BOOLEAN DEFAULT TRUE)""",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS hood TEXT",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS street TEXT",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS lat DOUBLE PRECISION",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS lng DOUBLE PRECISION",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS images TEXT",              # JSON list of URLs
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS available_from DATE",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS furnished BOOLEAN",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS pets BOOLEAN",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS balcony BOOLEAN",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS parking BOOLEAN",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS elevator BOOLEAN",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS mamad BOOLEAN",      # safe room in the flat
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS mamak BOOLEAN",      # safe room on the floor
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS miklat BOOLEAN",     # shelter in the building
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS owner_id TEXT",            # set when a member posted it on Baita
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS contact_name TEXT",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS contact_phone TEXT",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS is_agent BOOLEAN",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMP DEFAULT NOW()",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMP DEFAULT NOW()",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS price_drop_from INTEGER",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS alerted BOOLEAN DEFAULT FALSE",
    "CREATE INDEX IF NOT EXISTS listings_active_idx ON listings (is_active, first_seen_at DESC)",
    "CREATE INDEX IF NOT EXISTS listings_hood_idx ON listings (hood)",
    "CREATE INDEX IF NOT EXISTS listings_owner_idx ON listings (owner_id)",
    """CREATE TABLE IF NOT EXISTS listing_photos (id TEXT PRIMARY KEY, listing_id TEXT, pos INTEGER DEFAULT 0,
       mime TEXT, data BYTEA, created_at TIMESTAMP DEFAULT NOW())""",
    "CREATE INDEX IF NOT EXISTS listing_photos_l_idx ON listing_photos (listing_id)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS alerts_on BOOLEAN DEFAULT TRUE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS baiter_plan TEXT",            # 'owner' or 'agent' once premium
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS views INTEGER DEFAULT 0",
    "ALTER TABLE listings ADD COLUMN IF NOT EXISTS contacts INTEGER DEFAULT 0",
    """CREATE TABLE IF NOT EXISTS baiter_requests (user_id TEXT PRIMARY KEY, plan TEXT, created_at TIMESTAMP DEFAULT NOW())""",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS neighborhoods TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS budget_min INTEGER",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS budget_max INTEGER",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS rooms TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS move_in DATE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS lang TEXT",
    """CREATE TABLE IF NOT EXISTS push_tokens (token TEXT PRIMARY KEY, user_id TEXT, platform TEXT,
       created_at TIMESTAMP DEFAULT NOW(), last_seen_at TIMESTAMP DEFAULT NOW())""",
    "CREATE INDEX IF NOT EXISTS push_tokens_user_idx ON push_tokens (user_id)",
    """CREATE TABLE IF NOT EXISTS alert_log (user_id TEXT, listing_id TEXT, sent_at TIMESTAMP DEFAULT NOW(),
       PRIMARY KEY (user_id, listing_id))""",
    """CREATE TABLE IF NOT EXISTS scraper_runs (id SERIAL PRIMARY KEY, source TEXT, ok BOOLEAN, fetched INTEGER,
       new_count INTEGER, error TEXT, at TIMESTAMP DEFAULT NOW())""",
]


def migrate():
    """Runs every migration on its own, so one failure never blocks the others."""
    problems = []
    conn = get_db()
    conn.autocommit = True
    cur = conn.cursor()
    for sql in MIGRATIONS:
        try:
            cur.execute(sql)
        except Exception as e:
            problems.append(f"{sql[:60]}…: {e}")
    cur.close(); conn.close()
    for p in problems:
        print("Migration warning:", p)
    return problems


# ── SAVING ──────────────────────────────────────────────────────────────
def make_id(source, source_id):
    return hashlib.md5(f"{source}:{source_id}".encode()).hexdigest()


def upsert_listing(cur, l):
    """Saves a listing from any source. Returns 'new', 'price_drop' or 'seen'."""
    cur.execute("SELECT price FROM listings WHERE id = %s", (l["id"],))
    row = cur.fetchone()
    imgs = json.dumps(l.get("images") or [])[:8000]
    if row is None:
        cur.execute("""
            INSERT INTO listings (id, title, neighborhood, hood, street, city, rooms, floor, sqm, price, source, url, description,
                                  lat, lng, images, available_from, furnished, pets, balcony, parking, elevator, mamad, mamak, miklat,
                                  is_agent, contact_name, contact_phone, owner_id, is_active, first_seen_at, last_seen_at, alerted)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,TRUE,NOW(),NOW(),FALSE)
        """, (l["id"], l.get("title"), l.get("neighborhood"), l.get("hood") or canonical_hood(l.get("neighborhood"), l.get("street")),
              l.get("street"), l.get("city") or "Tel Aviv", l.get("rooms"), l.get("floor"), l.get("sqm"), l.get("price"),
              l.get("source"), l.get("url"), (l.get("description") or "")[:4000], l.get("lat"), l.get("lng"), imgs,
              l.get("available_from"), l.get("furnished"), l.get("pets"), l.get("balcony"), l.get("parking"),
              l.get("elevator"), l.get("mamad"), l.get("mamak"), l.get("miklat"), l.get("is_agent"), l.get("contact_name"), l.get("contact_phone"),
              l.get("owner_id")))
        return "new"
    old_price = row[0]
    drop = bool(old_price and l.get("price") and l["price"] < old_price)
    cur.execute("""UPDATE listings SET price = COALESCE(%s, price), images = CASE WHEN %s <> '[]' THEN %s ELSE images END,
                   price_drop_from = CASE WHEN %s THEN %s ELSE price_drop_from END,
                   last_seen_at = NOW(), updated_at = NOW(), is_active = TRUE WHERE id = %s""",
                (l.get("price"), imgs, imgs, drop, old_price, l["id"]))
    return "price_drop" if drop else "seen"


# ── ALERTS ──────────────────────────────────────────────────────────────
def _rooms_ok(wanted, rooms):
    """wanted is the member's pick, like '2,2.5,3' or '5+'. No pick means any."""
    picks = [w.strip() for w in (wanted or "").split(",") if w.strip()]
    if not picks or rooms is None:
        return True
    for w in picks:
        if w.endswith("+"):
            try:
                if rooms >= float(w[:-1]): return True
            except ValueError: pass
        else:
            try:
                if abs(rooms - float(w)) < 0.01: return True
            except ValueError: pass
    return False


def matches(user, l):
    hoods = [canonical_hood(h) or h.strip() for h in (user.get("neighborhoods") or "").split(",") if h.strip()]
    if hoods and (l.get("hood") or "") not in hoods:
        return False
    price = l.get("price")
    if price:
        if user.get("budget_max") and price > user["budget_max"] * 1.05:   # a little margin: people stretch
            return False
        if user.get("budget_min") and price < user["budget_min"]:
            return False
    if not _rooms_ok(user.get("rooms"), l.get("rooms")):
        return False
    mi, af = user.get("move_in"), l.get("available_from")
    if mi and af and isinstance(af, date) and abs((af - mi).days) > 45:
        return False
    return True


def _push_text(l, he, kind):
    hood_he = {h[0]: h[1] for h in HOODS}
    hood = (hood_he.get(l.get("hood")) if he else l.get("hood")) or l.get("neighborhood") or ("תל אביב" if he else "Tel Aviv")
    bits = []
    if l.get("rooms"): bits.append(f"{l['rooms']:g} {'חד׳' if he else 'rooms'}")
    if l.get("sqm"): bits.append(f"{l['sqm']} {'מ״ר' if he else 'm²'}")
    if l.get("price"): bits.append(f"₪{l['price']:,}")
    if kind == "price_drop":
        title = f"ירידת מחיר · {hood}" if he else f"Price drop · {hood}"
    else:
        title = f"חדש ב{hood}" if he else f"New in {hood}"
    return title, " · ".join(bits)


def send_push(tokens, title, body, data):
    """Expo push service: one call for up to 100 phones. Bad tokens are dropped."""
    if not tokens:
        return
    msgs = [{"to": t, "title": title, "body": body, "data": data, "sound": "default", "priority": "high",
             "channelId": "alerts"} for t in tokens]
    for i in range(0, len(msgs), 100):
        try:
            req = urllib.request.Request("https://exp.host/--/api/v2/push/send",
                                         data=json.dumps(msgs[i:i + 100]).encode(),
                                         headers={"Content-Type": "application/json", "Accept": "application/json",
                                                  "User-Agent": "Baita/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                res = json.loads(r.read().decode() or "{}")
            dead = [msgs[i + j]["to"] for j, t in enumerate(res.get("data") or [])
                    if t.get("status") == "error" and (t.get("details") or {}).get("error") == "DeviceNotRegistered"]
            if dead:
                conn = get_db(); cur = conn.cursor()
                cur.execute("DELETE FROM push_tokens WHERE token = ANY(%s)", (dead,))
                conn.commit(); cur.close(); conn.close()
        except Exception as e:
            print(f"Push error: {e}")


def alert_for(listing_ids, kind="new"):
    """Finds every member whose search fits these listings and pings them, once per listing."""
    if not listing_ids:
        return 0
    sent = 0
    try:
        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM listings WHERE id = ANY(%s) AND is_active = TRUE", (list(listing_ids),))
        listings = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT u.id, u.lang, u.neighborhoods, u.budget_min, u.budget_max, u.rooms, u.move_in,
                              array_agg(p.token) AS tokens
                       FROM users u JOIN push_tokens p ON p.user_id = u.id
                       WHERE COALESCE(u.alerts_on, TRUE) GROUP BY u.id""")
        users = [dict(r) for r in cur.fetchall()]
        for l in listings:
            for u in users:
                if l.get("owner_id") == u["id"] or not matches(u, l):
                    continue
                cur.execute("INSERT INTO alert_log (user_id, listing_id) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING user_id",
                            (u["id"], l["id"]))
                if kind == "new" and not cur.fetchone():
                    continue   # already told about this one
                title, body = _push_text(l, u.get("lang") == "he", kind)
                send_push(u["tokens"], title, body, {"listing_id": l["id"], "kind": kind})
                sent += 1
            cur.execute("UPDATE listings SET alerted = TRUE WHERE id = %s", (l["id"],))
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print(f"Alert error: {e}")
    return sent


def alert_later(listing_ids, kind="new"):
    threading.Thread(target=alert_for, args=(list(listing_ids), kind), daemon=True).start()
