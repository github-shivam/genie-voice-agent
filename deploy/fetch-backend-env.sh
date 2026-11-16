#!/usr/bin/env bash
# Writes /opt/genie/backend.env (the backend's settings and API keys) from AWS Secrets Manager.
# The secret is named by BACKEND_SECRET_ID in /opt/genie/.env (BACKEND_SECRET_REGION too, if it is
# not in the instance's own region). Credentials come from the instance's IAM role, which needs
# secretsmanager:GetSecretValue on that secret. Every deploy runs it before restarting the app;
# after changing the secret, run it by hand:
#   cd /opt/genie && bash fetch-backend-env.sh && docker compose up -d
#
# The secret is either key/value pairs (one per setting, e.g. ELEVENLABS_API_KEY) or plaintext in
# .env format. Values are only ever written to backend.env (mode 600), never printed.
#
#   --if-configured   exit quietly when BACKEND_SECRET_ID is empty (backend.env is then
#                     written by hand; see docs/deploy.md)
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/genie}"
# The AWS CLI is a snap on Ubuntu; a non-login SSH session may not have /snap/bin on its PATH.
PATH="$PATH:/snap/bin:/usr/local/bin"
cd "$APP_DIR"

# Value of NAME in .env (the last line wins), without surrounding quotes. Empty if absent.
setting() {
  { grep -E "^$1=" .env 2>/dev/null || true; } | tail -n 1 | cut -d= -f2- | tr -d '\r' \
    | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

SECRET_ID="$(setting BACKEND_SECRET_ID)"
if [ -z "$SECRET_ID" ]; then
  if [ "${1:-}" = "--if-configured" ]; then
    exit 0
  fi
  echo "BACKEND_SECRET_ID is not set in $APP_DIR/.env (see docs/deploy.md)." >&2
  exit 1
fi

for tool in aws python3 curl; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "$tool is not installed: run deploy/ec2-setup.sh again (see docs/deploy.md)." >&2
    exit 1
  fi
done

REGION="$(setting BACKEND_SECRET_REGION)"
if [ -z "$REGION" ]; then
  # The instance's own region, from the metadata service (IMDSv2).
  token="$(curl -fsS --max-time 5 -X PUT http://169.254.169.254/latest/api/token \
    -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' || true)"
  REGION="$(curl -fsS --max-time 5 -H "X-aws-ec2-metadata-token: $token" \
    http://169.254.169.254/latest/meta-data/placement/region || true)"
  if [ -z "$REGION" ]; then
    echo "Could not find this instance's region: set BACKEND_SECRET_REGION in $APP_DIR/.env." >&2
    exit 1
  fi
fi

# Reads the SecretString (as a JSON string) on stdin and writes it as an env file for Compose.
# Key/value values are single-quoted, which Compose takes literally ($, #, spaces and double
# quotes stay as they are); a value cannot contain a single quote or a line break.
CONVERT="$(cat <<'PY'
import json, re, sys

raw = json.load(sys.stdin)
if not isinstance(raw, str) or not raw.strip():
    sys.exit("The secret has no text value (binary and empty secrets are not supported).")
try:
    data = json.loads(raw)
except ValueError:
    data = None

if isinstance(data, dict):
    lines = []
    for key, value in data.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            sys.exit(f"Not a valid setting name in the secret: {key!r}")
        if isinstance(value, bool):
            value = "true" if value else "false"
        elif value is None:
            value = ""
        elif not isinstance(value, (str, int, float)):
            sys.exit(f"{key}: the value must be text")
        value = str(value)
        if any(c in value for c in "'\r\n"):
            sys.exit(f"{key}: a value cannot contain a single quote or a line break")
        lines.append(f"{key}='{value}'")
    sys.stdout.write("\n".join(lines) + "\n")
    print(f"{len(lines)} settings (key/value)", file=sys.stderr)
elif data is not None:
    sys.exit("The secret is JSON, but not an object of key/value pairs.")
else:
    text = raw.replace("\r\n", "\n")
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    count = sum(1 for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#"))
    print(f"{count} settings (plaintext .env)", file=sys.stderr)
PY
)"

# Written next to backend.env and moved into place, so a failure never leaves half a file behind.
tmp="$(mktemp "$APP_DIR/.backend.env.XXXXXX")"
trap 'rm -f "$tmp"' EXIT

if ! secret_json="$(aws secretsmanager get-secret-value --secret-id "$SECRET_ID" --region "$REGION" \
    --query SecretString --output json)"; then
  echo "Could not read secret '$SECRET_ID' in $REGION (see the AWS error above)." >&2
  exit 1
fi
if ! printf '%s' "$secret_json" | python3 -c "$CONVERT" > "$tmp"; then
  echo "backend.env was not changed: fix the secret '$SECRET_ID' (see the error above)." >&2
  exit 1
fi
unset secret_json

chmod 600 "$tmp"
mv -f "$tmp" "$APP_DIR/backend.env"
trap - EXIT
echo "Wrote backend.env from secret '$SECRET_ID' ($REGION)."
