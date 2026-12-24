# Airbnb Arrival Alert — Gmail → WhatsApp Business

A small Python worker for your hosting team. It watches **new** Airbnb reservation-message emails in Gmail, detects a guest reporting arrival, then uses an approved WhatsApp Business template to notify one opted-in contact. It does not read iPhone push notifications, contact Airbnb guests, expose an endpoint, or change your Airbnb account. No AI model or paid LLM dependency is required.

## What is already implemented

- Poll Gmail (read-only OAuth) every 30 seconds; adjustable to 15+ seconds. The email can arrive later than the guest's in-app message, so this is not guaranteed instant.
- Authenticated Airbnb sender `express@airbnb.com`, reservation subject, and actual plaintext message blocks labeled Guest / Booker. It excludes host/co-host content, quoted footers and future or negative arrivals.
- “We are here”, “We have arrived”, “Just arrived”, “We are at the entrance” → candidate arrival.
- “We will arrive at 4”, “We haven't arrived”, “We arrived at the airport” → no alert. English/translated-English heuristic, conservative on unknown formats. Not a GPS or physical check-in confirmation.
- Deduplication: SQLite, one alert per Airbnb reservation conversation, even across duplicate digests or process restart. Separate threads get separate alerts.
- No historical sends on first start; stale emails over 15 minutes old are skipped by default. A 180-second overlapping poll window protects against indexing delays near a cursor.
- Only sanitized listing name and Gmail received time (Taipei) go to WhatsApp. No guest name, number, raw messages, addresses, access codes, or links.
- Dry-run is the default. Separate live and dry-run states. No message can go out until live mode, opted-in recipient flag, approved template, token, sender ID and recipient are configured.
- API acceptance isn't delivery. Ambiguous send failure is flagged for manual review, not automatically retried (prevents duplicate alerts). State persists in the mounted directory; back it up securely.

## Quick local verification (no credentials, no messages sent)

Python 3.10+ on Linux/macOS/Windows:

```bash
python3 -m unittest discover -s tests -v
```

Expected: 14 synthetic tests pass. The test recipient is fictional and no HTTP request is sent.

## 1. Authorize Gmail privately

Use [Google Cloud Console](https://console.cloud.google.com/): create a project, enable **Gmail API**, configure OAuth consent and add your own email as a test user if using Testing, then create an **OAuth client ID → Desktop app**. Download the client JSON privately to your own computer as `client_secret.json`.

Run the OAuth helper in this folder on your computer where the Google browser login can open. It requests only `gmail.readonly`:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install google-auth-oauthlib
mkdir -p secrets state
python oauth_setup.py client_secret.json secrets/gmail-token.json
```

On Windows use `py -m venv .venv` and `.venv\Scripts\activate`. Keep both JSON files private; do not send the OAuth token over chat or commit it. Move `secrets/gmail-token.json` securely to the runtime machine. Google OAuth refresh tokens for an External app in Testing typically expire after seven days for this scope, so review your consent/publishing requirements before unattended production use. Use your own Google account; no third-party consent bypass.

Official docs: [Gmail list](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/list), [Gmail get](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/get), [Google OAuth installed applications](https://developers.google.com/identity/protocols/oauth2/native-app), [refresh token expiration](https://developers.google.com/identity/protocols/oauth2#expiration).

## 2. Prepare Meta WhatsApp Business Platform

This backend calls Meta's official Cloud API directly. The Wati ChatGPT connection is **not** required for this worker and does not provide its credentials. Do not supply a Wati token to the Meta endpoint.

1. In [Meta for Developers](https://developers.facebook.com/documentation/business-messaging/whatsapp/overview), create or select your business app with WhatsApp and configure the sender. Start with a test number and an opted-in verified recipient if offered.
2. Get the **WhatsApp Business Phone Number ID**, a valid access token for sending messages, and a supported Graph API version from that app's dashboard. Use a suitably managed production token for 24/7 operation; a temporary development token expires. Set up any required Meta business verification and billing in Meta, not through this code.
3. In WhatsApp Manager create a template named `airbnb_arrival_alert`, language Indonesian (`id`), category appropriate for operational notifications, with two positional body parameters exactly in this order. Example (submit for Meta review; approval and category are not guaranteed):

   **Airbnb: Tamu mengabarkan sudah tiba. Properti: {{1}}. Waktu pesan diterima: {{2}} (Taipei). Silakan cek chat Airbnb untuk koordinasi.**

   Example values: `Demo Loft`, `2026-12-24 16:00`.

4. Wait until the template is approved. The recipient must agree to receive these messages. If they withdraw consent, stop live mode immediately. Use only the confirmed team recipient, with international country code and **digits only**. Do not put real guest details in templates or logs.
5. Save the Meta token to `secrets/whatsapp-token.txt`, restrict its access (e.g. `chmod 600 secrets/*` on Linux), and do not share it in chat.

Outside an active 24-hour customer-service window, WhatsApp requires approved templates; charges may apply. Review the actual account's billing/eligibility before enabling live sends. No purchases or billing changes are performed by this project.

## 3. Run on Linux/Docker, dry-run first

```bash
mkdir -p secrets state
cp .env.example .env
# Place private credentials in ./secrets first.
docker compose up -d --build
docker compose logs -f --tail=100
```

No Docker? On your own Linux machine, use Python:

```bash
# Use local file paths rather than /app/...
export GMAIL_CREDENTIALS_FILE=secrets/gmail-token.json STATE_DIR=state LIVE_SEND=false
python3 worker.py --once
python3 worker.py
```

Dry-run will only process new messages arriving after its first launch. It logs a minimal timestamp when an arrival would trigger. To verify without real guest data, use the 14 unit tests above. For actual mail format QA, privately check a new sample in your own account and verify the candidate appears; do not manufacture/send actual guest mail or wait for a real guest for a test message. If the email format changes, do not treat an empty result as proof there were no arrivals.

## 4. Enable actual automatic WhatsApp alerts only when ready

Verify the sending number, template approval, recipient and billing in Meta. Update `.env` locally:

```
META_GRAPH_VERSION=<version-from-your-dashboard>
WHATSAPP_PHONE_NUMBER_ID=<numeric-id>
WHATSAPP_RECIPIENT=<verified-country-code-and-number-digits>
WHATSAPP_TEMPLATE=airbnb_arrival_alert
WHATSAPP_TEMPLATE_LANGUAGE=id
RECIPIENT_OPTED_IN=true
LIVE_SEND=true
```

Restart to use the new environment:

```bash
docker compose up -d --force-recreate
docker compose logs -f --tail=100
```

Live mode starts from its own first-run timestamp, so dry-run mail won't become an unsolicited alert later. Use a separate Meta test sender/template and verify one recipient-controlled dummy message in Meta's official test console before activating live. The worker does not provide a shortcut to send an arbitrary message. Actual live Gmail/Meta access and message delivery have not been tested here; the source and mocked payload are tested.

## Operations

- Stop: `docker compose down`. Disable live sends at any time by setting `LIVE_SEND=false` and recreating the container. Use a **single worker instance** (SQLite state is local); never run two hosts with different copies of live state.
- The state DB contains hashes and Gmail IDs, not message bodies. Maintain its directory across restarts or rebuilds.
- Inspect state locally:

```bash
python3 -c "import sqlite3; c=sqlite3.connect('state/live.db'); print(c.execute('select status,count(*) from alerts group by status').fetchall())"
```

`accepted` = Meta accepted request, not delivered. `sending` or `review_required` = check actual Meta delivery before sending anything again; do not delete state to retry blindly.

- If guest mentions a new ETA but hasn't arrived, this version deliberately stays quiet. No alert for airport, station, or hotel arrivals. For exact ETA tracking, add a separate event type later.
- Use access controls, secret rotation, a stable host, backups, and a delivery-status webhook/monitor before relying on it for critical handoff. Keep Airbnb's own inbox as the source of truth.

Source: [Meta Cloud API overview](https://developers.facebook.com/documentation/business-messaging/whatsapp/overview); [Meta templates](https://developers.facebook.com/docs/graph-api/reference/whats-app-business-hsm/). This is a starter backend for your own authorized account, not a hosted service or an active deployment.
