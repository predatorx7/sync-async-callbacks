#!/usr/bin/env bash
# Sends the callback for a finished request again. Usage: redeliver.sh <id>

set -a
source "$(dirname "$0")/.env"

curl -sS -X POST "$API_URL/requests/$1/redeliver" \
  -H "Authorization: Bearer $API_KEY" | jq
