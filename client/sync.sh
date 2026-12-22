#!/usr/bin/env bash
# Runs the work and prints the result.

set -a
source "$(dirname "$0")/.env"

set -v # print the command that runs next
curl -sS -X POST "$API_URL/sync" \
  -H "Authorization: Bearer $API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "text": "hello world",
    "salt": "demo-salt",
    "iterations": 100000
  }' | jq
