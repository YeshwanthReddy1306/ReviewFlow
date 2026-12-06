"""Message senders. Pick one with SENDER=dryrun|twilio|smtp.

dryrun prints messages instead of sending them, so the whole flow can be
demoed without any accounts, keys or US texting registration.
"""
import os
import smtplib
from email.message import EmailMessage

import httpx


class SendError(Exception):
    pass


class DryRunSender:
    def __init__(self, verbose: bool = True):
        self.outbox: list[dict] = []
        self.verbose = verbose

    def send(self, to: str, body: str, subject: str = "") -> None:
        self.outbox.append({"to": to, "subject": subject, "body": body})
        if self.verbose:
            print(f"[dry-run] to={to} | {body}")


class TwilioSender:
    """Sends SMS through Twilio's REST API.

    Note: US business texting needs an approved A2P 10DLC registration on the
    sending number, or carriers will block the messages.
    """

    def __init__(self):
        self.sid = os.environ["TWILIO_ACCOUNT_SID"]
        self.token = os.environ["TWILIO_AUTH_TOKEN"]
        self.from_number = os.environ["TWILIO_FROM_NUMBER"]

    def send(self, to: str, body: str, subject: str = "") -> None:
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self.sid}/Messages.json"
        resp = httpx.post(url, auth=(self.sid, self.token),
                          data={"To": to, "From": self.from_number, "Body": body}, timeout=15)
        if resp.status_code >= 300:
            raise SendError(f"Twilio {resp.status_code}: {resp.text[:200]}")


class SMTPSender:
    def __init__(self):
        self.host = os.environ["SMTP_HOST"]
        self.port = int(os.getenv("SMTP_PORT", "587"))
        self.user = os.environ["SMTP_USER"]
        self.password = os.environ["SMTP_PASSWORD"]
        self.from_addr = os.getenv("SMTP_FROM", self.user)

    def send(self, to: str, body: str, subject: str = "") -> None:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.from_addr, to, subject or "Quick favour?"
        msg.set_content(body)
        try:
            with smtplib.SMTP(self.host, self.port, timeout=15) as s:
                s.starttls()
                s.login(self.user, self.password)
                s.send_message(msg)
        except Exception as exc:  # noqa: BLE001
            raise SendError(str(exc)) from exc


def make_sender():
    kind = os.getenv("SENDER", "dryrun").lower()
    return {"dryrun": DryRunSender, "twilio": TwilioSender, "smtp": SMTPSender}[kind]()
