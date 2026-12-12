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


class RecipientOptedOut(SendError):
    """The carrier refused the message because the recipient replied STOP.

    Twilio blocks STOP/UNSUBSCRIBE/CANCEL/END/QUIT on US long codes by itself and
    rejects later sends with error 21610. The flow treats this as an opt-out so
    the contact is never tried again, even if our inbound webhook missed the STOP.
    """


class SendUnknown(SendError):
    """We cannot tell whether the message left.

    A timeout, a dropped connection or a 5xx can happen after the carrier already
    accepted the message. The flow records these as 'unknown' and never re-sends
    them automatically, because a blind retry could text the customer twice.
    """


TWILIO_OPTED_OUT = 21610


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
        try:
            resp = httpx.post(url, auth=(self.sid, self.token),
                              data={"To": to, "From": self.from_number, "Body": body},
                              timeout=15)
        except httpx.HTTPError as exc:  # timeout, connection reset, DNS...
            raise SendUnknown(f"Twilio request did not complete: {type(exc).__name__}") from exc
        if resp.status_code >= 500:
            raise SendUnknown(f"Twilio {resp.status_code}: server error, outcome unknown")
        if resp.status_code >= 300:
            try:
                code = resp.json().get("code")
            except ValueError:
                code = None
            if code == TWILIO_OPTED_OUT:
                raise RecipientOptedOut(f"Twilio {TWILIO_OPTED_OUT}: recipient has opted out")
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
        except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused,
                smtplib.SMTPAuthenticationError) as exc:
            raise SendError(str(exc)) from exc  # the server answered: definitely not sent
        except Exception as exc:  # noqa: BLE001
            # timeout or dropped connection: the server may already have the message
            raise SendUnknown(f"{type(exc).__name__}: {exc}"[:300]) from exc


def make_sender():
    kind = os.getenv("SENDER", "dryrun").lower()
    return {"dryrun": DryRunSender, "twilio": TwilioSender, "smtp": SMTPSender}[kind]()
