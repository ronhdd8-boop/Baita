from fastapi import FastAPI, Query, HTTPException, Header, Depends, Request
from fastapi.responses import Response
from fastapi.middleware.cors import CORSMiddleware
import psycopg2
import psycopg2.extras
from html import escape as html_escape
import os
from typing import Optional
from pydantic import BaseModel
import hashlib
import time
import secrets
import hmac
import re
import json
import threading
import urllib.request
import urllib.error
from datetime import date, datetime, timedelta
import engine
import listings_api
import visits   # visit slots: owners open them, renters book (first come, first served)

app = FastAPI()

ALLOWED_ORIGINS = [o.strip() for o in os.environ.get(
    "ALLOWED_ORIGINS",
    "https://baitaa.com,https://www.baitaa.com,https://baita.onrender.com"
).split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Admin-Secret"],
)

@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if "cache-control" not in response.headers:
        response.headers["Cache-Control"] = "no-store"
    return response

DATABASE_URL = os.environ.get("DATABASE_URL")
# No default: if ADMIN_SECRET is not set on the server, the admin API stays locked.
ADMIN_SECRET = os.environ.get("ADMIN_SECRET", "")

_admin_fails = []

def check_admin(secret: Optional[str]):
    now = time.time()
    _admin_fails[:] = [t for t in _admin_fails if now - t < 900]
    if len(_admin_fails) >= 20:  # too many wrong secrets: admin locked for 15 minutes
        raise HTTPException(status_code=429, detail="Too many attempts")
    if not ADMIN_SECRET or not secret or not hmac.compare_digest(secret, ADMIN_SECRET):
        _admin_fails.append(now)
        raise HTTPException(status_code=403, detail="Forbidden")

def get_db():
    # All times are stored in UTC, whatever the database's own setting
    return psycopg2.connect(DATABASE_URL, options="-c timezone=UTC")

def create_tables():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS listings (
            id TEXT PRIMARY KEY,
            title TEXT,
            neighborhood TEXT,
            city TEXT,
            rooms FLOAT,
            floor INTEGER,
            sqm INTEGER,
            price INTEGER,
            source TEXT,
            url TEXT,
            description TEXT,
            created_at TIMESTAMP DEFAULT NOW(),
            updated_at TIMESTAMP DEFAULT NOW(),
            is_active BOOLEAN DEFAULT TRUE
        );
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            full_name TEXT,
            email TEXT UNIQUE,
            whatsapp TEXT,
            age INTEGER,
            role TEXT,
            neighborhoods TEXT,
            password_hash TEXT,
            avatar_url TEXT,
            session_token TEXT,
            created_at TIMESTAMP DEFAULT NOW(),
            updated_at TIMESTAMP DEFAULT NOW()
        );
    """)
    conn.commit()
    cur.close()
    conn.close()

@app.on_event("startup")
async def startup():
    try:
        create_tables()
        print("DB connected")
    except Exception as e:
        print(f"DB error: {e}")
    try:
        engine.migrate()   # listings, photos, alerts, push tokens
    except Exception as e:
        print(f"Engine migration error: {e}")

# The app's API: listings, posting, photos, alerts (listings_api.py)
app.include_router(listings_api.router)
app.include_router(visits.router)

PBKDF2_ITERATIONS = 310000

def hash_pwd(pwd):
    """Salted PBKDF2-SHA256, stored as pbkdf2$iterations$salt$hash."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", pwd.encode(), salt.encode(), PBKDF2_ITERATIONS).hex()
    return f"pbkdf2${PBKDF2_ITERATIONS}${salt}${digest}"

def verify_pwd(pwd, stored):
    """Checks a password; also accepts old unsalted sha256 hashes (upgraded at login)."""
    if not stored:
        return False
    if stored.startswith("pbkdf2$"):
        try:
            _, iters, salt, digest = stored.split("$")
            calc = hashlib.pbkdf2_hmac("sha256", pwd.encode(), salt.encode(), int(iters)).hex()
            return hmac.compare_digest(calc, digest)
        except ValueError:
            return False
    return hmac.compare_digest(hashlib.sha256(pwd.encode()).hexdigest(), stored)

SESSION_DAYS = 30

def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()

def new_session():
    """Returns (token for the browser, hash for the database, expiry)."""
    token = secrets.token_urlsafe(32)
    return token, token_hash(token), datetime.utcnow() + timedelta(days=SESSION_DAYS)

def get_user_by_token(token):
    if not token or len(token) > 200:
        return None
    try:
        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM users WHERE session_token = %s AND (session_expires_at IS NULL OR session_expires_at > NOW())", (token_hash(token),))
        user = cur.fetchone()
        cur.close()
        conn.close()
        return dict(user) if user else None
    except:
        return None

# ── ROOT ──────────────────────────────────────────────
@app.get("/")
def root():
    return {"status": "Baita API running"}

# ── LISTINGS ─────────────────────────────────────────
@app.get("/listings")
def get_listings(
    neighborhood: Optional[str] = None,
    min_price: Optional[int] = None,
    max_price: Optional[int] = None,
    rooms: Optional[float] = None,
    source: Optional[str] = None,
    new_today: Optional[bool] = False,
    sort: Optional[str] = "newest",
    limit: int = 20,
    offset: int = 0
):
    try:
        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        q = "SELECT * FROM listings WHERE is_active = TRUE"
        p = []
        if neighborhood: q += " AND neighborhood ILIKE %s"; p.append(f"%{neighborhood}%")
        if min_price: q += " AND price >= %s"; p.append(min_price)
        if max_price: q += " AND price <= %s"; p.append(max_price)
        if rooms: q += " AND rooms = %s"; p.append(rooms)
        if source: q += " AND source = %s"; p.append(source)
        if new_today: q += " AND created_at >= NOW() - INTERVAL '24 hours'"
        if sort == "newest": q += " ORDER BY created_at DESC"
        elif sort == "price_asc": q += " ORDER BY price ASC"
        elif sort == "price_desc": q += " ORDER BY price DESC"
        q += " LIMIT %s OFFSET %s"; p.extend([limit, offset])
        cur.execute(q, p)
        listings = cur.fetchall()
        cur.execute("SELECT COUNT(*) as c FROM listings WHERE is_active = TRUE")
        total = cur.fetchone()["c"]
        cur.close(); conn.close()
        return {"total": total, "listings": [dict(l) for l in listings]}
    except Exception as e:
        print(f"API error: {e}")
        return {"total": 0, "listings": [], "error": "Something went wrong"}

@app.get("/stats")
def get_stats():
    try:
        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT COUNT(*) as total FROM listings WHERE is_active = TRUE")
        total = cur.fetchone()["total"]
        cur.execute("SELECT COUNT(DISTINCT source) as sources FROM listings")
        sources = cur.fetchone()["sources"]
        cur.execute("""
            SELECT neighborhood, COUNT(*) as count FROM listings
            WHERE is_active = TRUE AND created_at >= NOW() - INTERVAL '24 hours'
            GROUP BY neighborhood ORDER BY count DESC LIMIT 3
        """)
        trending = cur.fetchall()
        cur.close(); conn.close()
        return {"total_listings": total, "total_sources": sources, "trending": [dict(t) for t in trending]}
    except Exception as e:
        return {"total_listings": 0, "total_sources": 0, "trending": []}

class NewListing(BaseModel):
    title: str
    neighborhood: str
    price: int
    rooms: float = 0
    sqm: int = 0
    floor: int = 0
    description: str = ""
    contact_name: str = ""
    contact_phone: str = ""

@app.post("/listings/post")
def post_listing(listing: NewListing, authorization: Optional[str] = Header(None)):
    auth_user(authorization)  # only signed-in Baita accounts can post
    try:
        lid = hashlib.md5(f"baita-{listing.title}-{time.time()}".encode()).hexdigest()
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO listings (id, title, neighborhood, city, rooms, floor, sqm, price, source, url, description)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (lid, listing.title, listing.neighborhood, "Tel Aviv",
              listing.rooms, listing.floor, listing.sqm, listing.price, "Baita", "#",
              listing.description + (f" | {listing.contact_name} {listing.contact_phone}" if listing.contact_name else "")))
        conn.commit(); cur.close(); conn.close()
        return {"success": True, "id": lid}
    except Exception as e:
        print(f"API error: {e}")
        return {"success": False, "error": "Something went wrong"}

# ── AUTH ──────────────────────────────────────────────
class NewUser(BaseModel):
    full_name: str
    email: str
    whatsapp: str
    age: int = 0
    role: str = "seeker"
    neighborhoods: list = []
    password: str = ""
    avatar_url: str = ""
    lang: Optional[str] = None

# ── NEW-SIGNUP ALERTS FOR THE ADMIN ──
# Optional, set on Render:
#   Telegram (instant phone alert): TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
#   Email via Resend:               RESEND_API_KEY + ADMIN_EMAIL (+ ALERT_FROM, e.g. "Baita <alerts@baitaa.com>")
def _post_json(url, payload, headers):
    # A real User-Agent: some email APIs block Python's default one
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "Baita/1.0 (+https://baitaa.com)", **headers},
                                 method="POST")
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except urllib.error.HTTPError as e:
        # Print the provider's own explanation (e.g. "domain not verified") in the Render logs
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='ignore')[:300]}")

SITE_URL = os.environ.get("SITE_URL", "https://baitaa.com")

def _welcome_email(u):
    """Branded welcome email, Hebrew or English: the poster, a boarding-pass member ticket, a bento of next steps.
    Tables and inline styles so it holds up in Gmail, Outlook and Apple Mail; tiles stack on phones."""
    raw = (u.get("full_name") or "").strip()[:60]
    first_raw = raw.split(" ")[0] if raw else ""
    name, first = html_escape(raw or "Baita member"), html_escape(first_raw)
    he = u.get("lang") == "he"
    n = u.get("member_no")
    no = f"{int(n):04d}" if isinstance(n, int) and n > 0 else "0001"
    now = datetime.utcnow()
    since = f"{now.day:02d}.{now.month:02d}.{str(now.year)[2:]}"
    if he:
        t = {"subject": f"{first_raw}, ברוכים הבאים הביתה 🧡" if first_raw else "ברוכים הבאים הביתה 🧡",
             "pre": "אתם בפנים. הכרטיס שלכם מחכה.",
             "h": "אתם בפנים.", "p": "כל הדירות של תל אביב, באפליקציה אחת. ביום ההשקה, אתם עוברים ראשונים.",
             "pass": "כרטיס עלייה", "early": "גישה מוקדמת", "from": "מ", "to": "אל", "fromv": "חיפוש דירה", "tov": "הביתה",
             "c1": "נוסע/ת", "c2": "מספר", "c3": "הונפק",
             "s1": ("01", "הפרופיל שלכם", "תקציב, חדרים, תאריך כניסה."),
             "s2": ("02", "השכונות שלכם", ["פלורנטין", "יפו", "לב העיר", "+3"]),
             "s3": ("03", "יום ההשקה.", "ההתראות שלכם יוצאות לדרך, לפני כולם."),
             "btn": "להשלמת הפרופיל", "bye": "נתראה בתל אביב.", "team": "צוות Baita",
             "foot": "קיבלתם את המייל כי נוצר חשבון Baita עם הכתובת הזו. לא אתם? פשוט השיבו למייל."}
    else:
        t = {"subject": f"Welcome home, {first_raw} 🧡" if first_raw else "Welcome home 🧡",
             "pre": "You're in. Your pass is inside.",
             "h": "You're in.", "p": "Every flat in Tel Aviv, in one app. On launch day, you board first.",
             "pass": "Boarding pass", "early": "Early access", "from": "From", "to": "To", "fromv": "Flat hunt", "tov": "Home",
             "c1": "Passenger", "c2": "Nº", "c3": "Issued",
             "s1": ("01", "Your profile", "Budget, rooms, move-in date."),
             "s2": ("02", "Your shchunot", ["Florentin", "Jaffa", "Lev Ha'ir", "+3"]),
             "s3": ("03", "Launch day.", "Your alerts go live, before everyone else."),
             "btn": "Finish my profile", "bye": "See you in Tel Aviv.", "team": "The Baita team",
             "foot": "You received this email because a Baita account was created with this address. Not you? Just reply."}
    d, a, o = ("rtl", "right", "left") if he else ("ltr", "left", "right")
    arrow = "←" if he else "→"
    D = "Rubik,'Arial Black',Arial,sans-serif" if he else "'Bricolage Grotesque','Arial Black',Arial,sans-serif"
    DL = "'Bricolage Grotesque','Arial Black',Arial,sans-serif"
    S = "Rubik,Arial,Helvetica,sans-serif" if he else "Arial,Helvetica,sans-serif"
    ls = (lambda v: "0" if he else v)
    lab = lambda txt, col="#1C1633", op=".6": f'<div style="font-family:{S};font-size:11px;font-weight:700;letter-spacing:{ls("1.6px")};text-transform:uppercase;color:{col};opacity:{op}">{txt}</div>'
    big = lambda txt, size, col="#1C1633", fam=None: f'<div style="font-family:{fam or D};font-weight:800;font-size:{size}px;line-height:1;letter-spacing:{ls("-" + str(round(size / 28, 1)) + "px")};color:{col};margin-top:6px">{txt}</div>'
    chips = "".join(f'<span style="display:inline-block;margin:0 0 6px {"0" if he else "0"};{"margin-left" if he else "margin-right"}:6px;padding:7px 13px;border-radius:999px;background:{"#1C1633" if i < 2 else "#F3EADF"};color:{"#FFF4E8" if i < 2 else "#1C1633"};font-family:{S};font-size:13px;font-weight:700">{c}</span>' for i, c in enumerate(t["s2"][2]))
    gap = '<tr><td style="height:10px;font-size:0;line-height:0">&nbsp;</td></tr>'
    html = f"""<!doctype html><html lang="{'he' if he else 'en'}" dir="{d}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light only"><meta name="supported-color-schemes" content="light"><title>{t['subject']}</title>
<style>@import url('https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,800&family=Rubik:wght@500;700;800&display=swap');
@media (max-width:540px){{ .col{{display:block!important;width:auto!important;padding:0 0 10px 0!important}} .px{{padding-left:22px!important;padding-right:22px!important}} .stub{{display:block!important;width:auto!important;border-left:0!important;border-right:0!important;border-top:2px dashed #FFF4E8!important}} .tk{{display:block!important;width:auto!important}} .tile{{height:auto!important}} .hx{{font-size:44px!important}} }}</style></head>
<body style="margin:0;padding:0;background:#FFF4E8;color:#1C1633;-webkit-text-size-adjust:100%">
<div style="display:none;max-height:0;overflow:hidden;opacity:0">{t['pre']}&#8199;&#65279;&#847;&#8199;&#65279;&#847;&#8199;&#65279;&#847;&#8199;&#65279;&#847;&#8199;&#65279;&#847;</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#FFF4E8"><tr><td align="center" style="padding:26px 10px 44px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px">

<tr><td style="padding:0 6px 18px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" dir="ltr"><tr>
<td align="left"><a href="{SITE_URL}" style="text-decoration:none"><img src="{SITE_URL}/email-logo.png" width="86" alt="baita." style="display:block;border:0;width:86px;height:auto;font-family:Arial,sans-serif;font-weight:800;font-size:26px;color:#1C1633"></a></td>
<td align="right"><span style="display:inline-block;padding:7px 12px;border:1.5px solid #1C1633;border-radius:999px;font-family:'Courier New',Courier,monospace;font-size:12px;font-weight:700;letter-spacing:1px;color:#1C1633">Nº {no}</span></td></tr></table></td></tr>

<tr><td style="background:#1C1633;border-radius:28px;font-size:0;line-height:0"><a href="{SITE_URL}"><img src="{SITE_URL}/email-hero-{'he' if he else 'en'}.png" width="600" alt="{'ברוכים הבאים הביתה.' if he else 'Welcome home.'}" style="display:block;width:100%;max-width:600px;height:auto;border:0;border-radius:28px;font-family:Arial,sans-serif;font-size:40px;font-weight:800;color:#FFF4E8;line-height:1.1"></a></td></tr>

<tr><td class="px" dir="{d}" style="padding:34px 14px 26px;text-align:{a}">
<div class="hx" style="font-family:{D};font-weight:800;font-size:56px;line-height:.95;letter-spacing:{ls('-2.5px')};color:#1C1633">{t['h']}</div>
<p style="margin:14px 0 0;font-family:{S};font-size:18px;line-height:1.5;color:#4A4360;max-width:440px">{t['p']}</p></td></tr>

<tr><td style="background:#FF5A1F;border-radius:28px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" dir="{d}"><tr>
<td class="tk" valign="top" style="padding:24px 26px 26px;text-align:{a}">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" dir="{d}"><tr><td style="text-align:{a}">{lab(t['pass'] + ' · ' + t['early'], '#1C1633', '.75')}</td>
<td style="text-align:{o}" width="30"><img src="{SITE_URL}/email-mark.png" width="26" alt="" style="display:inline-block;width:26px;height:auto;border:0"></td></tr></table>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" dir="{d}" style="margin-top:22px"><tr>
<td valign="bottom" style="text-align:{a}">{lab(t['from'])}{big(t['fromv'], 26)}</td>
<td valign="bottom" align="center" style="font-family:{DL};font-weight:800;font-size:26px;color:#1C1633;padding:0 10px">{'←' if he else '→'}</td>
<td valign="bottom" style="text-align:{o}">{lab(t['to'])}{big(t['tov'], 26, '#FFF4E8')}</td></tr></table>
<div style="height:2px;background:#1C1633;opacity:.15;margin:20px 0 16px;font-size:0;line-height:0">&nbsp;</div>
{lab(t['c1'])}{big(name, 24)}
</td>
<td class="stub" width="150" valign="top" style="width:150px;padding:24px 22px;border-{'left' if not he else 'right'}:2px dashed #FFF4E8;text-align:{a}">
{lab(t['c2'])}{big(no, 34, '#1C1633', DL)}
<div style="height:16px;font-size:0;line-height:0">&nbsp;</div>
{lab(t['c3'])}{big(since, 18, '#1C1633', DL)}
<div style="height:16px;font-size:0;line-height:0">&nbsp;</div>
<div dir="ltr" style="font-family:'Courier New',Courier,monospace;font-size:18px;letter-spacing:-2px;color:#1C1633;line-height:1;white-space:nowrap;overflow:hidden">|||‖||‖|||‖|</div>
</td></tr></table></td></tr>
{gap}
<tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0" dir="{d}"><tr>
<td class="col" width="50%" valign="top" style="width:50%;padding-{o}:5px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#FFC83D;border-radius:28px"><tr><td dir="{d}" style="padding:24px 24px 26px;text-align:{a};height:150px" valign="top" class="tile">
<div style="font-family:{DL};font-weight:800;font-size:15px;color:#1C1633">{t['s1'][0]}</div>
{big(t['s1'][1], 26)}<div style="font-family:{S};font-size:15px;line-height:1.45;color:#1C1633;opacity:.75;margin-top:8px">{t['s1'][2]}</div></td></tr></table></td>
<td class="col" width="50%" valign="top" style="width:50%;padding-{a}:5px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#FFFFFF;border-radius:28px"><tr><td dir="{d}" style="padding:24px 24px 20px;text-align:{a};height:156px" valign="top" class="tile">
<div style="font-family:{DL};font-weight:800;font-size:15px;color:#FF5A1F">{t['s2'][0]}</div>
{big(t['s2'][1], 26)}<div style="margin-top:12px">{chips}</div></td></tr></table></td>
</tr></table></td></tr>
{gap}
<tr><td style="background:#1C1633;border-radius:28px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td class="px" dir="{d}" style="padding:30px 30px 30px;text-align:{a}">
<div style="font-family:{DL};font-weight:800;font-size:15px;color:#FFC83D">{t['s3'][0]}</div>
<div class="hx" style="font-family:{D};font-weight:800;font-size:48px;line-height:.95;letter-spacing:{ls('-2px')};color:#FFF4E8;margin-top:8px">{t['s3'][1]}</div>
<div style="font-family:{S};font-size:16px;line-height:1.5;color:#CFC8E6;margin:10px 0 24px">{t['s3'][2]}</div>
<table role="presentation" cellpadding="0" cellspacing="0" align="{a}"><tr><td style="border-radius:999px;background:#FF5A1F">
<a href="{SITE_URL}/account.html" style="display:inline-block;padding:16px 26px;font-family:{S};font-size:16px;font-weight:700;color:#1C1633;text-decoration:none;border-radius:999px">{t['btn']} {arrow}</a></td></tr></table>
</td></tr></table></td></tr>

<tr><td class="px" dir="{d}" style="padding:34px 14px 0;text-align:{a}">
<div style="font-family:{D};font-weight:800;font-size:28px;line-height:1;letter-spacing:{ls('-1px')};color:#1C1633">{t['bye']}</div>
<div style="font-family:{S};font-size:15px;color:#6B6480;margin-top:6px">{t['team']}</div>
<div style="margin-top:26px"><a href="https://www.instagram.com/baita.app/" style="display:inline-block;padding:9px 15px;border-radius:999px;background:#1C1633;color:#FFF4E8;font-family:{S};font-size:13px;font-weight:700;text-decoration:none"><span dir="ltr">@baita.app</span></a>&nbsp;
<a href="{SITE_URL}" style="display:inline-block;padding:8px 14px;border-radius:999px;border:1.5px solid #1C1633;color:#1C1633;font-family:{S};font-size:13px;font-weight:700;text-decoration:none">baitaa.com</a></div>
<div style="font-family:{S};font-size:12px;line-height:1.6;color:#8A8399;margin-top:22px">{t['foot']}<br>© {now.year} Baita · Tel Aviv</div>
</td></tr>
</table></td></tr></table></body></html>"""
    text = (f"{t['h']}\n{t['p']}\n\n{t['pass']} · {t['c1']}: {raw} · {t['c2']} {no} · {t['c3']} {since}\n\n"
            f"{t['s1'][0]} {t['s1'][1]} - {t['s1'][2]}\n{t['s2'][0]} {t['s2'][1]}\n{t['s3'][0]} {t['s3'][1]} {t['s3'][2]}\n\n"
            f"{t['btn']}: {SITE_URL}/account.html\n\n{t['bye']}\n{t['team']}\n\nInstagram: https://www.instagram.com/baita.app/\n\n{t['foot']}")
    return t["subject"], html, text

def notify_new_user(u):
    def run():
        role = "Host (owner/agent)" if u.get("role") == "host" else "Seeker"
        lines = [f"New Baita account: {u.get('full_name')}", f"Email: {u.get('email')}",
                 f"WhatsApp: {u.get('whatsapp') or '-'}", f"Role: {role}"]
        text = "\n".join(lines)
        tg_token, tg_chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if tg_token and tg_chat:
            try: _post_json(f"https://api.telegram.org/bot{tg_token}/sendMessage", {"chat_id": tg_chat, "text": text}, {})
            except Exception as e: print(f"Telegram alert failed: {e}")
        rk, to = os.environ.get("RESEND_API_KEY"), os.environ.get("ADMIN_EMAIL")
        if not (rk and to):
            print(f"Admin email not sent: RESEND_API_KEY {'set' if rk else 'missing'}, ADMIN_EMAIL {'set' if to else 'missing'}")
        if rk and to:
            try: _post_json("https://api.resend.com/emails", {
                    "from": os.environ.get("MAIL_FROM", "Baita <hello@baitaa.com>"), "to": [to],
                    "subject": f"New Baita account: {u.get('full_name')}", "text": text},
                    {"Authorization": f"Bearer {rk}"})
            except Exception as e: print(f"Email alert failed: {e}")
        # Welcome email to the new member
        if u.get("email"):
            try:
                subject, html, text = _welcome_email(u)
                send_email(u["email"], subject, html, text)
            except Exception as e: print(f"Welcome email failed: {e}")
    threading.Thread(target=run, daemon=True).start()

def send_email(to, subject, html, text):
    """Sends through Resend. Returns True if handed over."""
    rk = os.environ.get("RESEND_API_KEY")
    if os.environ.get("DEBUG_EMAILS") == "1":
        print(f"[DEBUG EMAIL] to={to} subject={subject}\n{text}")
    if not rk:
        print("Email not sent: RESEND_API_KEY is not set on the server")
        return False
    _post_json("https://api.resend.com/emails", {
        "from": os.environ.get("MAIL_FROM", "Baita <hello@baitaa.com>"), "to": [to],
        "reply_to": os.environ.get("REPLY_TO", "hello@baitaa.com"),
        "subject": subject, "html": html, "text": text}, {"Authorization": f"Bearer {rk}"})
    return True

def _email_shell(he, title, paragraphs, btn_text, btn_url, foot):
    d, a = ("rtl", "right") if he else ("ltr", "left")
    ps = "".join(f'<p style="margin:0 0 14px;font-size:17px;line-height:1.55;color:#4A4360">{p}</p>' for p in paragraphs)
    return f"""<!doctype html><html lang="{'he' if he else 'en'}" dir="{d}"><body style="margin:0;background:#FFF4E8;font-family:Arial,Helvetica,sans-serif;color:#1C1633">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#FFF4E8;padding:32px 12px"><tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px">
<tr><td dir="ltr" style="text-align:{a};font-size:30px;font-weight:800;letter-spacing:-1.5px;padding:0 8px 20px">baita<span style="color:#FF5A1F">.</span></td></tr>
<tr><td dir="{d}" style="background:#FFFFFF;border-radius:28px;padding:36px 32px;text-align:{a}">
<h1 style="margin:0 0 18px;font-size:36px;line-height:1.05;letter-spacing:-1.2px;color:#1C1633">{title}</h1>{ps}
<a href="{btn_url}" style="display:inline-block;margin-top:10px;background:#FF5A1F;color:#1C1633;text-decoration:none;font-weight:700;font-size:16px;padding:16px 28px;border-radius:999px">{btn_text}</a>
</td></tr>
<tr><td dir="{d}" style="padding:22px 8px;font-size:12px;line-height:1.5;color:#4A4360;text-align:{a}">{foot}<br>© 2026 Baita · Tel Aviv</td></tr>
</table></td></tr></table></body></html>"""

# ── PASSWORD RESET ──
class ForgotData(BaseModel):
    email: str
    lang: Optional[str] = "en"

class ResetData(BaseModel):
    token: str
    new_password: str

_reset_requests = {}

@app.post("/users/forgot")
def forgot_password(data: ForgotData):
    email = (data.email or "").strip().lower()
    generic = {"success": True}  # same answer whether or not the account exists
    now = time.time()
    recent = [t for t in _reset_requests.get(email, []) if now - t < 3600]
    if len(recent) >= 3 or not EMAIL_RE.match(email):
        return generic
    _reset_requests[email] = recent + [now]
    try:
        conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT id, full_name, lang FROM users WHERE LOWER(email) = %s", (email,))
        u = cur.fetchone()
        if not u:
            cur.close(); conn.close(); return generic
        token = secrets.token_urlsafe(32)
        cur.execute("INSERT INTO password_resets (token_hash, user_id, expires_at) VALUES (%s, %s, NOW() + INTERVAL '1 hour')",
                    (token_hash(token), u["id"]))
        conn.commit(); cur.close(); conn.close()
        he = (u.get("lang") or data.lang) == "he"
        import html as _h
        first = _h.escape((u.get("full_name") or "").split(" ")[0])
        link = f"{SITE_URL}/reset.html?token={token}"
        if he:
            subj, title = "איפוס הסיסמה שלכם ב-Baita", f"שלום {first},"
            ps = ["קיבלנו בקשה לאפס את הסיסמה של חשבון ה-Baita שלכם.", "הקישור תקף לשעה אחת."]
            btn, foot = "בחירת סיסמה חדשה ←", "לא ביקשתם? אפשר להתעלם מהמייל הזה, הסיסמה שלכם לא תשתנה."
        else:
            subj, title = "Reset your Baita password", f"Hi {first},"
            ps = ["We received a request to reset the password of your Baita account.", "This link is valid for one hour."]
            btn, foot = "Choose a new password →", "Didn't ask for this? You can ignore this email, your password won't change."
        send_email(email, subj, _email_shell(he, title, ps, btn, link, foot), f"{title}\n\n{' '.join(ps)}\n\n{link}\n\n{foot}")
    except Exception as e:
        print(f"Forgot error: {e}")
    return generic

@app.post("/users/reset")
def reset_password(data: ResetData):
    if len(data.new_password) < 8 or len(data.new_password) > 200:
        return {"success": False, "error": "Password must be at least 8 characters"}
    conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT user_id FROM password_resets WHERE token_hash = %s AND used = FALSE AND expires_at > NOW()",
                (token_hash(data.token or ""),))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        return {"success": False, "error": "This link has expired or was already used"}
    cur.execute("UPDATE users SET password_hash = %s, session_token = NULL, updated_at = NOW() WHERE id = %s",
                (hash_pwd(data.new_password), row["user_id"]))
    cur.execute("UPDATE password_resets SET used = TRUE WHERE user_id = %s", (row["user_id"],))
    conn.commit(); cur.close(); conn.close()
    return {"success": True}

EMAIL_RE = re.compile(r"^[^\s@]{1,64}@[^\s@]{1,190}\.[^\s@]{2,}$")

@app.post("/users/register")
def register(user: NewUser):
    email = (user.email or "").strip().lower()
    name = (user.full_name or "").strip()
    if not EMAIL_RE.match(email) or len(email) > 254:
        return {"success": False, "error": "Please enter a valid email"}
    if not name or len(name) > 80:
        return {"success": False, "error": "Please enter your name"}
    if len(user.password) < 8 or len(user.password) > 200:
        return {"success": False, "error": "Password must be at least 8 characters"}
    role = user.role if user.role in ("seeker", "host") else "seeker"
    whatsapp = re.sub(r"[^0-9+]", "", user.whatsapp or "")[:20]
    age = max(0, min(int(user.age or 0), 120))
    try:
        uid = secrets.token_hex(16)
        pwd_hash = hash_pwd(user.password)
        token, t_hash, expires = new_session()
        nbhd = ",".join(str(n)[:40] for n in (user.neighborhoods or [])[:20])
        conn = get_db()
        cur = conn.cursor()
        # An existing account is never overwritten: that would let anyone take it over.
        cur.execute("""
            INSERT INTO users (id, full_name, email, whatsapp, age, role, neighborhoods, password_hash, session_token, session_expires_at, last_login_at, lang)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), %s)
            ON CONFLICT (email) DO NOTHING
            RETURNING id
        """, (uid, name, email, whatsapp, age, role, nbhd, pwd_hash, t_hash, expires, user.lang if user.lang in ("en", "he") else None))
        row = cur.fetchone()
        member_no = None
        if row:
            try:
                cur.execute("SELECT COUNT(*) FROM users")
                member_no = cur.fetchone()[0]
            except Exception:
                conn.rollback()
        conn.commit(); cur.close(); conn.close()
        if not row:
            return {"success": False, "error": "An account with this email already exists. Please sign in."}
        notify_new_user({"full_name": name, "email": email, "whatsapp": whatsapp, "role": role, "age": age,
                         "lang": user.lang if user.lang in ("en", "he") else "en", "member_no": member_no})
        return {"success": True, "token": token, "user_id": row[0]}
    except Exception as e:
        print(f"Register error: {e}")
        return {"success": False, "error": "Registration failed"}

class LoginData(BaseModel):
    email: str
    password: str

# Simple brute-force protection: max 8 failed attempts per email per 15 minutes
_failed_logins = {}

def _too_many_attempts(email):
    now = time.time()
    attempts = [t for t in _failed_logins.get(email, []) if now - t < 900]
    _failed_logins[email] = attempts
    return len(attempts) >= 8

@app.post("/users/login")
def login(data: LoginData):
    email_key = (data.email or "").strip().lower()
    if _too_many_attempts(email_key):
        return {"success": False, "error": "Too many attempts. Please wait 15 minutes and try again."}
    try:
        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM users WHERE LOWER(email) = %s", (data.email.strip().lower(),))
        user = cur.fetchone()
        if not user or not verify_pwd(data.password, user["password_hash"]):
            cur.close(); conn.close()
            _failed_logins.setdefault(email_key, []).append(time.time())
            return {"success": False, "error": "Invalid email or password"}
        _failed_logins.pop(email_key, None)
        token, t_hash, expires = new_session()
        cur2 = conn.cursor()
        new_hash = user["password_hash"]
        if not new_hash.startswith("pbkdf2$"):
            new_hash = hash_pwd(data.password)  # upgrade old unsalted hash
        cur2.execute("UPDATE users SET session_token = %s, session_expires_at = %s, password_hash = %s, last_login_at = NOW() WHERE id = %s",
                     (t_hash, expires, new_hash, user["id"]))
        conn.commit(); cur.close(); cur2.close(); conn.close()
        return {"success": True, "token": token, "user": {
            "id": user["id"], "full_name": user["full_name"],
            "email": user["email"], "role": user["role"],
            "whatsapp": user["whatsapp"], "age": user["age"],
            "neighborhoods": user["neighborhoods"],
            "avatar_url": user["avatar_url"]
        }}
    except Exception as e:
        print(f"Login error: {e}")
        return {"success": False, "error": "Sign-in failed, please try again"}

@app.get("/users/me")
def get_me(authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    user.pop("password_hash", None)
    user.pop("session_token", None)
    for k in ("move_in",):
        if user.get(k) is not None: user[k] = str(user[k])
    return {"user": user}

class UpdateUser(BaseModel):
    full_name: Optional[str] = None
    whatsapp: Optional[str] = None
    age: Optional[int] = None
    neighborhoods: Optional[list] = None
    avatar_url: Optional[str] = None
    bio: Optional[str] = None
    budget_min: Optional[int] = None
    budget_max: Optional[int] = None
    rooms: Optional[list] = None
    move_in: Optional[str] = None
    lang: Optional[str] = None
    role: Optional[str] = None

def auth_user(authorization):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return user

@app.put("/users/me")
def update_me(data: UpdateUser, authorization: Optional[str] = Header(None)):
    user = auth_user(authorization)
    fields, vals = [], []
    def put(col, val):
        fields.append(f"{col} = %s"); vals.append(val)
    if data.full_name is not None:
        name = data.full_name.strip()[:80]
        if not name:
            return {"success": False, "error": "Name cannot be empty"}
        put("full_name", name)
    if data.whatsapp is not None: put("whatsapp", re.sub(r"[^0-9+]", "", data.whatsapp)[:20])
    if data.age is not None: put("age", max(0, min(data.age, 120)))
    if data.bio is not None: put("bio", data.bio.strip()[:300])
    if data.neighborhoods is not None: put("neighborhoods", ",".join(str(n)[:40] for n in data.neighborhoods[:20]))
    if data.rooms is not None: put("rooms", ",".join(str(r)[:5] for r in data.rooms[:8]))
    if data.budget_min is not None: put("budget_min", max(0, min(data.budget_min, 200000)))
    if data.budget_max is not None: put("budget_max", max(0, min(data.budget_max, 200000)))
    if data.lang is not None and data.lang in ("en", "he"): put("lang", data.lang)
    if data.role is not None and data.role in ("seeker", "host"): put("role", data.role)
    if data.move_in is not None:
        if data.move_in == "":
            put("move_in", None)
        else:
            try: put("move_in", date.fromisoformat(data.move_in))
            except ValueError: return {"success": False, "error": "Invalid date"}
    if data.avatar_url is not None:
        a = data.avatar_url
        if a and not (a.startswith("data:image/jpeg;base64,") or a.startswith("data:image/png;base64,") or a.startswith("https://")):
            return {"success": False, "error": "Invalid photo"}
        if len(a) > 600000:
            return {"success": False, "error": "Photo is too large"}
        put("avatar_url", a or None)
    if not fields:
        return {"success": True}
    fields.append("updated_at = NOW()")
    vals.append(user["id"])
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = %s", vals)
        conn.commit(); cur.close(); conn.close()
        return {"success": True}
    except Exception as e:
        print(f"Update error: {e}")
        return {"success": False, "error": "Could not save, please try again"}

class PasswordChange(BaseModel):
    current_password: str
    new_password: str

@app.post("/users/me/password")
def change_password(data: PasswordChange, authorization: Optional[str] = Header(None)):
    user = auth_user(authorization)
    if not verify_pwd(data.current_password, user["password_hash"]):
        return {"success": False, "error": "Current password is incorrect"}
    if len(data.new_password) < 8:
        return {"success": False, "error": "Password must be at least 8 characters"}
    if len(data.new_password) > 200:
        return {"success": False, "error": "Password is too long"}
    token, t_hash, expires = new_session()  # signs out other devices
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE users SET password_hash = %s, session_token = %s, session_expires_at = %s, updated_at = NOW() WHERE id = %s",
                (hash_pwd(data.new_password), t_hash, expires, user["id"]))
    conn.commit(); cur.close(); conn.close()
    return {"success": True, "token": token}

class DeleteAccount(BaseModel):
    password: str

@app.post("/users/me/delete")
def delete_account(data: DeleteAccount, authorization: Optional[str] = Header(None)):
    user = auth_user(authorization)
    if not verify_pwd(data.password, user["password_hash"]):
        return {"success": False, "error": "Password is incorrect"}
    conn = get_db(); cur = conn.cursor()
    uid = user["id"]
    cur.execute("DELETE FROM saved_listings WHERE user_id = %s", (uid,))
    cur.execute("DELETE FROM messages WHERE from_user_id = %s OR to_user_id = %s", (uid, uid))
    cur.execute("DELETE FROM conversations WHERE user1_id = %s OR user2_id = %s", (uid, uid))
    cur.execute("DELETE FROM users WHERE id = %s", (uid,))
    conn.commit(); cur.close(); conn.close()
    return {"success": True}

# Saved flats
@app.get("/users/me/saved")
def get_saved(authorization: Optional[str] = Header(None)):
    user = auth_user(authorization)
    conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""
        SELECT l.*, s.created_at AS saved_at FROM saved_listings s
        JOIN listings l ON l.id = s.listing_id
        WHERE s.user_id = %s ORDER BY s.created_at DESC LIMIT 200
    """, (user["id"],))
    rows = [dict(r) for r in cur.fetchall()]
    cur.close(); conn.close()
    return {"saved": rows}

@app.post("/users/me/saved/{listing_id}")
def save_listing(listing_id: str, authorization: Optional[str] = Header(None)):
    user = auth_user(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("INSERT INTO saved_listings (user_id, listing_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (user["id"], listing_id[:80]))
    conn.commit(); cur.close(); conn.close()
    return {"success": True}

@app.delete("/users/me/saved/{listing_id}")
def unsave_listing(listing_id: str, authorization: Optional[str] = Header(None)):
    user = auth_user(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("DELETE FROM saved_listings WHERE user_id = %s AND listing_id = %s", (user["id"], listing_id))
    conn.commit(); cur.close(); conn.close()
    return {"success": True}

@app.on_event("startup")
async def upgrade_accounts():
    steps = [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS bio TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS budget_min INTEGER",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS budget_max INTEGER",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS rooms TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS move_in DATE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS lang TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMP",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS session_expires_at TIMESTAMP",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_url TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS session_token TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT NOW()",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP DEFAULT NOW()",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS age INTEGER",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS neighborhoods TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS role TEXT",
        """CREATE TABLE IF NOT EXISTS waitlist (email TEXT PRIMARY KEY, role TEXT DEFAULT 'seeker',
            neighborhood TEXT, lang TEXT, created_at TIMESTAMP DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS password_resets (token_hash TEXT PRIMARY KEY, user_id TEXT,
            expires_at TIMESTAMP, used BOOLEAN DEFAULT FALSE, created_at TIMESTAMP DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS saved_listings (user_id TEXT, listing_id TEXT,
            created_at TIMESTAMP DEFAULT NOW(), PRIMARY KEY (user_id, listing_id))""",
    ]
    try:
        conn = get_db(); conn.autocommit = True; cur = conn.cursor()
        for sql in steps:
            try: cur.execute(sql)
            except Exception as e: print(f"Migration step failed: {sql.split('(')[0][:60]} -> {e}")
        cur.close(); conn.close()
    except Exception as e:
        print(f"Accounts upgrade: {e}")

@app.post("/users/logout")
def logout(authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    if token:
        try:
            conn = get_db()
            cur = conn.cursor()
            cur.execute("UPDATE users SET session_token = NULL WHERE session_token = %s", (token_hash(token),))
            conn.commit(); cur.close(); conn.close()
        except: pass
    return {"success": True}

# ── ADMIN ─────────────────────────────────────────────
# ── WAITLIST (pre-launch) ──
@app.on_event("startup")
async def create_waitlist_table():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS waitlist (
                email TEXT PRIMARY KEY,
                role TEXT DEFAULT 'seeker',
                neighborhood TEXT,
                lang TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            );
        """)
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print(f"Waitlist table: {e}")

class WaitlistEntry(BaseModel):
    email: str
    role: Optional[str] = "seeker"
    neighborhood: Optional[str] = None
    lang: Optional[str] = "en"

@app.post("/waitlist")
def join_waitlist(entry: WaitlistEntry):
    email = (entry.email or "").strip().lower()
    if len(email) > 254 or "@" not in email or "." not in email.split("@")[-1]:
        return {"success": False, "error": "Please enter a valid email"}
    role = entry.role if entry.role in ("seeker", "owner", "agent") else "seeker"
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO waitlist (email, role, neighborhood, lang)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (email) DO NOTHING
        """, (email, role, (entry.neighborhood or "")[:80], (entry.lang or "en")[:5]))
        conn.commit()
        cur.execute("SELECT COUNT(*) FROM waitlist")
        count = cur.fetchone()[0]
        cur.close(); conn.close()
        return {"success": True, "count": count}
    except Exception as e:
        print(f"Waitlist error: {e}")
        return {"success": False, "error": "Something went wrong, please try again"}

@app.get("/waitlist/count")
def waitlist_count():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM waitlist")
        n = cur.fetchone()[0]
        cur.close(); conn.close()
        return {"count": n}
    except Exception:
        return {"count": 0}

@app.get("/admin/waitlist")
def admin_waitlist(x_admin_secret: Optional[str] = Header(None), limit: int = 500):
    check_admin(x_admin_secret)
    conn = get_db()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT email, role, neighborhood, lang, created_at FROM waitlist ORDER BY created_at DESC LIMIT %s", (min(limit, 5000),))
    rows = [_clean(r) for r in cur.fetchall()]
    cur.close(); conn.close()
    return {"waitlist": rows}

@app.get("/admin/email-test")
def admin_email_test(x_admin_secret: Optional[str] = Header(None)):
    """Sends one test email to ADMIN_EMAIL right now and says exactly what happened."""
    check_admin(x_admin_secret)
    rk, to = os.environ.get("RESEND_API_KEY"), os.environ.get("ADMIN_EMAIL")
    sender = os.environ.get("MAIL_FROM", "Baita <hello@baitaa.com>")
    cfg = {"RESEND_API_KEY": "set" if rk else "missing", "ADMIN_EMAIL": to or "missing", "MAIL_FROM": sender}
    if not rk or not to:
        return {"ok": False, "config": cfg, "error": "Missing variable on Render: " + ", ".join(k for k in ("RESEND_API_KEY", "ADMIN_EMAIL") if cfg[k] == "missing")}
    try:
        _post_json("https://api.resend.com/emails", {"from": sender, "to": [to],
                   "subject": "Baita test email", "text": "If you can read this, Baita emails work."},
                   {"Authorization": f"Bearer {rk}"})
        return {"ok": True, "config": cfg}
    except Exception as e:
        return {"ok": False, "config": cfg, "error": str(e)[:400]}

def _safe_count(cur, conn, sql, problems):
    try:
        cur.execute(sql)
        return list(cur.fetchone().values())[0]
    except Exception as e:
        conn.rollback()
        problems.append(str(e).split("\n")[0][:200])
        return None

@app.get("/admin/stats")
def admin_stats(x_admin_secret: Optional[str] = Header(None)):
    check_admin(x_admin_secret)
    problems = []
    try:
        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        out = {
            "total_users": _safe_count(cur, conn, "SELECT COUNT(*) AS n FROM users", problems),
            "hosts": _safe_count(cur, conn, "SELECT COUNT(*) AS n FROM users WHERE role = 'host'", problems),
            "seekers": _safe_count(cur, conn, "SELECT COUNT(*) AS n FROM users WHERE role IS DISTINCT FROM 'host'", problems),
            "total_listings": _safe_count(cur, conn, "SELECT COUNT(*) AS n FROM listings", problems),
            "new_users_today": _safe_count(cur, conn, "SELECT COUNT(*) AS n FROM users WHERE created_at >= NOW() - INTERVAL '24 hours'", problems),
            "waitlist": _safe_count(cur, conn, "SELECT COUNT(*) AS n FROM waitlist", problems),
        }
        cur.close(); conn.close()
        if problems:
            print(f"Admin stats problems: {problems}")
            out["warnings"] = problems
        return out
    except Exception as e:
        print(f"Admin stats error: {e}")
        return {"error": "Database connection failed: " + str(e).split("\n")[0][:200]}

ADMIN_USER_COLS = """id, full_name, email, whatsapp, age, role, neighborhoods, rooms, budget_min, budget_max,
    move_in, bio, lang, avatar_url, created_at, updated_at, last_login_at"""

def _clean(row):
    d = dict(row)
    for k, v in d.items():
        if isinstance(v, (datetime, date)): d[k] = v.isoformat()
    return d

@app.get("/admin/users")
def admin_users(x_admin_secret: Optional[str] = Header(None), limit: int = 500, offset: int = 0, q: str = "", role: str = ""):
    check_admin(x_admin_secret)
    where, vals = [], []
    if q:
        where.append("(full_name ILIKE %s OR email ILIKE %s OR whatsapp ILIKE %s)"); vals += [f"%{q[:80]}%"] * 3
    if role in ("seeker", "host"):
        where.append("role = %s"); vals.append(role)
    w = ("WHERE " + " AND ".join(where)) if where else ""
    try:
        conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(f"SELECT COUNT(*) AS n FROM users {w}", vals)
        total = cur.fetchone()["n"]
        try:
            cur.execute(f"SELECT {ADMIN_USER_COLS} FROM users {w} ORDER BY created_at DESC LIMIT %s OFFSET %s", vals + [min(limit, 2000), offset])
        except Exception as e:
            print(f"Admin users fallback: {e}")
            conn.rollback()
            cur.execute(f"SELECT * FROM users {w} ORDER BY created_at DESC NULLS LAST LIMIT %s OFFSET %s", vals + [min(limit, 2000), offset])
        users = []
        for u in cur.fetchall():
            u = _clean(u); u.pop("password_hash", None); u.pop("session_token", None); u.pop("session_expires_at", None)
            users.append(u)
        cur.close(); conn.close()
        return {"users": users, "total": total}
    except Exception as e:
        print(f"API error: {e}")
        return {"users": [], "total": 0, "error": "Something went wrong"}

@app.get("/admin/users/new")
def admin_new_users(since: str, x_admin_secret: Optional[str] = Header(None)):
    """Accounts created after `since` (ISO time): used by the admin page for live alerts."""
    check_admin(x_admin_secret)
    try:
        t = datetime.fromisoformat(since.replace("Z", "").split("+")[0])
    except ValueError:
        raise HTTPException(status_code=400, detail="Bad date")
    conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(f"SELECT {ADMIN_USER_COLS} FROM users WHERE created_at > %s ORDER BY created_at DESC LIMIT 100", (t,))
    rows = [_clean(u) for u in cur.fetchall()]
    cur.execute("SELECT NOW() AT TIME ZONE 'UTC' AS now")
    now = cur.fetchone()["now"]
    cur.close(); conn.close()
    return {"users": rows, "server_time": now.isoformat()}

@app.get("/admin/users.csv")
def admin_users_csv(x_admin_secret: Optional[str] = Header(None)):
    check_admin(x_admin_secret)
    import csv, io
    conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(f"SELECT {ADMIN_USER_COLS} FROM users ORDER BY created_at DESC")
    rows = [_clean(u) for u in cur.fetchall()]
    cur.close(); conn.close()
    buf = io.StringIO()
    cols = [c.strip() for c in ADMIN_USER_COLS.replace("\n", " ").split(",") if c.strip() != "avatar_url"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore"); w.writeheader()
    for r in rows: w.writerow(r)
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=baita-users.csv"})

@app.get("/admin/scraper")
def admin_scraper(x_admin_secret: Optional[str] = Header(None)):
    """How the listings import is doing: last runs per source, and counts."""
    check_admin(x_admin_secret)
    conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    out = {}
    try:
        cur.execute("SELECT source, ok, fetched, new_count, error, at FROM scraper_runs ORDER BY at DESC LIMIT 30")
        out["runs"] = [dict(r, at=r["at"].isoformat() + "Z") for r in cur.fetchall()]
        cur.execute("""SELECT source, COUNT(*) FILTER (WHERE is_active) AS active, COUNT(*) AS total,
                       COUNT(*) FILTER (WHERE first_seen_at > NOW() - INTERVAL '24 hours') AS last_24h
                       FROM listings GROUP BY source ORDER BY active DESC""")
        out["sources"] = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT COUNT(*) AS c FROM push_tokens"); out["phones"] = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(*) AS c FROM alert_log WHERE sent_at > NOW() - INTERVAL '24 hours'"); out["alerts_24h"] = cur.fetchone()["c"]
    except Exception as e:
        out["error"] = str(e)[:300]
    cur.close(); conn.close()
    return out

@app.get("/admin/listings")
def admin_listings(x_admin_secret: Optional[str] = Header(None), limit: int = 100, offset: int = 0):
    check_admin(x_admin_secret)
    try:
        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM listings ORDER BY created_at DESC LIMIT %s OFFSET %s", (limit, offset))
        listings = cur.fetchall()
        cur.close(); conn.close()
        return {"listings": [dict(l) for l in listings]}
    except Exception as e:
        print(f"API error: {e}")
        return {"listings": [], "error": "Something went wrong"}

# ── MESSAGES ──────────────────────────────────────────────

class NewMessage(BaseModel):
    to_user_id: str
    listing_id: Optional[str] = None
    content: str

@app.on_event("startup")
async def create_messages_table():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                from_user_id TEXT,
                to_user_id TEXT,
                listing_id TEXT,
                content TEXT,
                is_read BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                user1_id TEXT,
                user2_id TEXT,
                listing_id TEXT,
                last_message TEXT,
                last_at TIMESTAMP DEFAULT NOW(),
                UNIQUE(user1_id, user2_id, listing_id)
            );
        """)
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"Messages table: {e}")

@app.post("/messages/send")
def send_message(msg: NewMessage, authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    content = (msg.content or "").strip()
    if not content or len(content) > 2000:
        return {"success": False, "error": "Message must be 1 to 2000 characters"}
    if msg.to_user_id == user["id"]:
        return {"success": False, "error": "Invalid recipient"}
    msg.content = content
    try:
        _c = get_db(); _k = _c.cursor()
        _k.execute("SELECT 1 FROM users WHERE id = %s", (msg.to_user_id,))
        exists = _k.fetchone(); _k.close(); _c.close()
        if not exists:
            return {"success": False, "error": "Invalid recipient"}
        msg_id = hashlib.md5(f"{user['id']}-{msg.to_user_id}-{time.time()}".encode()).hexdigest()
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO messages (id, from_user_id, to_user_id, listing_id, content)
            VALUES (%s, %s, %s, %s, %s)
        """, (msg_id, user['id'], msg.to_user_id, msg.listing_id, msg.content))
        # Upsert conversation
        conv_id = hashlib.md5(f"{min(user['id'],msg.to_user_id)}-{max(user['id'],msg.to_user_id)}-{msg.listing_id or ''}".encode()).hexdigest()
        cur.execute("""
            INSERT INTO conversations (id, user1_id, user2_id, listing_id, last_message, last_at)
            VALUES (%s, %s, %s, %s, %s, NOW())
            ON CONFLICT (user1_id, user2_id, listing_id) DO UPDATE SET
                last_message = EXCLUDED.last_message, last_at = NOW()
        """, (conv_id, min(user['id'],msg.to_user_id), max(user['id'],msg.to_user_id), msg.listing_id or '', msg.content))
        conn.commit()
        cur.close()
        conn.close()
        return {"success": True, "id": msg_id}
    except Exception as e:
        print(f"API error: {e}")
        return {"success": False, "error": "Something went wrong"}

@app.get("/messages/conversations")
def get_conversations(authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT c.*, 
                u1.full_name as user1_name, u1.avatar_url as user1_avatar, u1.role as user1_role,
                u2.full_name as user2_name, u2.avatar_url as user2_avatar, u2.role as user2_role,
                (SELECT COUNT(*) FROM messages m WHERE m.to_user_id = %s AND m.from_user_id = 
                    CASE WHEN c.user1_id = %s THEN c.user2_id ELSE c.user1_id END AND m.is_read = FALSE) as unread
            FROM conversations c
            JOIN users u1 ON u1.id = c.user1_id
            JOIN users u2 ON u2.id = c.user2_id
            WHERE c.user1_id = %s OR c.user2_id = %s
            ORDER BY c.last_at DESC
        """, (user['id'], user['id'], user['id'], user['id']))
        convs = cur.fetchall()
        cur.close()
        conn.close()
        return {"conversations": [dict(c) for c in convs]}
    except Exception as e:
        print(f"API error: {e}")
        return {"conversations": [], "error": "Something went wrong"}

@app.get("/messages/thread/{other_user_id}")
def get_thread(other_user_id: str, authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT m.*, u.full_name as sender_name, u.avatar_url as sender_avatar
            FROM messages m
            JOIN users u ON u.id = m.from_user_id
            WHERE (m.from_user_id = %s AND m.to_user_id = %s)
               OR (m.from_user_id = %s AND m.to_user_id = %s)
            ORDER BY m.created_at ASC
        """, (user['id'], other_user_id, other_user_id, user['id']))
        msgs = cur.fetchall()
        # Mark as read
        cur2 = conn.cursor()
        cur2.execute("UPDATE messages SET is_read = TRUE WHERE to_user_id = %s AND from_user_id = %s",
                     (user['id'], other_user_id))
        conn.commit()
        cur.close()
        cur2.close()
        conn.close()
        return {"messages": [dict(m) for m in msgs]}
    except Exception as e:
        print(f"API error: {e}")
        return {"messages": [], "error": "Something went wrong"}

@app.get("/messages/unread")
def get_unread_count(authorization: Optional[str] = Header(None)):
    token = authorization.replace("Bearer ", "") if authorization else None
    user = get_user_by_token(token)
    if not user:
        return {"count": 0}
    try:
        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT COUNT(*) as c FROM messages WHERE to_user_id = %s AND is_read = FALSE", (user['id'],))
        count = cur.fetchone()["c"]
        cur.close()
        conn.close()
        return {"count": count}
    except:
        return {"count": 0}

# ── MIGRATION ─────────────────────────────────────────────
@app.get("/admin/migrate")
def migrate(x_admin_secret: Optional[str] = Header(None)):
    check_admin(x_admin_secret)
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""
            ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_url TEXT;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS session_token TEXT;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP DEFAULT NOW();
        """)
        conn.commit()
        cur.close()
        conn.close()
        return {"success": True, "message": "Migration done"}
    except Exception as e:
        print(f"API error: {e}")
        return {"success": False, "error": "Something went wrong"}
