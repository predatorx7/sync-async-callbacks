#!/usr/bin/env bash
# Queues the work. The result goes to the callback URL.
# Copy the "id" from the answer and pass it to get.sh.

set -a
source "$(dirname "$0")/.env"

curl -sS -X POST "$API_URL/async" \
  -H "Authorization: Bearer $API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "text": "hello world",
    "salt": "demo-salt",
    "iterations": 100000,
    "callback_url": "http://receiver:9000/cb"
  }' | jq
