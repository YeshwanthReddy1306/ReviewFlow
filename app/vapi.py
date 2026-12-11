"""Vapi voice-agent webhook. A field tech phones the dispatch line, says the job is done,
and the assistant calls the `mark_job_complete` tool. That records the job in ReviewFlow,
which schedules the review request exactly like POST /jobs does.

Vapi sends `tool-calls` messages and expects {"results": [{"toolCallId", "result"}]}.
Docs: https://docs.vapi.ai/server-url/events
"""
import json

from . import flow

TOOL_NAME = "mark_job_complete"


def _args(call: dict) -> dict:
    raw = (call.get("function") or {}).get("arguments") or {}
    if isinstance(raw, str):  # some payloads send the arguments as a JSON string
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _run(conn, business, call: dict) -> str:
    name = (call.get("function") or {}).get("name")
    if name != TOOL_NAME:
        return f"Unknown tool {name}."
    a = _args(call)
    customer = str(a.get("customer_name") or "").strip()
    phone = str(a.get("phone") or "").strip() or None
    if not customer or not phone:
        return "I still need the customer's name and phone number."
    try:
        cooling = flow.in_cooldown(conn, business, phone, None)
        flow.record_job(conn, business, customer, phone=phone,
                        job_type=str(a.get("job_type") or "").strip() or None)
    except ValueError as exc:
        return f"Could not log that job: {exc}"
    if cooling:
        return f"Job logged. {customer} was asked for a review recently, so no new request goes out."
    return f"Job logged. {customer} will get a review request shortly."


def handle(conn, business, payload: dict) -> dict:
    """Return the JSON body for Vapi. Non tool-call messages just get an empty 200."""
    message = payload.get("message") or {}
    if message.get("type") != "tool-calls":
        return {}
    results = [{"toolCallId": c.get("id"), "result": _run(conn, business, c)}
               for c in message.get("toolCallList") or []]
    return {"results": results}
