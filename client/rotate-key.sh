#!/usr/bin/env bash
# Replaces the API key and writes the new one to .env. The old key keeps
# working for a day, or for the number of seconds you pass (0 ends it now).
# Usage: rotate-key.sh [seconds]

cd "$(dirname "$0")" || exit 1
source .env

rotated=$(curl -sS -X POST "$API_URL/me/api-key/rotate" \
  -H "Authorization: Bearer $API_KEY" \
  -d "{\"expire_previous_in_s\": ${1:-86400}}")
if ! new_key=$(jq -er .api_key <<< "$rotated"); then
  jq <<< "$rotated" >&2
  exit 1
fi

printf 'API_URL=%s\nAPI_KEY=%s\nWEBHOOK_SECRET=%s\n' \
  "$API_URL" "$new_key" "$WEBHOOK_SECRET" > .env
chmod 600 .env

jq 'del(.api_key)' <<< "$rotated"
