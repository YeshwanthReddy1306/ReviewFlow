"""Simulations for demos. Each run uses its own throwaway database, so it works
on serverless hosts like Vercel where nothing persists between requests.
Nothing is ever really sent: the dry-run sender only records messages."""
import os
import random
import tempfile
from datetime import datetime, timedelta, timezone

from . import db, flow
from .senders import DryRunSender

NAMES = ["Jane Doe", "Sam Lee", "Maria Garcia", "Tom Wright", "Priya Shah", "Chris Moore",
         "Ana Silva", "Ben Carter", "Lucy Hall", "Omar Khan", "Emma Clark", "Leo Young"]
START = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)


def _token(body: str) -> str:
    return body.split("/r/")[1].split()[0]


def single_job(business: str, customer: str, outcome: str, base_url: str) -> dict:
    """Walk one job through the flow. outcome: 'first' | 'reminder' | 'none'."""
    saved, flow.BASE_URL = flow.BASE_URL, base_url
    try:
        return _single_job(business, customer, outcome)
    finally:
        flow.BASE_URL = saved


def _single_job(business: str, customer: str, outcome: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "sim.db")
        db.init_db(path)
        sender = DryRunSender(verbose=False)
        events = []
        with db.connect(path) as conn:
            b = flow.create_business(conn, business, "https://g.page/r/example/review",
                                     delay_minutes=60, followup_hours=48)
            biz = flow.business_by_key(conn, b["api_key"])
            flow.record_job(conn, biz, customer, phone="+15550001234", now=START)
            events.append((START, "Job marked complete", f"{customer}'s job is done. "
                           "ReviewFlow schedules a review request for 1 hour later."))
            t1 = START + timedelta(hours=1)
            flow.process_due(conn, sender, now=t1)
            events.append((t1, "Review request sent (text)", sender.outbox[0]["body"]))
            if outcome == "first":
                t = t1 + timedelta(minutes=20)
                flow.record_click(conn, _token(sender.outbox[0]["body"]), now=t)
                events.append((t, "Customer clicked", "Redirected to the Google review page."))
            t2 = t1 + timedelta(hours=48)
            res = flow.process_due(conn, sender, now=t2)
            if res["skipped"]:
                events.append((t2, "Reminder skipped", "The customer already clicked, "
                               "so no reminder is sent."))
            else:
                events.append((t2, "Reminder sent (no click yet)", sender.outbox[-1]["body"]))
                if outcome == "reminder":
                    t = t2 + timedelta(hours=3)
                    flow.record_click(conn, _token(sender.outbox[-1]["body"]), now=t)
                    events.append((t, "Customer clicked the reminder",
                                   "Redirected to the Google review page."))
                else:
                    events.append((t2 + timedelta(hours=1), "No further messages",
                                   "ReviewFlow sends at most one reminder per job."))
            stats = flow.stats(conn, biz["id"])
    return {"events": events, "stats": stats}


def month(base_url: str, seed: int = 7) -> dict:
    """30 simulated days for a demo plumbing business."""
    saved, flow.BASE_URL = flow.BASE_URL, base_url
    try:
        return _month(seed)
    finally:
        flow.BASE_URL = saved


def _month(seed: int) -> dict:
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "month.db")
        db.init_db(path)
        sender = DryRunSender(verbose=False)
        with db.connect(path) as conn:
            b = flow.create_business(conn, "Ace Plumbing (demo)", "https://g.page/r/example/review",
                                     delay_minutes=60, followup_hours=48)
            biz = flow.business_by_key(conn, b["api_key"])
            for day in range(30):
                for _ in range(rng.randint(1, 3)):
                    done = START + timedelta(days=day, hours=rng.randint(0, 8))
                    flow.record_job(conn, biz, rng.choice(NAMES),
                                    phone=f"+1555{rng.randint(1000000, 9999999)}", now=done)
            flow.record_rating(conn, biz["id"], 4.2, 41, now=START)
            now = START
            while now < START + timedelta(days=33):
                before = len(sender.outbox)
                flow.process_due(conn, sender, now=now)
                for msg in sender.outbox[before:]:
                    reminder = msg["body"].startswith("Just a friendly reminder")
                    if rng.random() < (0.25 if reminder else 0.35):
                        flow.record_click(conn, _token(msg["body"]), now=now)
                now += timedelta(hours=1)
            st = flow.stats(conn, biz["id"])
            # Simulated outcome: some clicks turn into published reviews, nudging the average up.
            gained = round(st["customers_clicked"] * 0.55)
            flow.record_rating(conn, biz["id"], 4.6, 41 + gained, now=START + timedelta(days=30))
            return {"name": "Ace Plumbing (demo)", "stats": flow.stats(conn, biz["id"])}
