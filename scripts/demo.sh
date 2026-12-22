#!/usr/bin/env bash
# A step-by-step tour of the service. It stops before each step so that you
# can read the output. Start the stack first: make up
# What it creates (the API key, the webhook secret, the callback address) is
# saved in client/.env, so a second run reuses it.

cd "$(dirname "$0")/.." || exit 1

step() { printf '\n\033[1m== %s\033[0m\n' "$1"; }
pause() { read -rp "Press Enter for the next step. "; }
set_env() { # set_env NAME value: replaces or adds one line in client/.env
  grep -v "^$1=" client/.env > client/.env.tmp
  echo "$1=$2" >> client/.env.tmp
  mv client/.env.tmp client/.env && chmod 600 client/.env
}

step "1. Sign up: get an API key and a webhook secret"
[[ -f client/.env ]] && source client/.env
status=$(curl -s -o /dev/null -w '%{http_code}' \
  -H "Authorization: Bearer $API_KEY" "${API_URL:-http://localhost:8000}/me")
if [[ "$status" == 200 ]]; then
  echo "client/.env already holds a caller that works. Using it."
else
  client/signup.sh --force || exit 1
  echo "Saved the API key and the webhook secret in client/.env."
fi
pause

step "2. Sync: the result comes back in the response"
client/sync.sh
pause

step "3. Start a receiver for the callback"
echo "In a second terminal, run:   scripts/callback-receiver.sh"
echo "It prints a public address like https://example.trycloudflare.com"
read -rp "Paste that address here (or press Enter to use the built-in test receiver): " address
if [[ -n "$address" ]]; then
  set_env CALLBACK_URL "${address%/}/cb"
else
  set_env CALLBACK_URL "http://receiver:9000/cb"
fi
rm -f client/.callback.json

step "4. Async: the service answers 202 at once, with a request ID"
response=$(client/async.sh)
echo "$response"
id=$(jq -r .id <<< "$response")
pause

step "5. The trace: the job, then every callback attempt"
for _ in $(seq 60); do
  delivery=$(client/get.sh "$id" | jq -r .delivery.status)
  [[ "$delivery" == delivered || "$delivery" == dead ]] && break
  sleep 1
done
client/get.sh "$id"
pause

step "6. Verify the callback's signature with the webhook secret"
if [[ -f client/.callback.json ]]; then
  python3 scripts/verify_signature.py
else
  echo "The built-in test receiver checked the signature:"
  tail -n 1 load/results/callbacks.jsonl | jq '{id, signature_ok}'
fi
pause

step "7. Abuse: a callback URL at a private address is refused"
source client/.env
curl -s -X POST "$API_URL/async" \
  -H "Authorization: Bearer $API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "text": "x",
    "salt": "s",
    "iterations": 1,
    "callback_url": "https://169.254.169.254/latest/meta-data/"
  }' | jq
pause

step "8. Load test: a steady 300 requests per second (about 2 minutes)"
read -rp "Run it? [Y/n] " answer
[[ "$answer" == [nN]* ]] || make load

step "9. Load test: a spike to 800 requests per second (about 5 minutes)"
read -rp "Run it? [Y/n] " answer
[[ "$answer" == [nN]* ]] || make load-spike
