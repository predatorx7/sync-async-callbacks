#!/usr/bin/env bash
# Lists recent requests. Usage: list.sh [sync|async]

set -a
source "$(dirname "$0")/.env"

set -v # print the command that runs next
curl -sS "$API_URL/requests?limit=5${1:+&mode=$1}" \
  -H "Authorization: Bearer $API_KEY" | jq
