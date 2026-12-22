#!/usr/bin/env bash
# Creates a caller and writes its API key and webhook secret to .env.
# Usage: signup.sh [--force]    (--force replaces an existing .env)

cd "$(dirname "$0")" || exit 1
API_URL="${API_URL:-http://localhost:8000}"
RECEIVER_URL="${RECEIVER_URL:-http://localhost:9000}"

if [[ -e .env && "$1" != "--force" ]]; then
  echo ".env already holds a caller. To replace it, run: signup.sh --force" >&2
  exit 1
fi

caller=$(curl -sS -X POST "$API_URL/signup")
if ! jq -e .api_key <<< "$caller" > /dev/null; then
  jq <<< "$caller" >&2
  exit 1
fi

jq -r --arg url "$API_URL" \
  '"API_URL=\($url)", "API_KEY=\(.api_key)", "WEBHOOK_SECRET=\(.webhook_secret)"' \
  <<< "$caller" > .env
chmod 600 .env

# The local callback receiver, when it runs, learns the secret so that it
# can verify this caller's callbacks.
jq '{secret: .webhook_secret}' <<< "$caller" |
  curl -s -m 2 -X POST "$RECEIVER_URL/admin/secrets" -d @- > /dev/null

jq '{id, name, rate_per_sec, burst, max_outstanding}' <<< "$caller"
