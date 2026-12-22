#!/usr/bin/env bash
# Makes sure .env holds an API key that works.
# If it doesn't, signs up a new caller and saves its key and secret in .env.

cd "$(dirname "$0")"

# 1. Load the saved key, if there is one.
if [[ -f .env ]]; then
  source .env
fi
API_URL="${API_URL:-http://localhost:8000}"

# 2. Does the saved key still work? Ask GET /me and look at the status code.
status=$(curl -s -o /dev/null -w '%{http_code}' "$API_URL/me" \
  -H "Authorization: Bearer $API_KEY")

# 3. If it doesn't, sign up and save the new key and secret.
if [[ "$status" != 200 ]]; then
  echo "No working key in .env. Calling POST $API_URL/signup"
  curl -sS -X POST "$API_URL/signup" > signup.json

  echo "API_URL=$API_URL" > .env
  echo "API_KEY=$(jq -r .api_key signup.json)" >> .env
  echo "WEBHOOK_SECRET=$(jq -r .webhook_secret signup.json)" >> .env
  rm signup.json
  chmod 600 .env # only you can read the key
fi

# 4. Show the caller that .env now holds.
./me.sh
