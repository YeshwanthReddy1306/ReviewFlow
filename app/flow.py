"""Core logic: schedule review requests, send due messages, record clicks, report."""
import json
import os
from datetime import datetime, timedelta

from .db import DEFAULT_TEMPLATE, iso, new_token, utcnow
from .senders import RecipientOptedOut, SendError, SendUnknown

BASE_URL = os.getenv("BASE_URL", "http://localhost:8000")


def _clean_delays(job_type_delays) -> dict:
    """Normalise {"Painting ": 1440} to {"painting": 1440}; reject bad values."""
    clean = {}
    for name, minutes in (job_type_delays or {}).items():
        key = str(name).strip().lower()
        if not key:
            raise ValueError("job type names cannot be empty")
        if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 0:
            raise ValueError(f"delay for '{name}' must be a whole number of minutes, 0 or more")
        clean[key] = minutes
    return clean


def create_business(conn, name, review_url, channel="sms", delay_minutes=60,
                    followup_hours=48, sms_template=None, cooldown_days=90,
                    job_type_delays=None) -> dict:
    api_key = new_token() + new_token()
    delays = _clean_delays(job_type_delays)
    cur = conn.execute(
        "INSERT INTO businesses (name, review_url, api_key, channel, delay_minutes,"
        " followup_hours, cooldown_days, job_type_delays, sms_template, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (name, review_url, api_key, channel, delay_minutes, followup_hours, cooldown_days,
         json.dumps(delays), sms_template or DEFAULT_TEMPLATE, iso(utcnow())))
    return {"id": cur.lastrowid, "api_key": api_key}


def first_ask_delay(business, job_type=None, ask_after_minutes=None) -> int:
    """Minutes to wait before the first review request.

    Order of priority: a delay set on the job itself (the tech knows it will be
    slow), then the business's delay for that job type, then the business default."""
    if ask_after_minutes is not None:
        return ask_after_minutes
    delays = json.loads(business["job_type_delays"] or "{}")
    key = (job_type or "").strip().lower()
    if key and key in delays:
        return delays[key]
    return business["delay_minutes"]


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
               now: datetime | None = None, job_type=None, ask_after_minutes=None) -> int:
    """A job was completed: schedule the review request and one follow-up.

    The job is always recorded, but no messages are scheduled if the customer
    is still inside the business's cooldown window from an earlier request.
    `job_type` picks the business's delay for that kind of job, and
    `ask_after_minutes` overrides the delay for this one job."""
    now = now or utcnow()
    if ask_after_minutes is not None and (isinstance(ask_after_minutes, bool)
                                          or not isinstance(ask_after_minutes, int)
                                          or ask_after_minutes < 0):
        raise ValueError("ask_after_minutes must be a whole number of minutes, 0 or more")
    job_type = (job_type or "").strip().lower() or None
    if business["channel"] == "sms" and not phone:
        raise ValueError("phone is required for SMS businesses")
    if business["channel"] == "email" and not email:
        raise ValueError("email is required for email businesses")
    cooling = in_cooldown(conn, business, phone, email, now)
    job_id = conn.execute(
        "INSERT INTO jobs (business_id, customer_name, phone, email, completed_at,"
        " job_type, ask_after_minutes) VALUES (?,?,?,?,?,?,?)",
        (business["id"], customer_name, phone, email, iso(now), job_type,
         ask_after_minutes)).lastrowid
    if cooling:
        return job_id
    first_due = now + timedelta(minutes=first_ask_delay(business, job_type, ask_after_minutes))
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
    counts = {"sent": 0, "skipped": 0, "failed": 0, "unknown": 0}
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
        except SendUnknown as exc:
            # Might have been delivered. Park it as 'unknown': it is never picked up
            # again by this loop, so a timeout cannot turn into a double text.
            conn.execute("UPDATE messages SET status='unknown', error=? WHERE id=?",
                         (str(exc)[:300], m["id"]))
            counts["unknown"] += 1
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


def delivery_summary(conn, business_id) -> dict:
    """Sort every job into one bucket, so non-engagement isn't confused with non-delivery.

    delivered      at least one message reached the carrier (customer could have clicked)
    failed         nothing was delivered and a send definitely failed (bad number, carrier error)
    unknown        a send timed out or dropped: it may or may not have gone, so it is not retried
    opted_out      nothing was delivered because the customer had opted out (STOP or 21610)
    asked_recently no request was scheduled: the customer was asked within the cooldown window
    pending        nothing sent yet, a message is still waiting for its time
    """
    rows = conn.execute(
        "SELECT COUNT(m.id) AS n,"
        " COALESCE(SUM(m.status = 'sent'), 0) AS sent,"
        " COALESCE(SUM(m.status = 'failed'), 0) AS failed,"
        " COALESCE(SUM(m.status = 'unknown'), 0) AS unknown,"
        " COALESCE(SUM(m.status = 'pending'), 0) AS pending,"
        " EXISTS (SELECT 1 FROM optouts o WHERE o.phone = j.phone) AS opted"
        " FROM jobs j LEFT JOIN messages m ON m.job_id = j.id"
        " WHERE j.business_id = ? GROUP BY j.id", (business_id,)).fetchall()
    out = {"delivered": 0, "failed": 0, "unknown": 0, "opted_out": 0, "asked_recently": 0,
           "pending": 0}
    for r in rows:
        if r["sent"]:
            out["delivered"] += 1
        elif r["opted"]:
            out["opted_out"] += 1
        elif r["unknown"]:
            out["unknown"] += 1
        elif r["failed"]:
            out["failed"] += 1
        elif r["n"] == 0:
            out["asked_recently"] += 1
        elif r["pending"]:
            out["pending"] += 1
        else:
            out["opted_out"] += 1
    return out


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
    delivery = delivery_summary(conn, business_id)
    reached = delivery["delivered"]
    return {
        "jobs_completed": jobs,
        "messages_sent": sent,
        "customers_reached": reached,
        "customers_clicked": clicked,
        # Share of customers who actually received a request, not of all jobs.
        "click_rate": round(clicked / reached, 3) if reached else 0.0,
        "clicks_from_followup": via_followup,
        "not_reached": {k: v for k, v in delivery.items() if k != "delivered"},
        "google": rating_summary(conn, business_id),
    }
