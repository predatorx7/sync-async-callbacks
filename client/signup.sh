#!/usr/bin/env bash
# Makes sure .env holds an API key that works. If it doesn't, signs up a new
# caller and saves its API key and webhook secret in .env.

cd "$(dirname "$0")" || exit 1
[[ -f .env ]] && source .env
API_URL="${API_URL:-http://localhost:8000}"

# -f makes curl fail on an HTTP error, such as 401 for a key that's gone.
if [[ -z "$API_KEY" ]] ||
  ! curl -sf -o /dev/null "$API_URL/me" -H "Authorization: Bearer $API_KEY"; then
  caller=$(curl -sS -X POST "$API_URL/signup")
  jq -e .api_key <<< "$caller" > /dev/null || { jq <<< "$caller"; exit 1; }
  jq -r '"API_KEY=\(.api_key)", "WEBHOOK_SECRET=\(.webhook_secret)"' <<< "$caller" > .env
  echo "API_URL=$API_URL" >> .env
  chmod 600 .env
fi

./me.sh
