#!/usr/bin/env bash
# Shows one request and its callback attempts. Usage: get.sh <id>

set -a
source "$(dirname "$0")/.env"

curl -sS "$API_URL/requests/$1" \
  -H "Authorization: Bearer $API_KEY" | jq
