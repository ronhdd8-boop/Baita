"""
Baita listings import (the Render "Background Worker").

Every few minutes: fetches the Tel Aviv rentals from each source, saves them, and pings
the members whose search fits each new flat. Every run is logged in scraper_runs, which
the admin shows (/admin/scraper), so a source that stops working is seen at once.

Run once to test:   python scraper.py once
Run for good:       python scraper.py          (Procfile: scraper: python scraper.py)

Environment: DATABASE_URL (same as the API), SCRAPE_EVERY (seconds, default 300),
SOURCES (default "yad2").
"""
import os
import sys
import time
import random
import traceback

import requests

import engine

EVERY = int(os.environ.get("SCRAPE_EVERY", "300"))
SOURCES = [s.strip() for s in os.environ.get("SOURCES", "yad2").split(",") if s.strip()]
TEL_AVIV_YAD2 = "5000"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")


class Blocked(Exception):
    """The source answered, but not with data (anti-robot page, captcha…)."""


def _get_json(url, params, referer):
    r = requests.get(url, params=params, timeout=25, headers={
        "User-Agent": UA, "Accept": "application/json, text/plain, */*", "Accept-Language": "he-IL,he;q=0.9,en;q=0.8",
        "Referer": referer, "Origin": referer.rstrip("/")})
    if r.status_code in (403, 429):
        raise Blocked(f"HTTP {r.status_code}")
    r.raise_for_status()
    if "json" not in r.headers.get("content-type", ""):
        raise Blocked("Answer is not data (captcha page?)")
    return r.json()


def _num(v):
    try:
        if v in (None, ""):
            return None
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


# ── YAD2 ────────────────────────────────────────────────────────────────
def _yad2_item(m):
    addr = m.get("address") or {}
    txt = lambda k: ((addr.get(k) or {}).get("text") or "") if isinstance(addr.get(k), dict) else ""
    det = m.get("additionalDetails") or {}
    meta = m.get("metaData") or {}
    coords = addr.get("coords") or {}
    house = addr.get("house") or {}
    token = m.get("token") or m.get("orderId") or m.get("id")
    if not token:
        return None
    imgs = [u for u in ([meta.get("coverImage")] + list(meta.get("images") or [])) if isinstance(u, str) and u.startswith("http")]
    tags = " ".join(str((t or {}).get("name", "")) for t in (m.get("tags") or []) if isinstance(t, dict))
    rooms = _num(det.get("roomsCount"))
    hood_raw, street = txt("neighborhood"), txt("street")
    return {
        "id": engine.make_id("yad2", token), "source": "Yad2",
        "url": f"https://www.yad2.co.il/realestate/item/{token}",
        "title": " · ".join(x for x in [((det.get("property") or {}).get("text") if isinstance(det.get("property"), dict) else ""),
                                         street, hood_raw] if x) or "Yad2 listing",
        "neighborhood": hood_raw, "street": street, "city": "Tel Aviv",
        "hood": engine.canonical_hood(hood_raw, street),
        "rooms": rooms, "sqm": int(_num(det.get("squareMeter")) or 0) or None,
        "floor": int(_num(house.get("floor"))) if _num(house.get("floor")) is not None else None,
        "price": int(_num(m.get("price")) or 0) or None,
        "lat": _num(coords.get("lat")), "lng": _num(coords.get("lon")),
        "images": imgs[:12], "is_agent": (m.get("adType") or "").lower() in ("agency", "commercial"),
        "balcony": True if "מרפסת" in tags else None, "parking": True if "חניה" in tags else None,
        "elevator": True if "מעלית" in tags else None, "mamad": True if "ממ" in tags else None,
        "furnished": True if "ריהוט" in tags or "מרוהט" in tags else None,
        "pets": True if "חיות" in tags else None, "description": "",
    }


def fetch_yad2():
    """Tel Aviv rentals from Yad2's map feed. The feed returns a few hundred flats per call, so we ask in price bands."""
    out, seen = [], set()
    bands = [(0, 4500), (4500, 5500), (5500, 6500), (6500, 7500), (7500, 9000), (9000, 11000), (11000, 15000), (15000, 100000)]
    for lo, hi in bands:
        data = _get_json("https://gw.yad2.co.il/realestate-feed/rent/map",
                         {"city": TEL_AVIV_YAD2, "minPrice": lo, "maxPrice": hi}, "https://www.yad2.co.il/")
        markers = ((data or {}).get("data") or {}).get("markers") or []
        for m in markers:
            it = _yad2_item(m)
            if it and it["id"] not in seen:
                seen.add(it["id"]); out.append(it)
        time.sleep(random.uniform(1.5, 3.5))   # gentle: one call every few seconds
    return out


FETCHERS = {"yad2": ("Yad2", fetch_yad2)}


# ── ONE RUN ─────────────────────────────────────────────────────────────
def run_source(key):
    name, fetch = FETCHERS[key]
    ok, fetched, new_ids, drops, err = False, 0, [], [], None
    try:
        items = fetch()
        fetched = len(items)
        conn = engine.get_db(); cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM listings WHERE source = %s", (name,))
        first_import = cur.fetchone()[0] == 0
        for it in items:
            try:
                res = engine.upsert_listing(cur, it)
                if res == "new": new_ids.append(it["id"])
                elif res == "price_drop": drops.append(it["id"])
            except Exception as e:
                conn.rollback(); print(f"[{name}] skip one: {e}")
        # a flat not seen for 3 days is gone (rented or removed)
        cur.execute("""UPDATE listings SET is_active = FALSE WHERE source = %s AND is_active
                       AND last_seen_at < NOW() - INTERVAL '3 days'""", (name,))
        conn.commit(); cur.close(); conn.close()
        ok = fetched > 0
        if not ok:
            err = "No listings in the answer (format changed?)"
        # The very first import fills the base: no alerts for thousands of 'new' flats at once
        if first_import:
            conn = engine.get_db(); cur = conn.cursor()
            cur.execute("UPDATE listings SET alerted = TRUE WHERE id = ANY(%s)", (new_ids,))
            conn.commit(); cur.close(); conn.close()
        else:
            engine.alert_for(new_ids, "new")
            engine.alert_for(drops, "price_drop")
    except Blocked as e:
        err = f"Blocked by {name}: {e}"
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        traceback.print_exc()
    try:
        conn = engine.get_db(); cur = conn.cursor()
        cur.execute("INSERT INTO scraper_runs (source, ok, fetched, new_count, error) VALUES (%s,%s,%s,%s,%s)",
                    (name, ok, fetched, len(new_ids), (err or "")[:500] or None))
        cur.execute("DELETE FROM scraper_runs WHERE at < NOW() - INTERVAL '14 days'")
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print(f"Could not log the run: {e}")
    print(f"[{name}] ok={ok} fetched={fetched} new={len(new_ids)} drops={len(drops)} {err or ''}")
    return ok


def main():
    engine.migrate()
    once = len(sys.argv) > 1 and sys.argv[1] == "once"
    while True:
        for key in SOURCES:
            if key in FETCHERS:
                run_source(key)
        if once:
            break
        time.sleep(EVERY + random.uniform(-30, 30))


if __name__ == "__main__":
    main()
