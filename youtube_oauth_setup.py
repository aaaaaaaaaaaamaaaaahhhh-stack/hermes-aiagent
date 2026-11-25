from pathlib import Path
from google_auth_oauthlib.flow import InstalledAppFlow

BASE = Path(__file__).resolve().parent / ".private" / "youtube"
CLIENT = BASE / "client_secret.json"
TOKEN = BASE / "token.json"

SCOPES = ["https://www.googleapis.com/auth/youtube"]
BASE.mkdir(parents=True, exist_ok=True)

flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT), SCOPES)
creds = flow.run_local_server(port=0)

TOKEN.write_text(creds.to_json())
TOKEN.chmod(0o600)

print(f"OAuth complete. Token saved to: {TOKEN}")
