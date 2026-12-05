"""HTTP API.

POST /businesses           (admin)  add a client business, returns its API key
POST /jobs                 (client) a job was completed -> review request is scheduled
GET  /r/{token}            (public) tracked link, redirects to the Google review page
POST /sms/inbound          (Twilio) handles STOP replies
GET  /report/{id}?key=...  (client) one-page results report to send the business owner
GET  /stats/{id}?key=...   (client) same numbers as JSON
"""
import asyncio
import html
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Form, Header, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, HttpUrl

from . import db, flow
from .senders import make_sender

ADMIN_KEY = os.getenv("ADMIN_KEY", "change-me")
TICK_SECONDS = int(os.getenv("TICK_SECONDS", "30"))


async def _scheduler_loop(sender):
    while True:
        with db.connect() as conn:
            flow.process_due(conn, sender)
        await asyncio.sleep(TICK_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    task = None
    if os.getenv("RUN_SCHEDULER", "1") == "1":
        task = asyncio.create_task(_scheduler_loop(make_sender()))
    yield
    if task:
        task.cancel()


app = FastAPI(title="ReviewFlow", lifespan=lifespan)


class BusinessIn(BaseModel):
    name: str
    review_url: HttpUrl
    channel: str = "sms"
    delay_minutes: int = 60
    followup_hours: int = 48
    sms_template: str | None = None


class JobIn(BaseModel):
    customer_name: str
    phone: str | None = None
    email: str | None = None


def require_admin(x_admin_key: str = Header(...)):
    if x_admin_key != ADMIN_KEY:
        raise HTTPException(401, "bad admin key")


def client_business(key: str):
    with db.connect() as conn:
        biz = flow.business_by_key(conn, key)
    if biz is None:
        raise HTTPException(401, "bad API key")
    return biz


@app.post("/businesses", dependencies=[Depends(require_admin)])
def add_business(b: BusinessIn):
    if b.channel not in ("sms", "email"):
        raise HTTPException(422, "channel must be sms or email")
    with db.connect() as conn:
        return flow.create_business(conn, b.name, str(b.review_url), b.channel,
                                    b.delay_minutes, b.followup_hours, b.sms_template)


@app.post("/jobs", status_code=201)
def add_job(job: JobIn, x_api_key: str = Header(...)):
    biz = client_business(x_api_key)
    with db.connect() as conn:
        try:
            job_id = flow.record_job(conn, biz, job.customer_name, job.phone, job.email)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return {"job_id": job_id, "status": "scheduled"}


@app.get("/r/{token}")
def track(token: str):
    with db.connect() as conn:
        url = flow.record_click(conn, token)
    if url is None:
        raise HTTPException(404, "link not found")
    return RedirectResponse(url, status_code=302)


@app.post("/sms/inbound", response_class=PlainTextResponse)
def inbound_sms(From: str = Form(...), Body: str = Form("")):
    if Body.strip().upper() in {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"}:
        with db.connect() as conn:
            flow.opt_out(conn, From)
    return ""


def _owned(business_id: int, key: str):
    biz = client_business(key)
    if biz["id"] != business_id:
        raise HTTPException(403, "not your business")
    return biz


@app.get("/stats/{business_id}")
def get_stats(business_id: int, key: str):
    _owned(business_id, key)
    with db.connect() as conn:
        return flow.stats(conn, business_id)


@app.get("/report/{business_id}", response_class=HTMLResponse)
def report(business_id: int, key: str):
    biz = _owned(business_id, key)
    with db.connect() as conn:
        s = flow.stats(conn, business_id)
    name = html.escape(biz["name"])
    tiles = [("Jobs completed", s["jobs_completed"]), ("Review requests sent", s["messages_sent"]),
             ("Customers who clicked", s["customers_clicked"]),
             ("Click rate", f"{s['click_rate']:.0%}"),
             ("Clicks won by the reminder", s["clicks_from_followup"])]
    cells = "".join(f'<div class="t"><div class="n">{v}</div><div class="l">{k}</div></div>'
                    for k, v in tiles)
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>{name} review report</title>
<style>body{{font-family:system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 16px;color:#1d1d1f}}
.g{{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px}}
.t{{border:1px solid #ddd;border-radius:10px;padding:16px}}.n{{font-size:28px;font-weight:600}}
.l{{color:#555;font-size:14px;margin-top:4px}}</style></head>
<body><h1>{name}: review requests</h1><div class="g">{cells}</div></body></html>"""
