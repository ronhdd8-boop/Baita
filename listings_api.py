"""
Baita app API, version 1: listings, posting a flat, photos, alerts settings, push tokens.
Mounted by main.py under /v1. Every call that changes something needs a signed-in member.
"""
import os
import re
import json
import base64
import hashlib
import secrets
from datetime import date
from typing import Optional, List

import psycopg2.extras
from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel

import engine

router = APIRouter(prefix="/v1")
PUBLIC_API_URL = os.environ.get("PUBLIC_API_URL", "https://baita.onrender.com").rstrip("/")
FREE_ACTIVE = 2   # flats a free poster can have online at once; Baiters have no limit


# ── WHO IS CALLING ──────────────────────────────────────────────────────
def member(authorization: Optional[str], required=True):
    token = authorization.replace("Bearer ", "").strip() if authorization else ""
    user = None
    if token and len(token) <= 200:
        try:
            conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute("""SELECT id, full_name, email, whatsapp, role, lang, neighborhoods, budget_min, budget_max, rooms, move_in,
                                  COALESCE(alerts_on, TRUE) AS alerts_on, baiter_plan
                           FROM users WHERE session_token = %s AND (session_expires_at IS NULL OR session_expires_at > NOW())""",
                        (hashlib.sha256(token.encode()).hexdigest(),))
            row = cur.fetchone(); cur.close(); conn.close()
            user = dict(row) if row else None
        except Exception as e:
            print(f"Auth error: {e}")
    if required and not user:
        raise HTTPException(status_code=401, detail="Please sign in")
    return user


def _card(r, full=False):
    """What the app shows for a listing. Contact details only on the full view, and only for members."""
    try:
        imgs = json.loads(r.get("images") or "[]")
    except ValueError:
        imgs = []
    out = {
        "id": r["id"], "title": r.get("title"), "hood": r.get("hood") or "", "neighborhood": r.get("neighborhood"),
        "street": r.get("street"), "rooms": r.get("rooms"), "sqm": r.get("sqm"), "floor": r.get("floor"),
        "price": r.get("price"), "price_drop_from": r.get("price_drop_from"), "source": r.get("source"),
        "images": imgs[:12] if full else imgs[:1], "lat": r.get("lat"), "lng": r.get("lng"),
        "available_from": r["available_from"].isoformat() if r.get("available_from") else None,
        "features": {k: r.get(k) for k in ("furnished", "pets", "balcony", "parking", "elevator", "mamad", "mamak", "miklat") if r.get(k) is not None},
        "is_agent": bool(r.get("is_agent")), "posted_on_baita": bool(r.get("owner_id")),
        "by_baiter": bool(r.get("by_baiter")),
        "first_seen_at": (r.get("first_seen_at") or r.get("created_at")).isoformat() + "Z" if (r.get("first_seen_at") or r.get("created_at")) else None,
    }
    if full:
        out["description"] = r.get("description")
        out["url"] = r.get("url") if r.get("url") and r.get("url") != "#" else None
    return out


# ── LISTINGS ────────────────────────────────────────────────────────────
@router.get("/neighborhoods")
def neighborhoods():
    return {"neighborhoods": [{"name": h[0], "he": h[1]} for h in engine.HOODS]}


@router.get("/listings")
def list_listings(hoods: Optional[str] = None, min_price: Optional[int] = None, max_price: Optional[int] = None,
                  rooms_min: Optional[float] = None, rooms_max: Optional[float] = None, rooms: Optional[str] = None,
                  shelter: Optional[str] = None, available_by: Optional[str] = None,
                  furnished: Optional[bool] = None, pets: Optional[bool] = None, balcony: Optional[bool] = None,
                  parking: Optional[bool] = None, elevator: Optional[bool] = None, mamad: Optional[bool] = None,
                  no_agents: Optional[bool] = None, since: Optional[str] = None,
                  sort: str = "newest", limit: int = Query(30, le=60), offset: int = Query(0, ge=0)):
    q, p = ["is_active = TRUE"], []
    if hoods:
        names = [h for h in hoods.split(",") if h in engine.HOOD_NAMES]
        if names: q.append("hood = ANY(%s)"); p.append(names)
    if min_price: q.append("price >= %s"); p.append(min_price)
    if max_price: q.append("price <= %s"); p.append(max_price)
    if rooms_min: q.append("rooms >= %s"); p.append(rooms_min)
    if rooms_max: q.append("rooms <= %s"); p.append(rooms_max)
    for k, v in (("furnished", furnished), ("pets", pets), ("balcony", balcony), ("parking", parking), ("elevator", elevator), ("mamad", mamad)):
        if v: q.append(f"{k} = TRUE")
    if no_agents: q.append("COALESCE(is_agent, FALSE) = FALSE")
    if rooms:   # exact picks like "2,2.5,3" and "5+"
        ors = []
        for r in rooms.split(",")[:10]:
            try:
                if r.endswith("+"): ors.append("rooms >= %s"); p.append(float(r[:-1]))
                else: ors.append("rooms = %s"); p.append(float(r))
            except ValueError:
                pass
        if ors: q.append("(" + " OR ".join(ors) + ")")
    if shelter:  # any of: mamad (in the flat), mamak (on the floor), miklat (building), none
        ors = [f"{s} = TRUE" for s in shelter.split(",") if s in ("mamad", "mamak", "miklat")]
        if "none" in shelter.split(","):
            ors.append("(COALESCE(mamad, FALSE) = FALSE AND COALESCE(mamak, FALSE) = FALSE AND COALESCE(miklat, FALSE) = FALSE)")
        if ors: q.append("(" + " OR ".join(ors) + ")")
    if available_by:   # free to move in by that date (flats with no date count as available)
        try:
            q.append("(available_from IS NULL OR available_from <= %s)"); p.append(date.fromisoformat(available_by[:10]))
        except ValueError:
            q.pop()
    if since:
        q.append("COALESCE(first_seen_at, created_at) > %s::timestamptz"); p.append(since)
    order = {"newest": "COALESCE(first_seen_at, created_at) DESC", "price_asc": "price ASC NULLS LAST",
             "price_desc": "price DESC NULLS LAST"}.get(sort, "COALESCE(first_seen_at, created_at) DESC")
    where = " AND ".join(q)
    try:
        conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(f"SELECT COUNT(*) AS c FROM listings WHERE {where}", p)
        total = cur.fetchone()["c"]
        cur.execute(f"SELECT * FROM listings WHERE {where} ORDER BY {order} LIMIT %s OFFSET %s", p + [limit, offset])
        rows = cur.fetchall(); cur.close(); conn.close()
        return {"total": total, "listings": [_card(dict(r)) for r in rows]}
    except Exception as e:
        print(f"Listings error: {e}")
        raise HTTPException(status_code=500, detail="Could not load listings")


@router.get("/listings/{lid}")
def get_listing(lid: str, authorization: Optional[str] = Header(None)):
    me = member(authorization, required=False)
    conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""SELECT l.*, (u.baiter_plan IS NOT NULL) AS by_baiter FROM listings l LEFT JOIN users u ON u.id = l.owner_id
                   WHERE l.id = %s""", (lid[:64],))
    r = cur.fetchone()
    if r and not (me and r.get("owner_id") == me["id"]):
        cur.execute("UPDATE listings SET views = COALESCE(views, 0) + 1 WHERE id = %s", (lid[:64],))
        conn.commit()
    cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="Listing not found")
    r = dict(r)
    out = _card(r, full=True)
    out["is_active"] = r.get("is_active")
    out["mine"] = bool(me and r.get("owner_id") == me["id"])
    # Contact details of flats posted on Baita: members only, so scrapers and spammers don't harvest them
    if r.get("owner_id"):
        out["contact"] = {"name": r.get("contact_name"), "phone": r.get("contact_phone"), "owner_id": r.get("owner_id")} if me else "sign_in"
    return out


# ── POSTING A FLAT ──────────────────────────────────────────────────────
class ListingIn(BaseModel):
    title: Optional[str] = ""
    hood: str
    street: Optional[str] = ""
    price: int
    rooms: float
    sqm: Optional[int] = None
    floor: Optional[int] = None
    description: Optional[str] = ""
    available_from: Optional[str] = None
    furnished: Optional[bool] = None
    pets: Optional[bool] = None
    balcony: Optional[bool] = None
    parking: Optional[bool] = None
    elevator: Optional[bool] = None
    mamad: Optional[bool] = None
    mamak: Optional[bool] = None
    miklat: Optional[bool] = None
    contact_name: Optional[str] = ""
    contact_phone: Optional[str] = ""
    photos: Optional[List[str]] = None   # data:image/jpeg;base64,… (resized in the app)
    source_url: Optional[str] = None     # the Facebook post it came from, if shared


def _check(d: ListingIn):
    if d.hood not in engine.HOOD_NAMES:
        return "Pick a neighbourhood"
    if not (500 <= d.price <= 100000):
        return "Check the monthly rent"
    if not (1 <= d.rooms <= 12):
        return "Check the number of rooms"
    if d.sqm is not None and not (8 <= d.sqm <= 1000):
        return "Check the size"
    if d.photos and len(d.photos) > 10:
        return "10 photos at most"
    return ""


def _save_photos(cur, lid, photos):
    urls = []
    for i, ph in enumerate(photos or []):
        m = re.match(r"^data:(image/(?:jpeg|png|webp));base64,(.+)$", ph or "", re.S)
        if not m:
            continue
        try:
            raw = base64.b64decode(m.group(2), validate=True)
        except Exception:
            continue
        if len(raw) > 900_000:
            continue
        pid = secrets.token_hex(12)
        cur.execute("INSERT INTO listing_photos (id, listing_id, pos, mime, data) VALUES (%s,%s,%s,%s,%s)",
                    (pid, lid, i, m.group(1), psycopg2.Binary(raw)))
        urls.append(f"{PUBLIC_API_URL}/v1/photos/{pid}")
    return urls


def _fields(d: ListingIn, me):
    avail = None
    if d.available_from:
        try: avail = date.fromisoformat(d.available_from)
        except ValueError: pass
    title = (d.title or "").strip()[:90] or f"{d.rooms:g} rooms in {d.hood}"
    src = (d.source_url or "").strip()
    return {"title": title, "neighborhood": d.hood, "hood": d.hood, "street": (d.street or "").strip()[:80], "rooms": d.rooms,
            "sqm": d.sqm, "floor": d.floor, "price": d.price, "description": (d.description or "").strip()[:4000],
            "available_from": avail, "furnished": d.furnished, "pets": d.pets, "balcony": d.balcony, "parking": d.parking,
            "elevator": d.elevator, "mamad": d.mamad, "mamak": d.mamak, "miklat": d.miklat,
            "contact_name": (d.contact_name or me.get("full_name") or "").strip()[:60],
            "contact_phone": re.sub(r"[^0-9+]", "", d.contact_phone or me.get("whatsapp") or "")[:20],
            "url": src if src.startswith("https://") else None}


@router.post("/listings")
def post_listing(d: ListingIn, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    err = _check(d)
    if err:
        return {"success": False, "error": err}
    lid = secrets.token_hex(16)
    f = _fields(d, me)
    try:
        conn = engine.get_db(); cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM listings WHERE owner_id = %s AND first_seen_at > NOW() - INTERVAL '1 day'", (me["id"],))
        if cur.fetchone()[0] >= 10:
            cur.close(); conn.close()
            return {"success": False, "error": "You've posted a lot today. Try again tomorrow."}
        if not me.get("baiter_plan"):
            cur.execute("SELECT COUNT(*) FROM listings WHERE owner_id = %s AND is_active", (me["id"],))
            if cur.fetchone()[0] >= FREE_ACTIVE:
                cur.close(); conn.close()
                return {"success": False, "error": "baiter_needed"}
        f["images"] = _save_photos(cur, lid, d.photos)
        f.update({"id": lid, "source": "Baita", "owner_id": me["id"], "is_agent": me.get("baiter_plan") == "agent"})
        engine.upsert_listing(cur, f)
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print(f"Post listing error: {e}")
        return {"success": False, "error": "Could not publish, please try again"}
    engine.alert_later([lid])
    return {"success": True, "id": lid}


@router.put("/listings/{lid}")
def edit_listing(lid: str, d: ListingIn, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    err = _check(d)
    if err:
        return {"success": False, "error": err}
    f = _fields(d, me)
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("SELECT price FROM listings WHERE id = %s AND owner_id = %s", (lid, me["id"]))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Listing not found")
    cols = ["title", "neighborhood", "hood", "street", "rooms", "sqm", "floor", "price", "description", "available_from",
            "furnished", "pets", "balcony", "parking", "elevator", "mamad", "mamak", "miklat", "contact_name", "contact_phone"]
    sets = ", ".join(f"{c} = %s" for c in cols)
    vals = [f[c] for c in cols]
    if d.photos is not None:
        cur.execute("DELETE FROM listing_photos WHERE listing_id = %s", (lid,))
        sets += ", images = %s"; vals.append(json.dumps(_save_photos(cur, lid, d.photos)))
    drop = row[0] and d.price < row[0]
    if drop:
        sets += ", price_drop_from = %s"; vals.append(row[0])
    cur.execute(f"UPDATE listings SET {sets}, updated_at = NOW() WHERE id = %s", vals + [lid])
    conn.commit(); cur.close(); conn.close()
    if drop:
        engine.alert_later([lid], "price_drop")
    return {"success": True}


class StatusIn(BaseModel):
    active: bool


@router.post("/listings/{lid}/status")
def set_status(lid: str, s: StatusIn, authorization: Optional[str] = Header(None)):
    """Hide a flat (rented, or too many requests) or show it again."""
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("UPDATE listings SET is_active = %s, updated_at = NOW() WHERE id = %s AND owner_id = %s RETURNING id", (s.active, lid, me["id"]))
    ok = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not ok:
        raise HTTPException(status_code=404, detail="Listing not found")
    return {"success": True}


@router.delete("/listings/{lid}")
def delete_listing(lid: str, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("DELETE FROM listings WHERE id = %s AND owner_id = %s RETURNING id", (lid, me["id"]))
    ok = cur.fetchone()
    if ok:
        cur.execute("DELETE FROM listing_photos WHERE listing_id = %s", (lid,))
    conn.commit(); cur.close(); conn.close()
    if not ok:
        raise HTTPException(status_code=404, detail="Listing not found")
    return {"success": True}


@router.get("/me/listings")
def my_listings(authorization: Optional[str] = Header(None)):
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM listings WHERE owner_id = %s ORDER BY first_seen_at DESC", (me["id"],))
    rows = cur.fetchall(); cur.close(); conn.close()
    return {"listings": [dict(_card(dict(r)), is_active=r["is_active"], views=r.get("views") or 0, contacts=r.get("contacts") or 0)
                         for r in rows]}


@router.post("/listings/{lid}/contact")
def contacted(lid: str):
    """Someone tapped WhatsApp or Call on a flat: counted for the poster's stats."""
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("UPDATE listings SET contacts = COALESCE(contacts, 0) + 1 WHERE id = %s", (lid[:64],))
    conn.commit(); cur.close(); conn.close()
    return {"success": True}


class BaiterIn(BaseModel):
    plan: str


@router.post("/me/baiter")
def baiter_request(b: BaiterIn, authorization: Optional[str] = Header(None)):
    """Baiter (premium) is not on sale yet: this records who wants it, and which plan."""
    me = member(authorization)
    plan = b.plan if b.plan in ("owner", "agent") else "owner"
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("""INSERT INTO baiter_requests (user_id, plan) VALUES (%s, %s)
                   ON CONFLICT (user_id) DO UPDATE SET plan = EXCLUDED.plan, created_at = NOW()""", (me["id"], plan))
    conn.commit(); cur.close(); conn.close()
    return {"success": True}


@router.get("/me/baiter")
def baiter_status(authorization: Optional[str] = Header(None)):
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("SELECT plan FROM baiter_requests WHERE user_id = %s", (me["id"],))
    r = cur.fetchone(); cur.close(); conn.close()
    return {"plan": me.get("baiter_plan"), "requested": r[0] if r else None}


@router.get("/photos/{pid}")
def photo(pid: str):
    if not re.fullmatch(r"[0-9a-f]{24}", pid):
        raise HTTPException(status_code=404)
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("SELECT mime, data FROM listing_photos WHERE id = %s", (pid,))
    r = cur.fetchone(); cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404)
    return Response(content=bytes(r[1]), media_type=r[0], headers={"Cache-Control": "public, max-age=31536000, immutable"})


# ── "SHARE TO BAITA": TURN A POST'S TEXT INTO A LISTING ─────────────────
class ParseIn(BaseModel):
    text: str


def parse_post(text):
    t = (text or "")[:5000]
    low = t.lower()
    out = {}
    num = lambda s: int(re.sub(r"[^\d]", "", s))
    for m in re.finditer(r"(?:₪|ש\"ח|ש״ח|שח|nis|ils|shekel|לחודש|per month|/month|מחיר|price|שכירות|rent)\s*[:\-]?\s*(\d{1,2}[,.]?\d{3})"
                         r"|(\d{1,2}[,.]?\d{3})\s*(?:₪|ש\"ח|ש״ח|שח|nis|ils|shekel|לחודש|per month|/month)", low):
        v = num(m.group(1) or m.group(2))
        if 1500 <= v <= 60000:
            out["price"] = v; break
    m = re.search(r"(\d(?:[.,]5)?)\s*(?:חדרים|חד['׳]|חדר|rooms?|bedrooms?|br\b)", low)
    if m:
        out["rooms"] = float(m.group(1).replace(",", "."))
    elif re.search(r"סטודיו|studio", low):
        out["rooms"] = 1.0
    m = re.search(r"(\d{2,3})\s*(?:מ\"ר|מ״ר|מטר|מ'|sqm|m2|m²|square)", low)
    if m: out["sqm"] = int(m.group(1))
    m = re.search(r"קומה\s*(\d{1,2})|floor\s*(\d{1,2})|(\d{1,2})(?:st|nd|rd|th)\s*floor", low)
    if m: out["floor"] = int(next(g for g in m.groups() if g))
    if re.search(r"קומת קרקע|ground floor", low): out["floor"] = 0
    m = re.search(r"(?:\+972[\s-]?|0)(5\d)[\s-]?(\d{3})[\s-]?(\d{4})", t)
    if m: out["contact_phone"] = "0" + m.group(1) + m.group(2) + m.group(3)
    hood = engine.canonical_hood(t)
    if hood: out["hood"] = hood
    m = re.search(r"(?:ברחוב|רחוב|רח['׳]|street|st\.)\s+([֐-׿a-zA-Z' ]{2,25})", t)
    if m: out["street"] = m.group(1).strip()
    feats = {"balcony": r"מרפסת|balcony|terrace", "parking": r"חניה|חנייה|parking", "elevator": r"מעלית|elevator|lift",
             "mamad": r"ממ\"ד|ממ״ד|ממד|safe room|mamad", "mamak": r"ממ\"ק|ממ״ק|ממק|mamak|floor shelter",
             "miklat": r"מקלט|miklat|bomb shelter", "furnished": r"מרוהטת|ריהוט|furnished",
             "pets": r"בעלי חיים|חיות מחמד|pets? (?:allowed|ok|friendly)|pet friendly"}
    out["features"] = [k for k, rx in feats.items() if re.search(rx, low)]
    if re.search(r"(?:ללא|אין|בלי)\s*מעלית|no (?:elevator|lift)|without (?:an )?(?:elevator|lift)", low):
        out["features"] = [f for f in out["features"] if f != "elevator"]
    if re.search(r"(?:ללא|אין|בלי)\s*(?:ממ\"ד|ממ״ד|ממד)|no (?:safe room|mamad)", low):
        out["features"] = [f for f in out["features"] if f != "mamad"]
    m = re.search(r"(?:כניסה|entry|available|move[- ]in)[^\d]{0,15}(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?", low)
    if m:
        d_, mo = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else date.today().year
        y = y + 2000 if y < 100 else y
        try:
            dt = date(y, mo, d_)
            if dt < date.today() and not m.group(3): dt = date(y + 1, mo, d_)
            out["available_from"] = dt.isoformat()
        except ValueError:
            pass
    elif re.search(r"מיידית|immediate|asap", low):
        out["available_from"] = date.today().isoformat()
    out["description"] = t.strip()[:4000]
    return out


@router.post("/listings/parse")
def parse(p: ParseIn, authorization: Optional[str] = Header(None)):
    member(authorization)
    return {"fields": parse_post(p.text)}


# ── REPORTS ─────────────────────────────────────────────────────────────
class ReportIn(BaseModel):
    reason: str


@router.post("/listings/{lid}/report")
def report(lid: str, r: ReportIn, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    conn = engine.get_db(); conn.autocommit = True; cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS listing_reports (listing_id TEXT, user_id TEXT, reason TEXT,
                   created_at TIMESTAMP DEFAULT NOW(), PRIMARY KEY (listing_id, user_id))""")
    cur.execute("INSERT INTO listing_reports (listing_id, user_id, reason) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (lid[:64], me["id"], (r.reason or "")[:300]))
    cur.close(); conn.close()
    return {"success": True}


# ── ALERTS AND PHONE ────────────────────────────────────────────────────
class PushIn(BaseModel):
    token: str
    platform: Optional[str] = ""


@router.post("/me/push-token")
def push_token(p: PushIn, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    if not re.fullmatch(r"Expo(nent)?PushToken\[[A-Za-z0-9_\-]{10,100}\]", p.token or ""):
        return {"success": False, "error": "Invalid token"}
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("""INSERT INTO push_tokens (token, user_id, platform) VALUES (%s,%s,%s)
                   ON CONFLICT (token) DO UPDATE SET user_id = EXCLUDED.user_id, last_seen_at = NOW()""",
                (p.token, me["id"], (p.platform or "")[:10]))
    conn.commit(); cur.close(); conn.close()
    return {"success": True}


@router.delete("/me/push-token")
def drop_push_token(p: PushIn, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("DELETE FROM push_tokens WHERE token = %s AND user_id = %s", (p.token, me["id"]))
    conn.commit(); cur.close(); conn.close()
    return {"success": True}


class AlertsIn(BaseModel):
    alerts_on: Optional[bool] = None
    neighborhoods: Optional[List[str]] = None
    budget_min: Optional[int] = None
    budget_max: Optional[int] = None
    rooms: Optional[List[str]] = None
    move_in: Optional[str] = None


@router.get("/me/alerts")
def get_alerts(authorization: Optional[str] = Header(None)):
    me = member(authorization)
    return {"alerts_on": me["alerts_on"],
            "neighborhoods": [h for h in (me.get("neighborhoods") or "").split(",") if h],
            "budget_min": me.get("budget_min"), "budget_max": me.get("budget_max"),
            "rooms": [r for r in (me.get("rooms") or "").split(",") if r],
            "move_in": me["move_in"].isoformat() if me.get("move_in") else None}


@router.put("/me/alerts")
def put_alerts(a: AlertsIn, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    sets, vals = [], []
    if a.alerts_on is not None: sets.append("alerts_on = %s"); vals.append(a.alerts_on)
    if a.neighborhoods is not None:
        sets.append("neighborhoods = %s"); vals.append(",".join(h for h in a.neighborhoods if h in engine.HOOD_NAMES))
    if a.budget_min is not None: sets.append("budget_min = %s"); vals.append(max(0, min(a.budget_min, 200000)) or None)
    if a.budget_max is not None: sets.append("budget_max = %s"); vals.append(max(0, min(a.budget_max, 200000)) or None)
    if a.rooms is not None:
        sets.append("rooms = %s"); vals.append(",".join(r[:4] for r in a.rooms if re.fullmatch(r"\d(\.5)?\+?", r))[:60])
    if a.move_in is not None:
        try: mi = date.fromisoformat(a.move_in) if a.move_in else None
        except ValueError: return {"success": False, "error": "Invalid date"}
        sets.append("move_in = %s"); vals.append(mi)
    if sets:
        conn = engine.get_db(); cur = conn.cursor()
        cur.execute(f"UPDATE users SET {', '.join(sets)}, updated_at = NOW() WHERE id = %s", vals + [me["id"]])
        conn.commit(); cur.close(); conn.close()
    return {"success": True}


@router.get("/me/matches")
def my_matches(authorization: Optional[str] = Header(None), limit: int = Query(30, le=60), offset: int = 0):
    """The listings that fit the member's search, newest first: the app's home feed."""
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM listings WHERE is_active = TRUE ORDER BY COALESCE(first_seen_at, created_at) DESC LIMIT 600")
    rows = [dict(r) for r in cur.fetchall()]; cur.close(); conn.close()
    fit = [r for r in rows if engine.matches(me, r)]
    return {"total": len(fit), "listings": [_card(r) for r in fit[offset:offset + limit]]}


# ── SAVED FLATS ─────────────────────────────────────────────────────────
@router.get("/me/saved")
def my_saved(authorization: Optional[str] = Header(None)):
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""SELECT l.* FROM saved_listings s JOIN listings l ON l.id = s.listing_id
                   WHERE s.user_id = %s ORDER BY s.created_at DESC LIMIT 300""", (me["id"],))
    rows = cur.fetchall(); cur.close(); conn.close()
    return {"ids": [r["id"] for r in rows], "listings": [dict(_card(dict(r)), is_active=r["is_active"]) for r in rows]}


@router.get("/me/saved-by")
def saved_by(authorization: Optional[str] = Header(None)):
    """Owner side: who saved one of my flats (newest first)."""
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""SELECT s.user_id, s.listing_id, s.created_at AS at, u.full_name AS name
                   FROM saved_listings s JOIN listings l ON l.id = s.listing_id JOIN users u ON u.id = s.user_id
                   WHERE l.owner_id = %s AND s.user_id <> %s ORDER BY s.created_at DESC LIMIT 300""", (me["id"], me["id"]))
    rows = cur.fetchall(); cur.close(); conn.close()
    return {"saved_by": [{"user_id": r["user_id"], "listing_id": r["listing_id"], "name": r["name"],
                          "at": r["at"].isoformat() if r["at"] else None} for r in rows]}


@router.post("/me/saved/{lid}")
def save(lid: str, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("INSERT INTO saved_listings (user_id, listing_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (me["id"], lid[:64]))
    conn.commit(); cur.close(); conn.close()
    return {"success": True}


@router.delete("/me/saved/{lid}")
def unsave(lid: str, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("DELETE FROM saved_listings WHERE user_id = %s AND listing_id = %s", (me["id"], lid[:64]))
    conn.commit(); cur.close(); conn.close()
    return {"success": True}
