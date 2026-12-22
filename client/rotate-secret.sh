#!/usr/bin/env bash
# Replaces the webhook secret and writes the new one to .env. Callbacks carry
# a signature for the old secret too for a day, or for the number of seconds
# you pass (0 stops that now). Give the new secret to your receiver.
# Usage: rotate-secret.sh [seconds]

cd "$(dirname "$0")" || exit 1
source .env

rotated=$(curl -sS -X POST "$API_URL/me/webhook-secret/rotate" \
  -H "Authorization: Bearer $API_KEY" \
  -d "{\"expire_previous_in_s\": ${1:-86400}}")
if ! new_secret=$(jq -er .webhook_secret <<< "$rotated"); then
  jq <<< "$rotated" >&2
  exit 1
fi

printf 'API_URL=%s\nAPI_KEY=%s\nWEBHOOK_SECRET=%s\n' \
  "$API_URL" "$API_KEY" "$new_secret" > .env
chmod 600 .env

jq 'del(.webhook_secret)' <<< "$rotated"
