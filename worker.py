#!/usr/bin/env python3
"""Airbnb inbound-email -> opted-in team arrival alert via Meta Cloud API.
No network calls until run; dry run is default. Standard library only.
"""
import argparse
import base64
import datetime as dt
import email
from email import policy
from email.utils import parseaddr
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib import error, parse, request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

LOG = logging.getLogger("arrival-alert")
try:
    TZ = ZoneInfo("Asia/Taipei")
except ZoneInfoNotFoundError:
    TZ = dt.timezone(dt.timedelta(hours=8), "Taipei")
SENDER = "express@airbnb.com"
ROLE = re.compile(r"^(guest|booker|host|co[- ]?host|airbnb support)$", re.I)
SUBJECT = re.compile(r"^RE:\s*Reservation for\s+(.+),\s*[^,]+$", re.I)
THREAD = re.compile(r"https://www\.airbnb\.com/hosting/thread/(\d+)(?:[?\s\]]|$)", re.I)

# Positive evidence of a completed arrival; no claim of actual GPS/check-in.
POS = re.compile(
    r"\b(?:i|we)\s*(?:am|are|'m|'re|have|'ve|just|already|finally)\s*"
    r"(?:(?:just|already|finally)\s+)?(?:here\b|arrived\b|arrive\b)"
    r"|\b(?:i|we)\s+arrived\b"
    r"|^(?:just\s+|already\s+|finally\s+)?arrived\b"
    r"|^here[!.\s]*$"
    r"|\b(?:i\s+am|we\s+are|i'm|we're)\s+(?:now\s+)?(?:at\s+the\s+(?:entrance|door|lobby|meeting point)|outside\s+the\s+(?:building|apartment))\b",
    re.I,
)
NEG = re.compile(
    r"\b(?:not|haven't|hasn't|didn't|never|almost|nearly|will|would|should|might|may|expect|plan|when|once|if|until|before|after|going to|on (?:our|my|the) way|about to|yet)\b"
    r"|\b(?:airport|terminal|station|train|flight|plane|hotel|taiwan|taipei main|home country)\b"
    r"|\bhere\s+(?:is|are|in\s+town)\b|[?]",
    re.I,
)

def classify(text: str) -> bool:
    text = text.replace("’", "'").replace("‘", "'")
    # Examine each clause, not quoted email history nor unrelated footer.
    for part in re.split(r"(?<=[.!?;])\s+|[\n]+", text):
        part = re.sub(r"\s+", " ", part).strip()
        if part and not NEG.search(part) and POS.search(part):
            return True
    return False

def plain_text(message):
    for part in message.walk():
        if part.get_content_type() == "text/plain" and part.get_content_disposition() != "attachment":
            try:
                return part.get_content()
            except Exception:
                return ""
    return ""

def parse_airbnb(raw: bytes):
    """Fail closed on unrecognized notification layout. Returns sanitized listing and key."""
    msg = email.message_from_bytes(raw, policy=policy.default)
    if parseaddr(str(msg.get("From", "")))[1].lower() != SENDER:
        return None
    # Require Gmail's authentication verdict for Airbnb, not mere sender text.
    auth = str((msg.get_all("Authentication-Results") or [""])[0])
    if not (auth.lstrip().lower().startswith("mx.google.com;")
            and re.search(r"\bdmarc=pass\b[^;]*\bheader\.from=airbnb\.com(?:\s|;|$)", auth, re.I)):
        return None
    subject = str(msg.get("Subject", ""))
    match = SUBJECT.fullmatch(subject)
    if not match:
        return None
    listing = re.sub(r"[\r\n\t]+", " ", match.group(1)).strip()
    if not listing or len(listing) > 150 or re.search(r"https?://", listing):
        return None
    body = plain_text(msg).replace("\r", "")
    # A digest can include several guest/host messages; exclude the footer.
    lines = body.splitlines()
    reply_indexes = [i for i, line in enumerate(lines) if line.strip().lower() == "reply"]
    if not reply_indexes:
        return None
    reply = reply_indexes[0]
    thread = THREAD.search("\n".join(lines[reply:reply+5]))
    if not thread:
        return None
    blocks = [l.strip() for l in lines[:reply] if l.strip()]
    roles = [(i, l.lower()) for i,l in enumerate(blocks) if ROLE.fullmatch(l)]
    for j, (i, role) in enumerate(roles):
        if role not in ("guest", "booker"):
            continue
        # The display name preceding the next role is not part of this message.
        end = roles[j+1][0] - 1 if j+1 < len(roles) else len(blocks)
        content = blocks[i+1:end]
        if not content:
            continue
        # Airbnb often includes the English translation first, then the original.
        for k, line in enumerate(content):
            if line.lower().startswith("automatically translated from original message"):
                content = content[:k]
                break
        if classify(" ".join(content)):
            # One arrival alert per reservation; dedup across subsequent email digests.
            # The thread identifier is deliberately not sent to WhatsApp.
            key = hashlib.sha256(("airbnb:" + thread.group(1)).encode()).hexdigest()
            return listing, key
    return None

def http_json(url, method="GET", token=None, payload=None, form=None, timeout=30):
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = "Bearer " + token
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data = parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = request.Request(url, data=data, headers=headers, method=method)
    # API response may contain sensitive data: never log raw bodies on error.
    with request.urlopen(req, timeout=timeout) as res:
        return json.load(res)

class Gmail:
    def __init__(self, credentials):
        self.credentials = credentials
        self.token = None
        self.expires = 0

    def get_token(self):
        if self.token and time.time() < self.expires:
            return self.token
        c = self.credentials
        data = http_json("https://oauth2.googleapis.com/token", method="POST", form={
            "client_id": c["client_id"], "client_secret": c["client_secret"],
            "refresh_token": c["refresh_token"], "grant_type": "refresh_token",
        })
        self.token = data["access_token"]
        self.expires = time.time() + int(data.get("expires_in", 3600)) - 60
        return self.token

    def get(self, suffix, query=None):
        url = "https://gmail.googleapis.com/gmail/v1/users/me/" + suffix
        if query:
            url += "?" + parse.urlencode(query)
        return http_json(url, token=self.get_token())

    def messages(self, since):
        params = {"q": f"from:{SENDER} subject:Reservation after:{int(since)}", "maxResults": 100}
        while True:
            data = self.get("messages", params)
            yield from (m["id"] for m in data.get("messages", []))
            if not data.get("nextPageToken"):
                break
            params["pageToken"] = data["nextPageToken"]

    def raw(self, mid):
        item = self.get("messages/" + parse.quote(mid, safe=""), {"format": "raw"})
        raw = item["raw"]
        return int(item["internalDate"]) / 1000, base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))

class WhatsApp:
    def __init__(self, *, recipient, phone_id, token, version, template, language):
        if not re.fullmatch(r"[1-9][0-9]{6,14}", recipient):
            raise ValueError("WHATSAPP_RECIPIENT must be digits with country code")
        if not re.fullmatch(r"[0-9]+", phone_id) or not re.fullmatch(r"v\d+\.\d+", version):
            raise ValueError("Invalid Meta phone ID or Graph version")
        if not re.fullmatch(r"[a-z0-9_]+", template) or not re.fullmatch(r"[a-z]{2}(?:_[A-Z]{2})?", language):
            raise ValueError("Invalid WhatsApp approved template name/language")
        self.recipient, self.phone_id, self.token = recipient, phone_id, token
        self.version, self.template, self.language = version, template, language

    def send(self, listing, stamp):
        data = {"messaging_product": "whatsapp", "recipient_type": "individual",
                "to": self.recipient, "type": "template",
                "template": {"name": self.template, "language": {"code": self.language},
                             "components": [{"type": "body", "parameters": [
                                 {"type": "text", "text": listing},
                                 {"type": "text", "text": stamp}]}]}}
        res = http_json(f"https://graph.facebook.com/{self.version}/{self.phone_id}/messages",
                        method="POST", token=self.token, payload=data)
        # Request acceptance is not recipient delivery!
        return res["messages"][0]["id"]

class Store:
    def __init__(self, path, start):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS mail (mid TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS alerts (
            reservation_key TEXT PRIMARY KEY, status TEXT NOT NULL,
            created_at INTEGER NOT NULL, provider_message_id TEXT
        );""")
        self.db.execute("INSERT OR IGNORE INTO config VALUES ('start', ?)", (str(start),))
        self.db.execute("INSERT OR IGNORE INTO config VALUES ('cursor', ?)", (str(start),))
        self.db.commit()

    def value(self, key):
        return float(self.db.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()[0])

    def cursor(self, t):
        self.db.execute("UPDATE config SET value=? WHERE key='cursor'", (str(t),))
        self.db.commit()

    def seen(self, mid):
        return self.db.execute("SELECT 1 FROM mail WHERE mid=?", (mid,)).fetchone() is not None

    def done(self, mid):
        self.db.execute("INSERT OR IGNORE INTO mail VALUES (?)", (mid,))
        self.db.commit()

    def reserve(self, key):
        # Commit before calling external send. If interrupted, record stays
        # 'sending' and cannot auto-send again (operator reviews uncertain state).
        cur = self.db.execute("INSERT OR IGNORE INTO alerts VALUES (?, 'sending', ?, NULL)", (key, int(time.time())))
        self.db.commit()
        return cur.rowcount == 1

    def status(self, key, state, provider_id=None):
        self.db.execute("UPDATE alerts SET status=?, provider_message_id=? WHERE reservation_key=?",
                        (state, provider_id, key))
        self.db.commit()

def poll(gmail, store, whatsapp=None, now=None, max_age_seconds=900):
    scan_end = now if now is not None else time.time()
    start = store.value("start")
    # Overlap protects against boundary/index delay. A cold start never sends
    # historical notifications. A delayed email beyond max_age is skipped.
    since = max(start - 1, store.value("cursor") - 180)
    for mid in gmail.messages(since):
        if store.seen(mid):
            continue
        ts, raw = gmail.raw(mid)
        if ts < start or ts < scan_end - max_age_seconds:
            store.done(mid)
            continue
        parsed = parse_airbnb(raw)
        if parsed:
            listing, key = parsed
            if store.reserve(key):
                stamp = dt.datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")
                if whatsapp is None:
                    LOG.info("DRY-RUN: would notify a confirmed recipient of arrival; time=%s Taipei", stamp)
                    store.status(key, "dry_run")
                else:
                    try:
                        provider_id = whatsapp.send(listing, stamp)
                        store.status(key, "accepted", provider_id)
                        LOG.info("Meta accepted arrival alert; delivery not verified")
                    except Exception as exc:
                        # Never retry ambiguous sends automatically.
                        store.status(key, "review_required")
                        LOG.error("WhatsApp send not verified (%s); inspect provider before retrying", type(exc).__name__)
        store.done(mid)
    store.cursor(scan_end)

def secret(env, file_env):
    path = os.getenv(file_env)
    return Path(path).read_text().strip() if path else os.environ[env]

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Poll once then exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    live = os.getenv("LIVE_SEND", "false").lower() == "true"
    poll_seconds = max(15, int(os.getenv("POLL_SECONDS", "30")))
    max_age = max(60, int(os.getenv("MAX_AGE_SECONDS", "900")))
    state_dir = Path(os.getenv("STATE_DIR", "state"))
    state_dir.mkdir(parents=True, exist_ok=True)
    # Separate state so historical dry-run results cannot trigger live sends.
    store = Store(state_dir / ("live.db" if live else "dry-run.db"), time.time())
    creds = json.loads(Path(os.getenv("GMAIL_CREDENTIALS_FILE", "secrets/gmail-token.json")).read_text())
    gmail = Gmail(creds)
    whatsapp = None
    if live:
        if os.getenv("RECIPIENT_OPTED_IN", "false").lower() != "true":
            raise ValueError("Confirm recipient consent first; set RECIPIENT_OPTED_IN=true only then.")
        whatsapp = WhatsApp(
            recipient=os.environ["WHATSAPP_RECIPIENT"], phone_id=os.environ["WHATSAPP_PHONE_NUMBER_ID"],
            token=secret("WHATSAPP_ACCESS_TOKEN", "WHATSAPP_ACCESS_TOKEN_FILE"),
            version=os.environ["META_GRAPH_VERSION"],
            template=os.getenv("WHATSAPP_TEMPLATE", "airbnb_arrival_alert"),
            language=os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "id"))
    LOG.info("Worker started; live_send=%s; poll=%ss", live, poll_seconds)
    while True:
        try:
            poll(gmail, store, whatsapp, max_age_seconds=max_age)
        except Exception as exc:
            LOG.error("Poll failed (%s); cursor not advanced", type(exc).__name__)
            if args.once:
                raise SystemExit(1)
        if args.once:
            break
        time.sleep(poll_seconds)

if __name__ == "__main__":
    main()
