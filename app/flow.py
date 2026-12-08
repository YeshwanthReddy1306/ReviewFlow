"""Core logic: schedule review requests, send due messages, record clicks, report."""
import os
from datetime import datetime, timedelta

from .db import DEFAULT_TEMPLATE, iso, new_token, utcnow
from .senders import RecipientOptedOut, SendError

BASE_URL = os.getenv("BASE_URL", "http://localhost:8000")


def create_business(conn, name, review_url, channel="sms", delay_minutes=60,
                    followup_hours=48, sms_template=None, cooldown_days=90) -> dict:
    api_key = new_token() + new_token()
    cur = conn.execute(
        "INSERT INTO businesses (name, review_url, api_key, channel, delay_minutes,"
        " followup_hours, cooldown_days, sms_template, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (name, review_url, api_key, channel, delay_minutes, followup_hours, cooldown_days,
         sms_template or DEFAULT_TEMPLATE, iso(utcnow())))
    return {"id": cur.lastrowid, "api_key": api_key}


def business_by_key(conn, api_key):
    return conn.execute("SELECT * FROM businesses WHERE api_key = ?", (api_key,)).fetchone()


def in_cooldown(conn, business, phone=None, email=None, now: datetime | None = None) -> bool:
    """True if this customer already got a review request from this business
    within its cooldown window (repeat customers aren't asked again so soon)."""
    days = business["cooldown_days"]
    if not days:
        return False
    contact_col, contact = ("phone", phone) if business["channel"] == "sms" else ("email", email)
    if not contact:
        return False
    cutoff = iso((now or utcnow()) - timedelta(days=days))
    row = conn.execute(
        f"SELECT 1 FROM jobs j JOIN messages m ON m.job_id = j.id"
        f" WHERE j.business_id = ? AND j.{contact_col} = ? AND j.completed_at >= ? LIMIT 1",
        (business["id"], contact, cutoff)).fetchone()
    return row is not None


def record_job(conn, business, customer_name, phone=None, email=None,
               now: datetime | None = None) -> int:
    """A job was completed: schedule the review request and one follow-up.

    The job is always recorded, but no messages are scheduled if the customer
    is still inside the business's cooldown window from an earlier request."""
    now = now or utcnow()
    if business["channel"] == "sms" and not phone:
        raise ValueError("phone is required for SMS businesses")
    if business["channel"] == "email" and not email:
        raise ValueError("email is required for email businesses")
    cooling = in_cooldown(conn, business, phone, email, now)
    job_id = conn.execute(
        "INSERT INTO jobs (business_id, customer_name, phone, email, completed_at)"
        " VALUES (?,?,?,?,?)", (business["id"], customer_name, phone, email, iso(now))).lastrowid
    if cooling:
        return job_id
    first_due = now + timedelta(minutes=business["delay_minutes"])
    followup_due = first_due + timedelta(hours=business["followup_hours"])
    for kind, due in (("initial", first_due), ("followup", followup_due)):
        conn.execute("INSERT INTO messages (job_id, kind, token, due_at) VALUES (?,?,?,?)",
                     (job_id, kind, new_token(), iso(due)))
    return job_id


def _job_clicked(conn, job_id) -> bool:
    row = conn.execute("SELECT 1 FROM clicks c JOIN messages m ON m.id = c.message_id"
                       " WHERE m.job_id = ? LIMIT 1", (job_id,)).fetchone()
    return row is not None


def _opted_out(conn, phone) -> bool:
    return bool(phone) and conn.execute(
        "SELECT 1 FROM optouts WHERE phone = ?", (phone,)).fetchone() is not None


def process_due(conn, sender, now: datetime | None = None) -> dict:
    """Send every pending message whose time has come. Safe to run repeatedly."""
    now = now or utcnow()
    rows = conn.execute(
        "SELECT m.*, j.customer_name, j.phone, j.email, b.name AS business,"
        " b.channel, b.sms_template FROM messages m"
        " JOIN jobs j ON j.id = m.job_id JOIN businesses b ON b.id = j.business_id"
        " WHERE m.status = 'pending' AND m.due_at <= ? ORDER BY m.due_at",
        (iso(now),)).fetchall()
    counts = {"sent": 0, "skipped": 0, "failed": 0}
    for m in rows:
        if (m["kind"] == "followup" and _job_clicked(conn, m["job_id"])) or _opted_out(conn, m["phone"]):
            conn.execute("UPDATE messages SET status='skipped' WHERE id=?", (m["id"],))
            counts["skipped"] += 1
            continue
        link = f"{BASE_URL}/r/{m['token']}"
        first_name = m["customer_name"].split()[0]
        body = m["sms_template"].format(first_name=first_name, business=m["business"], link=link)
        if m["kind"] == "followup":
            body = "Just a friendly reminder - " + body[0].lower() + body[1:]
        to = m["phone"] if m["channel"] == "sms" else m["email"]
        try:
            sender.send(to, body, subject=f"How did we do, {first_name}?")
            conn.execute("UPDATE messages SET status='sent', sent_at=? WHERE id=?",
                         (iso(now), m["id"]))
            counts["sent"] += 1
        except RecipientOptedOut as exc:
            # Carrier says this number replied STOP: record the opt-out so the
            # reminder (and any future job) never tries this number again.
            if m["phone"]:
                opt_out(conn, m["phone"], now)
            conn.execute("UPDATE messages SET status='skipped', error=? WHERE id=?",
                         (str(exc)[:300], m["id"]))
            counts["skipped"] += 1
        except SendError as exc:
            conn.execute("UPDATE messages SET status='failed', error=? WHERE id=?",
                         (str(exc)[:300], m["id"]))
            counts["failed"] += 1
    return counts


def record_click(conn, token, now: datetime | None = None):
    """Log the click and return the review URL to redirect to (None if unknown token)."""
    row = conn.execute("SELECT m.id, b.review_url FROM messages m JOIN jobs j ON j.id = m.job_id"
                       " JOIN businesses b ON b.id = j.business_id WHERE m.token = ?",
                       (token,)).fetchone()
    if row is None:
        return None
    conn.execute("INSERT INTO clicks (message_id, clicked_at) VALUES (?,?)",
                 (row["id"], iso(now or utcnow())))
    return row["review_url"]


def opt_out(conn, phone, now: datetime | None = None) -> None:
    conn.execute("INSERT OR IGNORE INTO optouts (phone, opted_out_at) VALUES (?,?)",
                 (phone, iso(now or utcnow())))


def record_rating(conn, business_id, rating, review_count, now: datetime | None = None) -> None:
    """Store a snapshot of the business's Google rating and review count."""
    if not 1.0 <= rating <= 5.0:
        raise ValueError("rating must be between 1 and 5")
    if review_count < 0:
        raise ValueError("review_count cannot be negative")
    conn.execute("INSERT INTO rating_snapshots (business_id, rating, review_count, recorded_at)"
                 " VALUES (?,?,?,?)", (business_id, rating, review_count, iso(now or utcnow())))


def rating_summary(conn, business_id) -> dict | None:
    """First and latest snapshot, so the report can show the change. None if no snapshots."""
    rows = conn.execute("SELECT rating, review_count, recorded_at FROM rating_snapshots"
                        " WHERE business_id=? ORDER BY recorded_at, id", (business_id,)).fetchall()
    if not rows:
        return None
    first, last = rows[0], rows[-1]
    return {
        "rating": last["rating"],
        "review_count": last["review_count"],
        "start_rating": first["rating"],
        "start_review_count": first["review_count"],
        "rating_change": round(last["rating"] - first["rating"], 2),
        "reviews_gained": last["review_count"] - first["review_count"],
        "since": first["recorded_at"],
        "snapshots": len(rows),
    }


def stats(conn, business_id) -> dict:
    jobs = conn.execute("SELECT COUNT(*) FROM jobs WHERE business_id=?", (business_id,)).fetchone()[0]
    sent = conn.execute("SELECT COUNT(*) FROM messages m JOIN jobs j ON j.id=m.job_id"
                        " WHERE j.business_id=? AND m.status='sent'", (business_id,)).fetchone()[0]
    clicked = conn.execute("SELECT COUNT(DISTINCT m.job_id) FROM clicks c"
                           " JOIN messages m ON m.id=c.message_id JOIN jobs j ON j.id=m.job_id"
                           " WHERE j.business_id=?", (business_id,)).fetchone()[0]
    via_followup = conn.execute(
        "SELECT COUNT(DISTINCT m.job_id) FROM clicks c JOIN messages m ON m.id=c.message_id"
        " JOIN jobs j ON j.id=m.job_id WHERE j.business_id=? AND m.kind='followup'",
        (business_id,)).fetchone()[0]
    return {
        "jobs_completed": jobs,
        "messages_sent": sent,
        "customers_clicked": clicked,
        "click_rate": round(clicked / jobs, 3) if jobs else 0.0,
        "clicks_from_followup": via_followup,
        "google": rating_summary(conn, business_id),
    }
