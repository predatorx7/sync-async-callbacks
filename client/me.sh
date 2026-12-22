#!/usr/bin/env bash
# Shows the caller's name, limits, and the state of its key and secret.

set -a
source "$(dirname "$0")/.env"

curl -sS "$API_URL/me" \
  -H "Authorization: Bearer $API_KEY" | jq
