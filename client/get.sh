#!/usr/bin/env bash
# Shows one request and its callback attempts. Usage: get.sh <id>

set -a
source "$(dirname "$0")/.env"

set -v # print the command that runs next
curl -sS "$API_URL/requests/$1" \
  -H "Authorization: Bearer $API_KEY" | jq
