#!/usr/bin/env bash
# Queues a callback that ended up dead again. The API answers 409 for a
# callback in any other state. Usage: redeliver.sh <id>

set -a
source "$(dirname "$0")/.env"

set -v # print the command that runs next
curl -sS -X POST "$API_URL/requests/$1/redeliver" \
  -H "Authorization: Bearer $API_KEY" | jq
