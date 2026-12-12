# ReviewFlow: automated Google review requests for service businesses

When a job is marked complete, ReviewFlow texts (or emails) the customer a link to the business's Google review page. If they don't click, it sends one reminder. The owner gets a one-page results report.

One install serves many client businesses, each with its own API key, so an agency can run it for all its clients.

## What it does
- **Waits, then asks.** The first request goes out a set time after the job (default 60 minutes).
- **One reminder, only if needed.** The follow-up (default 48 hours later) is skipped automatically if the customer already clicked.
- **Doesn't nag repeat customers.** If the same customer was already asked by that business within the cooldown window (default 90 days, set per business, 0 turns it off), a new job is recorded but no new request goes out. The API answers `skipped_recent_request`.
- **Timing that fits the job.** The first ask goes out `delay_minutes` after the job (default 60). Some work needs longer, such as paint that has to cure, so a business can set `job_type_delays`, for example `{"painting": 2880}` (minutes), and send `"job_type": "painting"` with the job. A single job can also carry its own `ask_after_minutes`, which beats everything else (the tech knows this one needs three days). The reminder always follows the real first ask.
- **Honest reporting.** The owner report separates customers who were *reached* from those who weren't: delivery failed, opted out, asked recently (cooldown), or still waiting. A send that times out is recorded as *outcome unknown* and is never re-sent automatically, because the carrier may already have accepted it and a blind retry would text the customer twice. The click rate is clicks as a share of customers reached, so a bad number or a STOP never counts as someone ignoring the request.
- **Tracks clicks.** Every link is unique, so you can see who clicked and whether the first message or the reminder won the click.
- **Respects opt-outs.** A STOP reply (through the Twilio inbound webhook) blocks all future texts to that number. If the carrier rejects a send with Twilio error **21610** (the customer already replied STOP), ReviewFlow records the opt-out too, so the reminder and any future request never try that number again.
- **Records failures instead of crashing.** A blocked or failed message is saved with its error.
- **Results report.** `/report/{id}` is a one-page summary the agency can send the owner every month. It includes the business's Google star rating and review count, and how they changed since the first snapshot.
- **No review gating.** Every customer gets the same link to the review page. Google's policies prohibit filtering out unhappy customers.

## Try the demo (no accounts needed)
The live demo runs one job start to finish (job done → text → reminder → click → report) and shows a simulated 30-day owner report. Nothing is ever sent.

Locally:
```bash
pip install -r requirements.txt
uvicorn app.main:app    # then open http://localhost:8000
python demo.py          # prints a simulated 30-day result
pytest -q               # 39 tests
```
The demo numbers are **simulated**. Never present them as real client results.

## Deploying on Vercel
The repo deploys to Vercel as is (`index.py` is the entry point). On Vercel the demo pages work fully. For **real clients** on Vercel, two changes are needed first, because serverless functions keep no files and no running process:
1. Move the database from SQLite to a hosted database (e.g. Vercel Postgres/Neon or Turso).
2. Replace the background loop with a Vercel Cron job that calls the scheduler every few minutes.
Until then, run real client installs on an always-on host (Render, Railway, Fly.io or a small VPS).

## Run for real
```bash
cp .env.example .env    # fill in values, then export them
uvicorn app.main:app --host 0.0.0.0 --port 8000
```
1. Add a client: `POST /businesses` with header `x-admin-key` and body `{"name": "...", "review_url": "https://g.page/r/.../review"}`. Save the returned `api_key`.
2. Send completed jobs: `POST /jobs` with header `x-api-key` and body `{"customer_name": "Jane Doe", "phone": "+15551234567"}`. Optional: `"job_type"` and `"ask_after_minutes"` (see timing above). Call this from the client's job software, a Zapier/Make/n8n step, or a simple form.
3. SMS opt-outs: point the Twilio number's inbound webhook to `POST /sms/inbound`.
4. Ratings: `POST /ratings` with header `x-api-key` and body `{"rating": 4.6, "review_count": 59}`. ReviewFlow keeps a snapshot each time, so the report can show the change. Send it weekly from a script, n8n or Zapier (for example from the Google Places API, which needs your own API key), or enter it by hand. The demo's numbers are simulated.
5. Report: `GET /report/{id}?key={api_key}`.

## Voice dispatch line (Vapi demo)
A field tech phones a Vapi number and says the job is done. The assistant collects the customer's name and number, confirms them, and calls the `mark_job_complete` tool. Vapi POSTs that to `/vapi/webhook/{business_id}`, ReviewFlow records the job, and the normal review request (and cooldown) applies.

Run it locally (a live call needs a public URL, so use a tunnel such as ngrok):
```bash
export VAPI_SECRET=pick-a-long-random-string
uvicorn app.main:app --port 8000          # terminal 1
ngrok http 8000                           # terminal 2, copy the https URL
# create a business first (POST /businesses), then:
export VAPI_API_KEY=...                   # private key from dashboard.vapi.ai
export REVIEWFLOW_URL=https://<ngrok-url> REVIEWFLOW_BUSINESS_ID=1
python scripts/create_vapi_assistant.py   # prints the assistant id
```
Open the assistant in the Vapi dashboard and press Talk. Check `GET /stats/{id}` afterwards: `jobs_completed` should be 1. Voice and model names in the script are defaults; change them in the dashboard if your account differs. The webhook shape is covered by tests, but the live Vapi call has not been run by the author yet.

## Hosting for real clients (always-on, with a disk)
Real jobs need the database to persist and the scheduler (the "send in an hour" loop) to keep running, so use an always-on host with a persistent volume, not Vercel serverless. Railway, Fly.io and Render all work. The repo includes a `Dockerfile`.

Settings (environment variables):
- `ADMIN_KEY`: a long private value. Creating businesses is refused while it is still `change-me`.
- `REVIEWFLOW_DB=/data/reviewflow.db`, with a volume mounted at `/data`.
- `BASE_URL`: the public URL of this service. Review links in messages are built from it.
- `RUN_SCHEDULER=1`, `SENDER=dryrun` until you are ready to send real messages (then `smtp` or `twilio`).
- `VAPI_SECRET`: the same value you put in the Vapi tool's server settings.

Run a single instance only. Health check: `GET /health`.

## Before going live in the US
Business texting from a US local number needs an approved **A2P 10DLC** registration, or carriers block the messages. Use the email channel (`"channel": "email"`) until that is approved.

## Project layout
```
app/db.py        SQLite schema and helpers
app/flow.py      scheduling, sending, click tracking, stats
app/senders.py   dry-run, Twilio SMS and SMTP email senders
app/main.py      FastAPI endpoints and background scheduler
demo.py          30-day simulation for a demo video
tests/           pytest suite
```
