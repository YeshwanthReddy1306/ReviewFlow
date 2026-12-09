from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import db, flow
from app.senders import DryRunSender, SendError

T0 = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path):
    path = str(tmp_path / "t.db")
    db.init_db(path)
    with db.connect(path) as c:
        yield c


@pytest.fixture
def biz(conn):
    b = flow.create_business(conn, "Ace Plumbing", "https://g.page/r/ace/review",
                             delay_minutes=60, followup_hours=48)
    return flow.business_by_key(conn, b["api_key"])


def test_nothing_sent_before_delay(conn, biz):
    flow.record_job(conn, biz, "Jane Doe", phone="+15550001111", now=T0)
    out = DryRunSender()
    assert flow.process_due(conn, out, now=T0 + timedelta(minutes=59))["sent"] == 0
    assert out.outbox == []


def test_initial_then_followup_when_no_click(conn, biz):
    flow.record_job(conn, biz, "Jane Doe", phone="+15550001111", now=T0)
    out = DryRunSender()
    assert flow.process_due(conn, out, now=T0 + timedelta(hours=1))["sent"] == 1
    assert "Hi Jane" in out.outbox[0]["body"] and "Ace Plumbing" in out.outbox[0]["body"]
    assert flow.process_due(conn, out, now=T0 + timedelta(hours=49))["sent"] == 1
    assert out.outbox[1]["body"].startswith("Just a friendly reminder")


def test_followup_skipped_after_click(conn, biz):
    flow.record_job(conn, biz, "Jane Doe", phone="+15550001111", now=T0)
    out = DryRunSender()
    flow.process_due(conn, out, now=T0 + timedelta(hours=1))
    token = out.outbox[0]["body"].split("/r/")[1].split()[0]
    assert flow.record_click(conn, token) == "https://g.page/r/ace/review"
    res = flow.process_due(conn, out, now=T0 + timedelta(hours=49))
    assert res == {"sent": 0, "skipped": 1, "failed": 0}
    s = flow.stats(conn, biz["id"])
    assert s["customers_clicked"] == 1 and s["click_rate"] == 1.0


def test_opted_out_number_is_never_texted(conn, biz):
    flow.opt_out(conn, "+15550001111")
    flow.record_job(conn, biz, "Jane Doe", phone="+15550001111", now=T0)
    out = DryRunSender()
    assert flow.process_due(conn, out, now=T0 + timedelta(hours=1))["skipped"] == 1
    assert out.outbox == []


def test_send_failure_is_recorded_not_raised(conn, biz):
    class Broken:
        def send(self, *a, **k):
            raise SendError("carrier blocked")
    flow.record_job(conn, biz, "Jane Doe", phone="+15550001111", now=T0)
    assert flow.process_due(conn, Broken(), now=T0 + timedelta(hours=1))["failed"] == 1
    err = conn.execute("SELECT error FROM messages WHERE status='failed'").fetchone()[0]
    assert "carrier blocked" in err


def test_sms_business_requires_phone(conn, biz):
    with pytest.raises(ValueError):
        flow.record_job(conn, biz, "No Phone", email="a@b.com")


def test_api_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("RUN_SCHEDULER", "0")
    from app import main
    monkeypatch.setattr(main, "ADMIN_KEY", "admin")
    with TestClient(main.app) as client:
        r = client.post("/businesses", headers={"x-admin-key": "admin"},
                        json={"name": "Ace", "review_url": "https://g.page/r/ace/review"})
        assert r.status_code == 200
        bid, key = r.json()["id"], r.json()["api_key"]
        assert client.post("/businesses", headers={"x-admin-key": "nope"},
                           json={"name": "X", "review_url": "https://x.com"}).status_code == 401
        r = client.post("/jobs", headers={"x-api-key": key},
                        json={"customer_name": "Sam Lee", "phone": "+15550002222"})
        assert r.status_code == 201
        assert client.post("/jobs", headers={"x-api-key": "bad"},
                           json={"customer_name": "S"}).status_code == 401
        with db.connect() as c:
            token = c.execute("SELECT token FROM messages WHERE kind='initial'").fetchone()[0]
        r = client.get(f"/r/{token}", follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "https://g.page/r/ace/review"
        assert client.get(f"/stats/{bid}?key={key}").json()["customers_clicked"] == 1
        assert "Ace: review requests" in client.get(f"/report/{bid}?key={key}").text
        assert client.post("/sms/inbound", data={"From": "+15550002222", "Body": "stop"}).status_code == 200
        with db.connect() as c:
            assert c.execute("SELECT COUNT(*) FROM optouts").fetchone()[0] == 1


def test_demo_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "demo.db"))
    monkeypatch.setenv("RUN_SCHEDULER", "0")
    from app import main
    with TestClient(main.app) as client:
        assert "Run the demo" in client.get("/").text
        for outcome, expect, absent in [
            ("first", "Reminder skipped", "Reminder sent"),
            ("reminder", "Customer clicked the reminder", "Reminder skipped"),
            ("none", "No further messages", "Customer clicked"),
        ]:
            page = client.post("/demo", data={"business": "Bob's <Pipes>", "customer": "Jane Doe",
                                              "outcome": outcome}).text
            assert expect in page and absent not in page
            assert "Bob&#x27;s &lt;Pipes&gt;" in page and "<Pipes>" not in page
            assert "simulated data" in page
        month = client.get("/demo/month").text
        assert "30 days" in month and "simulated data" in month


def test_carrier_opt_out_21610_marks_contact_and_stops_reminder(conn, biz):
    from app.senders import RecipientOptedOut

    class CarrierBlocked:
        calls = 0

        def send(self, *a, **k):
            CarrierBlocked.calls += 1
            raise RecipientOptedOut("Twilio 21610: recipient has opted out")

    flow.record_job(conn, biz, "Jane Doe", phone="+15550001111", now=T0)
    s = CarrierBlocked()
    assert flow.process_due(conn, s, now=T0 + timedelta(hours=1)) == {"sent": 0, "skipped": 1, "failed": 0}
    assert conn.execute("SELECT 1 FROM optouts WHERE phone='+15550001111'").fetchone()
    # reminder is skipped without even calling the carrier again
    assert flow.process_due(conn, s, now=T0 + timedelta(hours=49))["skipped"] == 1
    assert CarrierBlocked.calls == 1
    # a brand-new job for the same number is never sent either
    flow.record_job(conn, biz, "Jane Doe", phone="+15550001111", now=T0 + timedelta(days=5))
    flow.process_due(conn, s, now=T0 + timedelta(days=5, hours=1))
    assert CarrierBlocked.calls == 1


def test_twilio_sender_maps_21610(monkeypatch):
    import httpx
    from app.senders import RecipientOptedOut, SendError, TwilioSender
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC1")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "t")
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "+15550000000")
    responses = {"opted": httpx.Response(400, json={"code": 21610, "message": "unsubscribed"}),
                 "other": httpx.Response(400, json={"code": 21211, "message": "invalid To"}),
                 "html": httpx.Response(502, text="<html>bad gateway</html>")}
    sender = TwilioSender()
    for key, exc in (("opted", RecipientOptedOut), ("other", SendError), ("html", SendError)):
        monkeypatch.setattr(httpx, "post", lambda *a, _r=responses[key], **k: _r)
        with pytest.raises(exc) as info:
            sender.send("+15551112222", "hi")
        if key != "opted":
            assert not isinstance(info.value, RecipientOptedOut)


def test_repeat_customer_cooldown(conn, biz):
    out = DryRunSender(verbose=False)
    flow.record_job(conn, biz, "Jane Doe", phone="+15550001111", now=T0)
    flow.process_due(conn, out, now=T0 + timedelta(hours=1))
    assert len(out.outbox) == 1
    # same customer, second job 30 days later: recorded, but no new ask (default 90 days)
    later = T0 + timedelta(days=30)
    assert flow.in_cooldown(conn, biz, phone="+15550001111", now=later)
    flow.record_job(conn, biz, "Jane Doe", phone="+15550001111", now=later)
    flow.process_due(conn, out, now=later + timedelta(days=5))
    assert len(out.outbox) == 2  # only the first job's reminder, nothing new
    assert flow.stats(conn, biz["id"])["jobs_completed"] == 2
    # a different customer is not affected
    assert not flow.in_cooldown(conn, biz, phone="+15550009999", now=later)
    # after the window passes, they can be asked again
    much_later = T0 + timedelta(days=91)
    assert not flow.in_cooldown(conn, biz, phone="+15550001111", now=much_later)
    flow.record_job(conn, biz, "Jane Doe", phone="+15550001111", now=much_later)
    flow.process_due(conn, out, now=much_later + timedelta(hours=1))
    assert len(out.outbox) == 3


def test_cooldown_zero_disables_it(conn):
    b = flow.create_business(conn, "No Cooldown Co", "https://g.page/r/x/review", cooldown_days=0)
    biz = flow.business_by_key(conn, b["api_key"])
    flow.record_job(conn, biz, "Sam", phone="+15550002222", now=T0)
    assert not flow.in_cooldown(conn, biz, phone="+15550002222", now=T0 + timedelta(days=1))


def test_old_database_gets_cooldown_column(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    raw = sqlite3.connect(path)
    raw.executescript(db.SCHEMA.replace(
        "    cooldown_days INTEGER NOT NULL DEFAULT 90,    -- no new ask to a repeat customer within this\n", ""))
    raw.commit(); raw.close()
    db.init_db(path)
    with db.connect(path) as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(businesses)")}
    assert "cooldown_days" in cols


def test_api_reports_cooldown_skip(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "cd.db"))
    monkeypatch.setenv("RUN_SCHEDULER", "0")
    from app import main
    monkeypatch.setattr(main, "ADMIN_KEY", "admin")
    with TestClient(main.app) as client:
        key = client.post("/businesses", headers={"x-admin-key": "admin"},
                          json={"name": "Ace", "review_url": "https://g.page/r/ace/review"}).json()["api_key"]
        body = {"customer_name": "Sam Lee", "phone": "+15550002222"}
        assert client.post("/jobs", headers={"x-api-key": key}, json=body).json()["status"] == "scheduled"
        r = client.post("/jobs", headers={"x-api-key": key}, json=body).json()
        assert r["status"] == "skipped_recent_request" and "90 days" in r["detail"]


def test_rating_summary_tracks_change(conn, biz):
    assert flow.rating_summary(conn, biz["id"]) is None
    flow.record_rating(conn, biz["id"], 4.2, 41, now=T0)
    one = flow.rating_summary(conn, biz["id"])
    assert one["snapshots"] == 1 and one["rating_change"] == 0 and one["reviews_gained"] == 0
    flow.record_rating(conn, biz["id"], 4.6, 59, now=T0 + timedelta(days=30))
    s = flow.rating_summary(conn, biz["id"])
    assert s["rating"] == 4.6 and s["start_rating"] == 4.2
    assert s["rating_change"] == 0.4 and s["reviews_gained"] == 18
    assert flow.stats(conn, biz["id"])["google"]["review_count"] == 59


@pytest.mark.parametrize("rating,count", [(0.9, 10), (5.1, 10), (4.5, -1)])
def test_rating_rejects_bad_values(conn, biz, rating, count):
    with pytest.raises(ValueError):
        flow.record_rating(conn, biz["id"], rating, count)


def test_api_rating_in_report(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "rt.db"))
    monkeypatch.setenv("RUN_SCHEDULER", "0")
    from app import main
    monkeypatch.setattr(main, "ADMIN_KEY", "admin")
    with TestClient(main.app) as client:
        b = client.post("/businesses", headers={"x-admin-key": "admin"},
                        json={"name": "Ace", "review_url": "https://g.page/r/ace/review"}).json()
        h = {"x-api-key": b["api_key"]}
        url = f"/report/{b['id']}?key={b['api_key']}"
        assert "Google reviews" not in client.get(url).text
        assert client.post("/ratings", headers=h, json={"rating": 7, "review_count": 3}).status_code == 422
        assert client.post("/ratings", headers={"x-api-key": "nope"},
                           json={"rating": 4.2, "review_count": 41}).status_code == 401
        assert client.post("/ratings", headers=h, json={"rating": 4.2, "review_count": 41}).status_code == 201
        assert "4.2 ★" in client.get(url).text
        client.post("/ratings", headers=h, json={"rating": 4.6, "review_count": 59})
        page = client.get(url).text
        assert "+18" in page and "+0.4" in page


def test_demo_month_shows_simulated_rating(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "dm.db"))
    monkeypatch.setenv("RUN_SCHEDULER", "0")
    from app import main
    with TestClient(main.app) as client:
        page = client.get("/demo/month").text
        assert "Google reviews" in page and "4.6 ★" in page and "simulated" in page


def _vapi_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "v.db"))
    monkeypatch.setenv("RUN_SCHEDULER", "0")
    monkeypatch.setenv("VAPI_SECRET", "s3cret")
    from app import main
    monkeypatch.setattr(main, "ADMIN_KEY", "admin")
    return TestClient(main.app)


def _tool_call(args, name="mark_job_complete", as_string=False):
    import json as _j
    return {"message": {"type": "tool-calls", "toolCallList": [
        {"id": "abc123", "type": "function",
         "function": {"name": name, "arguments": _j.dumps(args) if as_string else args}}]}}


def test_vapi_tool_call_records_job_and_replies(tmp_path, monkeypatch):
    with _vapi_client(tmp_path, monkeypatch) as client:
        b = client.post("/businesses", headers={"x-admin-key": "admin"},
                        json={"name": "Ace", "review_url": "https://g.page/r/ace/review"}).json()
        url, h = f"/vapi/webhook/{b['id']}", {"x-vapi-secret": "s3cret"}
        r = client.post(url, headers=h, json=_tool_call({"customer_name": "Jane Doe", "phone": "+15550001111"}))
        res = r.json()["results"][0]
        assert res["toolCallId"] == "abc123" and "review request" in res["result"]
        stats = client.get(f"/stats/{b['id']}?key={b['api_key']}").json()
        assert stats["jobs_completed"] == 1
        # arguments sent as a JSON string, same customer again -> cooldown message
        r = client.post(url, headers=h, json=_tool_call(
            {"customer_name": "Jane Doe", "phone": "+15550001111"}, as_string=True))
        assert "recently" in r.json()["results"][0]["result"]
        # missing phone is asked for, not recorded
        r = client.post(url, headers=h, json=_tool_call({"customer_name": "Sam"}))
        assert "phone" in r.json()["results"][0]["result"]
        assert client.get(f"/stats/{b['id']}?key={b['api_key']}").json()["jobs_completed"] == 2
        # other message types get an empty 200
        assert client.post(url, headers=h, json={"message": {"type": "end-of-call-report"}}).json() == {}


def test_vapi_webhook_rejects_bad_secret(tmp_path, monkeypatch):
    with _vapi_client(tmp_path, monkeypatch) as client:
        assert client.post("/vapi/webhook/1", json={}).status_code == 401
        assert client.post("/vapi/webhook/1", headers={"x-vapi-secret": "no"}, json={}).status_code == 401
        assert client.post("/vapi/webhook/99", headers={"x-vapi-secret": "s3cret"}, json={}).status_code == 404


def test_vapi_assistant_body(monkeypatch):
    monkeypatch.setenv("REVIEWFLOW_URL", "https://x.example/")
    monkeypatch.setenv("VAPI_SECRET", "s3cret")
    import importlib.util
    spec = importlib.util.spec_from_file_location("cva", "scripts/create_vapi_assistant.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    b = m.body()
    assert b["server"]["url"] == "https://x.example/vapi/webhook/1"
    assert b["model"]["tools"][0]["function"]["name"] == "mark_job_complete"


def test_voice_page(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "vp.db"))
    monkeypatch.setenv("RUN_SCHEDULER", "0")
    from app import main
    with TestClient(main.app) as client:
        monkeypatch.delenv("VAPI_PUBLIC_KEY", raising=False)
        assert "Not configured" in client.get("/voice").text
        monkeypatch.setenv("VAPI_PUBLIC_KEY", "pub-123")
        page = client.get("/voice").text
        assert '"pub-123"' in page and main.VOICE_ASSISTANT_ID in page and "Start call" in page


def test_health_and_default_admin_key_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "h.db"))
    monkeypatch.setenv("RUN_SCHEDULER", "0")
    monkeypatch.delenv("ALLOW_DEFAULT_ADMIN", raising=False)
    from app import main
    with TestClient(main.app) as client:
        assert client.get("/health").json() == {"ok": True}
        monkeypatch.setattr(main, "ADMIN_KEY", "change-me")
        body = {"name": "Ace", "review_url": "https://g.page/r/ace/review"}
        assert client.post("/businesses", headers={"x-admin-key": "change-me"}, json=body).status_code == 503
        monkeypatch.setattr(main, "ADMIN_KEY", "real-secret")
        assert client.post("/businesses", headers={"x-admin-key": "real-secret"}, json=body).status_code == 200


def test_demo_does_not_change_real_link_base(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "b.db"))
    monkeypatch.setenv("RUN_SCHEDULER", "0")
    from app import main
    flow.BASE_URL = "https://real.example"
    with TestClient(main.app) as client:
        client.get("/demo/month")
        client.post("/demo", data={"business": "Ace", "customer": "Jane", "outcome": "first"})
    assert flow.BASE_URL == "https://real.example"
