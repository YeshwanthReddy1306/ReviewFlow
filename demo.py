"""Simulate 30 days for a demo plumbing business, without sending anything.

    python demo.py            -> prints the messages and writes demo_report.html

Use the output in a Loom: show a job coming in, the text going out,
the reminder, and the results report the business owner receives.
"""
import os
import random
from datetime import datetime, timedelta, timezone

os.environ.setdefault("REVIEWFLOW_DB", "demo.db")
os.environ.setdefault("BASE_URL", "https://reviews.example.com")

from app import db, flow  # noqa: E402
from app.senders import DryRunSender  # noqa: E402

NAMES = ["Jane Doe", "Sam Lee", "Maria Garcia", "Tom Wright", "Priya Shah", "Chris Moore",
         "Ana Silva", "Ben Carter", "Lucy Hall", "Omar Khan", "Emma Clark", "Leo Young"]

if os.path.exists(os.environ["REVIEWFLOW_DB"]):
    os.remove(os.environ["REVIEWFLOW_DB"])
db.init_db()
random.seed(7)
start = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
sender = DryRunSender()

with db.connect() as conn:
    b = flow.create_business(conn, "Ace Plumbing (demo)", "https://g.page/r/ace-demo/review",
                             delay_minutes=60, followup_hours=48)
    biz = flow.business_by_key(conn, b["api_key"])
    for day in range(30):
        for _ in range(random.randint(1, 3)):
            done = start + timedelta(days=day, hours=random.randint(0, 8))
            flow.record_job(conn, biz, random.choice(NAMES),
                            phone=f"+1555{random.randint(1000000, 9999999)}", now=done)
    # run the scheduler hour by hour; some customers click each message
    now = start
    while now < start + timedelta(days=33):
        before = len(sender.outbox)
        flow.process_due(conn, sender, now=now)
        for msg in sender.outbox[before:]:
            token = msg["body"].split("/r/")[1].split()[0]
            is_reminder = msg["body"].startswith("Just a friendly reminder")
            if random.random() < (0.25 if is_reminder else 0.35):
                flow.record_click(conn, token, now=now)
        now += timedelta(hours=1)
    s = flow.stats(conn, biz["id"])

print("\n30-day results:", s)
from fastapi.testclient import TestClient  # noqa: E402
os.environ["RUN_SCHEDULER"] = "0"
from app import main  # noqa: E402
with TestClient(main.app) as client:
    html = client.get(f"/report/{b['id']}?key={b['api_key']}").text
banner = ('<p style="background:#fff4d6;padding:8px 12px;border-radius:6px">'
          'Demo with simulated data. Not real client results.</p>')
html = html.replace("<h1>", banner + "<h1>", 1)
with open("demo_report.html", "w") as f:
    f.write(html)
print("Report written to demo_report.html")
