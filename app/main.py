"""HTTP API.

POST /businesses           (admin)  add a client business, returns its API key
POST /jobs                 (client) a job was completed -> review request is scheduled
POST /vapi/webhook/{id}    (Vapi)   voice dispatch line: tech says job done -> job recorded
POST /ratings              (client) record the current Google rating + review count
GET  /r/{token}            (public) tracked link, redirects to the Google review page
POST /sms/inbound          (Twilio) handles STOP replies
GET  /report/{id}?key=...  (client) one-page results report to send the business owner
GET  /stats/{id}?key=...   (client) same numbers as JSON
GET  /                     (public) interactive demo (simulated, nothing is sent)
GET  /demo/month           (public) simulated 30-day owner report
"""
import asyncio
import html
import json
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, HttpUrl

from . import db, flow, simulate, vapi
from .senders import make_sender

# On Vercel (serverless) only /tmp is writable and no process stays running,
# so the database goes to /tmp and the background scheduler is off.
ON_VERCEL = bool(os.getenv("VERCEL"))
if ON_VERCEL:
    db.DB_PATH = os.getenv("REVIEWFLOW_DB", "/tmp/reviewflow.db")
    os.environ.setdefault("RUN_SCHEDULER", "0")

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
    cooldown_days: int = 90
    job_type_delays: dict[str, int] = {}   # minutes before the first ask, per job type
    sms_template: str | None = None


class JobIn(BaseModel):
    customer_name: str
    phone: str | None = None
    email: str | None = None
    job_type: str | None = None             # e.g. "painting": uses the business's delay for it
    ask_after_minutes: int | None = None    # overrides the delay for this one job


class RatingIn(BaseModel):
    rating: float
    review_count: int


def require_admin(x_admin_key: str = Header(...)):
    if ADMIN_KEY == "change-me" and os.getenv("ALLOW_DEFAULT_ADMIN") != "1":
        raise HTTPException(503, "set ADMIN_KEY to a private value before creating businesses")
    if x_admin_key != ADMIN_KEY:
        raise HTTPException(401, "bad admin key")


def client_business(key: str):
    with db.connect() as conn:
        biz = flow.business_by_key(conn, key)
    if biz is None:
        raise HTTPException(401, "bad API key")
    return biz


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/businesses", dependencies=[Depends(require_admin)])
def add_business(b: BusinessIn):
    if b.channel not in ("sms", "email"):
        raise HTTPException(422, "channel must be sms or email")
    with db.connect() as conn:
        try:
            return flow.create_business(conn, b.name, str(b.review_url), b.channel,
                                        b.delay_minutes, b.followup_hours, b.sms_template,
                                        b.cooldown_days, b.job_type_delays)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@app.post("/jobs", status_code=201)
def add_job(job: JobIn, x_api_key: str = Header(...)):
    biz = client_business(x_api_key)
    with db.connect() as conn:
        try:
            cooling = flow.in_cooldown(conn, biz, job.phone, job.email)
            job_id = flow.record_job(conn, biz, job.customer_name, job.phone, job.email,
                                     job_type=job.job_type,
                                     ask_after_minutes=job.ask_after_minutes)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    if cooling:
        return {"job_id": job_id, "status": "skipped_recent_request",
                "detail": f"customer was asked within the last {biz['cooldown_days']} days"}
    return {"job_id": job_id, "status": "scheduled",
            "first_request_in_minutes": flow.first_ask_delay(
                biz, job.job_type, job.ask_after_minutes)}


@app.post("/ratings", status_code=201)
def add_rating(r: RatingIn, x_api_key: str = Header(...)):
    """Record the business's current Google rating and review count.
    Call it weekly from a script, n8n or Zapier (or enter it by hand)."""
    biz = client_business(x_api_key)
    with db.connect() as conn:
        try:
            flow.record_rating(conn, biz["id"], r.rating, r.review_count)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return {"status": "recorded"}


@app.post("/vapi/webhook/{business_id}")
async def vapi_webhook(business_id: int, request: Request):
    """Vapi server URL. Vapi sends the shared secret in the X-Vapi-Secret header."""
    secret = os.getenv("VAPI_SECRET")
    if not secret or request.headers.get("x-vapi-secret") != secret:
        raise HTTPException(401, "bad webhook secret")
    with db.connect() as conn:
        biz = conn.execute("SELECT * FROM businesses WHERE id=?", (business_id,)).fetchone()
        if biz is None:
            raise HTTPException(404, "unknown business")
        return vapi.handle(conn, biz, await request.json())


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


STYLE = """<style>
body{font-family:system-ui,-apple-system,sans-serif;max-width:760px;margin:40px auto;padding:0 16px;
color:#1d1d1f;line-height:1.5}
h1{font-size:28px;margin-bottom:4px}.sub{color:#555;margin-top:0}
.g{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin:16px 0}
.t{border:1px solid #ddd;border-radius:10px;padding:16px}.n{font-size:28px;font-weight:600}
.l{color:#555;font-size:14px;margin-top:4px}
.note{background:#fff4d6;padding:8px 12px;border-radius:6px;font-size:14px}
form{display:grid;gap:10px;border:1px solid #ddd;border-radius:10px;padding:16px;margin:16px 0}
label{font-weight:600;font-size:14px}input,select{padding:8px;font-size:15px;border:1px solid #bbb;
border-radius:6px;width:100%;box-sizing:border-box}
button{padding:10px;font-size:15px;background:#1d1d1f;color:#fff;border:0;border-radius:6px;cursor:pointer}
.ev{border-left:3px solid #1d1d1f;padding:4px 0 12px 14px;margin-left:6px}
.when{color:#777;font-size:13px}.what{font-weight:600}.msg{background:#f2f2f7;border-radius:12px;
padding:10px 12px;margin-top:6px;font-size:15px}a{color:#0057d9}
</style>"""


def _page(title: str, body: str) -> str:
    return (f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>'
            f"{STYLE}</head><body>{body}</body></html>")


def _tiles(s: dict) -> str:
    nr = s["not_reached"]
    tiles = [("Jobs completed", s["jobs_completed"]),
             ("Customers reached", s["customers_reached"]),
             ("Customers who clicked", s["customers_clicked"]),
             ("Click rate (of those reached)", f"{s['click_rate']:.0%}"),
             ("Clicks won by the reminder", s["clicks_from_followup"])]
    cells = "".join(f'<div class="t"><div class="n">{v}</div><div class="l">{k}</div></div>'
                    for k, v in tiles)
    missed = [("Delivery failed", nr["failed"]), ("Outcome unknown", nr["unknown"]),
              ("Opted out", nr["opted_out"]),
              ("Asked recently, skipped", nr["asked_recently"]),
              ("Waiting to send", nr["pending"])]
    miss_cells = "".join(f'<div class="t"><div class="n">{v}</div><div class="l">{k}</div></div>'
                         for k, v in missed)
    return (f'<div class="g">{cells}</div><h2>Customers not reached</h2>'
            f'<div class="g">{miss_cells}</div>'
            '<p class="note">A message that failed to deliver is counted here, '
            "not as a customer who ignored it.</p>")


def _google(g: dict | None) -> str:
    """Rating block for the owner report. Empty until at least one snapshot exists."""
    if not g:
        return ""
    if g["snapshots"] < 2:
        return (f'<h2>Google reviews</h2><div class="g"><div class="t"><div class="n">'
                f'{g["rating"]:.1f} ★</div><div class="l">{g["review_count"]} reviews</div></div></div>')
    sign = "+" if g["rating_change"] >= 0 else ""
    tiles = [(f'{g["rating"]:.1f} ★', f'Now ({g["review_count"]} reviews)'),
             (f'{g["start_rating"]:.1f} ★', f'When we started ({g["start_review_count"]} reviews)'),
             (f'{sign}{g["rating_change"]:.1f}', "Star change"),
             (f'{g["reviews_gained"]:+d}', "New reviews")]
    cells = "".join(f'<div class="t"><div class="n">{v}</div><div class="l">{k}</div></div>'
                    for v, k in tiles)
    return f'<h2>Google reviews</h2><div class="g">{cells}</div>'


@app.get("/report/{business_id}", response_class=HTMLResponse)
def report(business_id: int, key: str):
    biz = _owned(business_id, key)
    with db.connect() as conn:
        s = flow.stats(conn, business_id)
    name = html.escape(biz["name"])
    return _page(f"{biz['name']} review report", f"<h1>{name}: review requests</h1>{_tiles(s)}{_google(s["google"])}")


# ---------------------------------------------------------------- demo pages
SIM_NOTE = ('<p class="note">Demo with simulated data. No real messages are sent '
            "and these are not real client results.</p>")


@app.get("/", response_class=HTMLResponse)
def home():
    return _page("ReviewFlow demo", f"""
<h1>ReviewFlow</h1>
<p class="sub">Automated Google review requests for service businesses.</p>
<p>When a job is finished, ReviewFlow texts the customer a link to the business's Google review
page. If they don't click, it sends one reminder. The owner gets a simple results report.</p>
<form method="post" action="/demo">
  <label for="b">Business name</label>
  <input id="b" name="business" value="Ace Plumbing" maxlength="60" required>
  <label for="c">Customer name</label>
  <input id="c" name="customer" value="Jane Doe" maxlength="60" required>
  <label for="o">What does the customer do?</label>
  <select id="o" name="outcome">
    <option value="first">Clicks the first text</option>
    <option value="reminder">Ignores it, clicks the reminder</option>
    <option value="none">Never clicks</option>
  </select>
  <button type="submit">Run the demo</button>
</form>
<p><a href="/voice">Try the voice dispatch line</a> · <a href="/demo/month">See a simulated 30-day report</a> ·
<a href="https://github.com/YeshwanthReddy1306/ReviewFlow">Code on GitHub</a></p>
{SIM_NOTE}""")


@app.post("/demo", response_class=HTMLResponse)
def run_demo(request: Request, business: str = Form(...), customer: str = Form(...),
             outcome: str = Form("first")):
    business, customer = business.strip()[:60] or "Ace Plumbing", customer.strip()[:60] or "Jane Doe"
    if outcome not in ("first", "reminder", "none"):
        outcome = "first"
    result = simulate.single_job(business, customer, outcome, str(request.base_url).rstrip("/"))
    items = ""
    for when, what, detail in result["events"]:
        detail_html = (f'<div class="msg">{html.escape(detail)}</div>' if "http" in detail
                       else f"<div>{html.escape(detail)}</div>")
        items += (f'<div class="ev"><div class="when">{when.strftime("%a %d %b, %H:%M")}</div>'
                  f'<div class="what">{html.escape(what)}</div>{detail_html}</div>')
    return _page("ReviewFlow demo run", f"""
<h1>{html.escape(business)}: one job, start to finish</h1>
{SIM_NOTE}{items}
<h2>Results report for this job</h2>{_tiles(result["stats"])}
<p><a href="/">Run it again</a> · <a href="/demo/month">See a simulated 30-day report</a></p>""")


VOICE_ASSISTANT_ID = os.getenv("VAPI_ASSISTANT_ID", "4903d6f2-8fa6-43b8-bb72-124c17a86125")


@app.get("/voice", response_class=HTMLResponse)
def voice_demo():
    """Talk to the Vapi dispatch assistant from the browser. The Vapi *public* key is meant
    for browser use; set it as VAPI_PUBLIC_KEY. The private key is never used here."""
    pub = os.getenv("VAPI_PUBLIC_KEY", "")
    if not pub:
        return _page("Voice demo", "<h1>Voice demo</h1><p class='note'>Not configured yet: "
                     "set VAPI_PUBLIC_KEY on the server.</p><p><a href='/'>Back</a></p>")
    key, aid = json.dumps(pub), json.dumps(VOICE_ASSISTANT_ID)
    return _page("Voice demo: dispatch line", f"""
<h1>Voice dispatch line</h1>
<p class="sub">A field tech phones in to say a job is done. Press the button, allow the
microphone, and try: <em>"Finished at Jane Doe's"</em>, then give a 10-digit number.</p>
<p class="note">Demo assistant. It uses your microphone and nothing is saved or sent to a real
customer. In a real setup the confirmed job goes into ReviewFlow, which schedules the review request.</p>
<p><button id="b">Start call</button> <span id="s" class="sub"></span></p>
<div id="log"></div>
<p><a href="/">Back to the demo</a> · <a href="/demo/month">30-day report</a></p>
<script type="module">
import Vapi from "https://esm.sh/@vapi-ai/web";
const vapi = new Vapi({key});
const b = document.getElementById("b"), s = document.getElementById("s"), log = document.getElementById("log");
let on = false;
function line(who, text) {{
  const d = document.createElement("div"); d.className = "msg";
  d.textContent = who + ": " + text; log.appendChild(d);
}}
vapi.on("call-start", () => {{ on = true; b.textContent = "End call"; s.textContent = "Listening..."; }});
vapi.on("call-end", () => {{ on = false; b.textContent = "Start call"; s.textContent = "Call ended."; }});
vapi.on("error", (e) => {{ s.textContent = "Error: " + (e && e.message ? e.message : "could not start the call"); }});
vapi.on("message", (m) => {{
  if (m.type === "transcript" && m.transcriptType === "final")
    line(m.role === "assistant" ? "Dispatch" : "You", m.transcript);
}});
b.onclick = () => {{ if (on) vapi.stop(); else {{ log.innerHTML = ""; s.textContent = "Connecting..."; vapi.start({aid}); }} }};
</script>""")


@app.get("/demo/month", response_class=HTMLResponse)
def demo_month(request: Request):
    m = simulate.month(str(request.base_url).rstrip("/"))
    return _page("ReviewFlow 30-day demo report", f"""
<h1>{html.escape(m["name"])}: review requests, 30 days</h1>
<p class="sub">The one-page report the business owner receives each month.</p>
{SIM_NOTE}{_tiles(m["stats"])}{_google(m["stats"]["google"])}
<p class="note">Star and review numbers are simulated. In real use they come from the
business's Google profile, recorded weekly.</p><p><a href="/">Back to the demo</a></p>""")
