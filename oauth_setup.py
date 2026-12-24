"""Run on your OWN computer after creating a Desktop OAuth app in Google Cloud.
Never paste the resulting token in a chat or commit it.
"""
from pathlib import Path
import os
import sys
from google_auth_oauthlib.flow import InstalledAppFlow

if len(sys.argv) != 3:
    raise SystemExit("usage: python oauth_setup.py client_secret.json secrets/gmail-token.json")
source, output = map(Path, sys.argv[1:])
if output.exists():
    raise SystemExit(f"{output} already exists; move it securely before renewing.")
flow = InstalledAppFlow.from_client_secrets_file(str(source), ["https://www.googleapis.com/auth/gmail.readonly"])
creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
if not creds.refresh_token:
    raise SystemExit("No refresh token; check OAuth access and consent settings.")
output.parent.mkdir(parents=True, exist_ok=True)
with os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
    f.write(creds.to_json())
print("Credentials saved privately. Never share this file.")
