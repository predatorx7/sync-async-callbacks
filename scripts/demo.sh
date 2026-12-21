#!/usr/bin/env bash
# Walks through the API: one sync request, one async request with its
# callback, and two callback URLs that the service refuses.
# Needs the stack to be running: make up
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
API_KEY="${API_KEY:-demo-key-1}"
auth=(-H "Authorization: Bearer ${API_KEY}" -H "Content-Type: application/json")
pretty() { python3 -m json.tool; }
step() { printf '\n\033[1m== %s\033[0m\n' "$1"; }

step "1. Sync: the result comes back in the response"
curl -s "${auth[@]}" "${BASE_URL}/sync" \
  -d '{"text": "hello world", "salt": "demo-salt", "iterations": 100000}' | pretty

step "2. Async: the service answers 202 at once, with a request id"
response=$(curl -s "${auth[@]}" "${BASE_URL}/async" \
  -d '{"text": "hello world", "salt": "demo-salt", "iterations": 100000,
       "callback_url": "http://receiver:9000/cb"}')
echo "${response}" | pretty
id=$(echo "${response}" | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')

step "3. A moment later: the job is done and the callback is delivered"
sleep 2
curl -s "${auth[@]}" "${BASE_URL}/requests/${id}" | pretty

step "4. What the receiver recorded (signature checked)"
tail -n 1 load/results/callbacks.jsonl | pretty

step "5. A callback URL that points at a private address is refused"
curl -s "${auth[@]}" "${BASE_URL}/async" \
  -d '{"text": "x", "salt": "s", "iterations": 1,
       "callback_url": "https://169.254.169.254/latest/meta-data/"}' | pretty

step "6. A host name that resolves to a private address is blocked at delivery"
response=$(curl -s "${auth[@]}" "${BASE_URL}/async" \
  -d '{"text": "x", "salt": "s", "iterations": 1,
       "callback_url": "https://localhost/cb"}')
id=$(echo "${response}" | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')
sleep 2
curl -s "${auth[@]}" "${BASE_URL}/requests/${id}" | pretty
