"""
Visits: owners and Baiters open time slots on a flat, renters book a place.
First come, first served: each slot has a number of places, and bookings are taken
in the order they arrive (the slot row is locked while a booking is checked).
"""
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import psycopg2.extras
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

import engine
from listings_api import member, _card

router = APIRouter(prefix="/v1")

engine.MIGRATIONS += [
    """CREATE TABLE IF NOT EXISTS visit_slots (id TEXT PRIMARY KEY, listing_id TEXT NOT NULL, owner_id TEXT NOT NULL,
       starts_at TIMESTAMP NOT NULL, duration_min INTEGER NOT NULL DEFAULT 20, capacity INTEGER NOT NULL DEFAULT 1,
       created_at TIMESTAMP DEFAULT NOW())""",
    "CREATE INDEX IF NOT EXISTS visit_slots_listing_idx ON visit_slots (listing_id, starts_at)",
    "CREATE INDEX IF NOT EXISTS visit_slots_owner_idx ON visit_slots (owner_id, starts_at)",
    """CREATE TABLE IF NOT EXISTS visit_bookings (id SERIAL PRIMARY KEY, slot_id TEXT NOT NULL, user_id TEXT NOT NULL,
       created_at TIMESTAMP DEFAULT NOW(), UNIQUE (slot_id, user_id))""",
    "CREATE INDEX IF NOT EXISTS visit_bookings_user_idx ON visit_bookings (user_id)",
]

MAX_SLOTS_PER_CALL = 40
MAX_DAYS_AHEAD = 60


def _utc(dt: datetime) -> datetime:
    """Any ISO time from the app, stored as naive UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _iso(dt: datetime) -> str:
    return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def _push(user_id, title, body, data):
    """Push to every phone of one member, in the background so the request stays fast."""
    def run():
        try:
            conn = engine.get_db(); cur = conn.cursor()
            cur.execute("SELECT token FROM push_tokens WHERE user_id = %s", (user_id,))
            tokens = [r[0] for r in cur.fetchall()]; cur.close(); conn.close()
            engine.send_push(tokens, title, body, data)
        except Exception as e:
            print(f"Visit push error: {e}")
    threading.Thread(target=run, daemon=True).start()


def _when(dt: datetime) -> str:
    # Shown in pushes; Tel Aviv time (UTC+2 in winter, +3 in summer — close enough for a notification)
    local = dt + timedelta(hours=2)
    return local.strftime("%a %d %b, %H:%M")


# ── OWNERS: OPEN AND CLOSE SLOTS ────────────────────────────────────────
class SlotIn(BaseModel):
    starts_at: datetime
    duration_min: int = 20
    capacity: int = 1


class SlotsIn(BaseModel):
    slots: List[SlotIn]


@router.post("/listings/{lid}/slots")
def add_slots(lid: str, body: SlotsIn, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    if not body.slots:
        raise HTTPException(status_code=400, detail="No slots")
    if len(body.slots) > MAX_SLOTS_PER_CALL:
        raise HTTPException(status_code=400, detail=f"At most {MAX_SLOTS_PER_CALL} slots at once")
    now = datetime.utcnow()
    rows = []
    for s in body.slots:
        start = _utc(s.starts_at)
        if start < now - timedelta(minutes=5) or start > now + timedelta(days=MAX_DAYS_AHEAD):
            raise HTTPException(status_code=400, detail="Slots must be in the next 60 days")
        if not (5 <= s.duration_min <= 180) or not (1 <= s.capacity <= 50):
            raise HTTPException(status_code=400, detail="Invalid duration or number of places")
        rows.append((secrets.token_hex(8), lid, me["id"], start, s.duration_min, s.capacity))
    conn = engine.get_db(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM listings WHERE id = %s AND owner_id = %s", (lid[:64], me["id"]))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Listing not found")
    psycopg2.extras.execute_values(
        cur, "INSERT INTO visit_slots (id, listing_id, owner_id, starts_at, duration_min, capacity) VALUES %s", rows)
    conn.commit(); cur.close(); conn.close()
    return {"success": True, "created": len(rows), "ids": [r[0] for r in rows]}


@router.delete("/slots/{sid}")
def delete_slot(sid: str, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("DELETE FROM visit_slots WHERE id = %s AND owner_id = %s RETURNING id, starts_at, listing_id", (sid[:32], me["id"]))
    slot = cur.fetchone()
    booked = []
    if slot:
        cur.execute("DELETE FROM visit_bookings WHERE slot_id = %s RETURNING user_id", (sid[:32],))
        booked = [r["user_id"] for r in cur.fetchall()]
    conn.commit(); cur.close(); conn.close()
    if not slot:
        raise HTTPException(status_code=404, detail="Slot not found")
    for uid in booked:
        _push(uid, "Visit cancelled", f"The visit on {_when(slot['starts_at'])} was cancelled by the owner.",
              {"listing_id": slot["listing_id"], "type": "visit_cancelled"})
    return {"success": True, "notified": len(booked)}


@router.get("/me/slots")
def my_slots(authorization: Optional[str] = Header(None)):
    """The owner's agenda: upcoming slots on their flats, each with the people booked, in booking order."""
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""SELECT s.*, l.neighborhood, l.hood, l.street, l.price, l.rooms
                   FROM visit_slots s JOIN listings l ON l.id = s.listing_id
                   WHERE s.owner_id = %s AND s.starts_at > NOW() - INTERVAL '2 hours'
                   ORDER BY s.starts_at LIMIT 300""", (me["id"],))
    slots = [dict(r) for r in cur.fetchall()]
    ids = [s["id"] for s in slots]
    people = {}
    if ids:
        cur.execute("""SELECT b.slot_id, b.created_at, u.id AS user_id, u.full_name, u.whatsapp
                       FROM visit_bookings b JOIN users u ON u.id = b.user_id
                       WHERE b.slot_id = ANY(%s) ORDER BY b.id""", (ids,))
        for r in cur.fetchall():
            people.setdefault(r["slot_id"], []).append(
                {"name": r["full_name"], "whatsapp": r["whatsapp"], "booked_at": _iso(r["created_at"])})
    cur.close(); conn.close()
    return {"slots": [{
        "id": s["id"], "listing_id": s["listing_id"], "starts_at": _iso(s["starts_at"]), "duration_min": s["duration_min"],
        "capacity": s["capacity"], "booked": len(people.get(s["id"], [])), "people": people.get(s["id"], []),
        "hood": s.get("hood") or s.get("neighborhood"), "street": s.get("street"), "price": s.get("price"), "rooms": s.get("rooms"),
    } for s in slots]}


# ── RENTERS: SEE AND BOOK ───────────────────────────────────────────────
@router.get("/listings/{lid}/slots")
def listing_slots(lid: str, authorization: Optional[str] = Header(None)):
    me = member(authorization, required=False)
    conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""SELECT s.id, s.starts_at, s.duration_min, s.capacity, COUNT(b.id) AS booked
                   FROM visit_slots s LEFT JOIN visit_bookings b ON b.slot_id = s.id
                   WHERE s.listing_id = %s AND s.starts_at > NOW()
                   GROUP BY s.id ORDER BY s.starts_at LIMIT 100""", (lid[:64],))
    slots = [dict(r) for r in cur.fetchall()]
    mine = {}
    if me and slots:
        cur.execute("""SELECT b.slot_id,
                              (SELECT COUNT(*) FROM visit_bookings x WHERE x.slot_id = b.slot_id AND x.id <= b.id) AS rank
                       FROM visit_bookings b WHERE b.user_id = %s AND b.slot_id = ANY(%s)""", (me["id"], [s["id"] for s in slots]))
        mine = {r["slot_id"]: r["rank"] for r in cur.fetchall()}
    cur.close(); conn.close()
    return {"slots": [{
        "id": s["id"], "starts_at": _iso(s["starts_at"]), "duration_min": s["duration_min"], "capacity": s["capacity"],
        "booked": int(s["booked"]), "left": max(0, s["capacity"] - int(s["booked"])),
        "mine": s["id"] in mine, "rank": mine.get(s["id"]),
    } for s in slots]}


@router.post("/slots/{sid}/book")
def book(sid: str, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        # Lock the slot: two renters tapping at the same moment are served one after the other
        cur.execute("""SELECT s.*, l.is_active, l.hood, l.neighborhood FROM visit_slots s JOIN listings l ON l.id = s.listing_id
                       WHERE s.id = %s FOR UPDATE OF s""", (sid[:32],))
        slot = cur.fetchone()
        if not slot:
            raise HTTPException(status_code=404, detail="Slot not found")
        if slot["owner_id"] == me["id"]:
            raise HTTPException(status_code=400, detail="This is your flat")
        if slot["starts_at"] <= datetime.utcnow():
            raise HTTPException(status_code=410, detail="This visit has already started")
        if slot["is_active"] is False:
            raise HTTPException(status_code=410, detail="This flat is no longer online")
        cur.execute("SELECT id FROM visit_bookings WHERE slot_id = %s AND user_id = %s", (sid, me["id"]))
        if cur.fetchone():
            raise HTTPException(status_code=409, detail="already_booked")
        cur.execute("SELECT COUNT(*) AS n FROM visit_bookings WHERE slot_id = %s", (sid,))
        n = cur.fetchone()["n"]
        if n >= slot["capacity"]:
            raise HTTPException(status_code=409, detail="full")
        cur.execute("INSERT INTO visit_bookings (slot_id, user_id) VALUES (%s, %s)", (sid, me["id"]))
        conn.commit()
    except HTTPException:
        conn.rollback(); cur.close(); conn.close()
        raise
    cur.close(); conn.close()
    rank = n + 1
    first = (me.get("full_name") or "Someone").split(" ")[0]
    _push(slot["owner_id"], "New visit booked",
          f"{first} booked {_when(slot['starts_at'])} ({rank}/{slot['capacity']})",
          {"listing_id": slot["listing_id"], "type": "visit_booked"})
    return {"success": True, "rank": rank, "capacity": slot["capacity"], "left": slot["capacity"] - rank}


@router.delete("/slots/{sid}/book")
def cancel_booking(sid: str, authorization: Optional[str] = Header(None)):
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""DELETE FROM visit_bookings b USING visit_slots s
                   WHERE b.slot_id = s.id AND b.slot_id = %s AND b.user_id = %s AND s.starts_at > NOW()
                   RETURNING s.owner_id, s.starts_at, s.listing_id""", (sid[:32], me["id"]))
    row = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Booking not found")
    first = (me.get("full_name") or "Someone").split(" ")[0]
    _push(row["owner_id"], "Visit cancelled", f"{first} cancelled {_when(row['starts_at'])}. The place is free again.",
          {"listing_id": row["listing_id"], "type": "visit_freed"})
    return {"success": True}


@router.get("/me/visits")
def my_visits(authorization: Optional[str] = Header(None)):
    """The renter's upcoming visits, with the flat and their place in the line."""
    me = member(authorization)
    conn = engine.get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""SELECT s.id AS slot_id, s.starts_at, s.duration_min, s.capacity,
                          (SELECT COUNT(*) FROM visit_bookings x WHERE x.slot_id = s.id AND x.id <= b.id) AS rank,
                          l.*
                   FROM visit_bookings b JOIN visit_slots s ON s.id = b.slot_id JOIN listings l ON l.id = s.listing_id
                   WHERE b.user_id = %s AND s.starts_at > NOW() - INTERVAL '1 hour'
                   ORDER BY s.starts_at""", (me["id"],))
    rows = [dict(r) for r in cur.fetchall()]; cur.close(); conn.close()
    out = []
    for r in rows:
        out.append({"slot_id": r["slot_id"], "starts_at": _iso(r["starts_at"]), "duration_min": r["duration_min"],
                    "capacity": r["capacity"], "rank": r["rank"], "listing": _card(r),
                    "contact": {"name": r.get("contact_name"), "phone": r.get("contact_phone")}})
    return {"visits": out}
