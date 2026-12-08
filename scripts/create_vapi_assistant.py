"""Create the demo dispatch-line assistant in your Vapi account.

  export VAPI_API_KEY=...            # private key from dashboard.vapi.ai
  export REVIEWFLOW_URL=https://<your tunnel or deployment>
  export REVIEWFLOW_BUSINESS_ID=1
  export VAPI_SECRET=<same value the server uses>
  python scripts/create_vapi_assistant.py

Prints the assistant id. Open it in the Vapi dashboard and press Talk to test in the browser.
Voice and model names are defaults: change them in the dashboard if your account differs.
"""
import os

import httpx

PROMPT = """You are the dispatch line for Ace Plumbing. Only field technicians call you.
When a technician says a job is finished, collect the customer's full name and mobile number.
Read the number back digit by digit and wait for a yes before continuing.
Then call mark_job_complete. Say what the tool result says in one short sentence, then end the call.
Keep replies short. Never invent a name or number."""


def body() -> dict:
    url = os.environ["REVIEWFLOW_URL"].rstrip("/")
    server = {"url": f"{url}/vapi/webhook/{os.environ.get('REVIEWFLOW_BUSINESS_ID', '1')}",
              "secret": os.environ["VAPI_SECRET"], "timeoutSeconds": 20}
    return {
        "name": "Ace Plumbing dispatch (demo)",
        "firstMessage": "Ace Plumbing dispatch. Which job did you just finish?",
        "model": {
            "provider": "openai",
            "model": os.getenv("VAPI_MODEL", "gpt-4o"),
            "messages": [{"role": "system", "content": PROMPT}],
            "tools": [
                {"type": "function", "server": server, "function": {
                    "name": "mark_job_complete",
                    "description": "Record that a job is finished so the customer gets a review request.",
                    "parameters": {"type": "object", "required": ["customer_name", "phone"],
                                   "properties": {
                                       "customer_name": {"type": "string"},
                                       "phone": {"type": "string",
                                                 "description": "Customer mobile in E.164, e.g. +15551234567"}}}}},
                {"type": "endCall"},
            ],
        },
        "voice": {"provider": os.getenv("VAPI_VOICE_PROVIDER", "vapi"),
                  "voiceId": os.getenv("VAPI_VOICE_ID", "Elliot")},
        "server": server,
        "serverMessages": ["tool-calls", "end-of-call-report"],
    }


if __name__ == "__main__":
    r = httpx.post("https://api.vapi.ai/assistant", json=body(), timeout=30,
                   headers={"Authorization": f"Bearer {os.environ['VAPI_API_KEY']}"})
    r.raise_for_status()
    print("Created assistant:", r.json()["id"])
