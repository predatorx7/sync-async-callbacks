#!/usr/bin/env bash
# A step-by-step tour of the service. Start the stack first: make up
#
# The tour stops before each step so that you can read the output.
# It saves the API key, the webhook secret, and the callback address in
# client/.env, so a second run reuses them.

cd "$(dirname "$0")/.."

title() { printf '\n\033[1m== %s\033[0m\n' "$1"; }
pause() { read -rp "Press Enter for the next step. "; }


title "1. Sign up: get an API key and a webhook secret, unless client/.env has them"

client/signup.sh
pause


title "2. Sync: the result comes back in the response"

client/sync.sh
pause


title "3. Start a receiver for the callback"

echo "In a second terminal, run:   scripts/callback-receiver.sh"
echo "In a third terminal, run:    cloudflared tunnel --url http://localhost:9100"
echo "The tunnel prints a public address like https://example.trycloudflare.com"
echo "A new address can take a minute to start working."
read -rp "Paste that address here (or press Enter to use the built-in test receiver): " address

source client/.env
if [[ -n "$address" ]]; then
  callback_url="${address%/}/cb"
else
  callback_url="http://receiver:9000/cb"
  # The built-in receiver needs the webhook secret to check the signature.
  curl -s -X POST localhost:9000/admin/secrets \
    -d "{\"secret\": \"$WEBHOOK_SECRET\"}" > /dev/null
fi

# Save the address in client/.env, in place of any earlier one.
grep -v '^CALLBACK_URL=' client/.env > client/.env.new
echo "CALLBACK_URL=$callback_url" >> client/.env.new
mv client/.env.new client/.env
chmod 600 client/.env

rm -f client/.callback.json # forget the callback of an earlier run


title "4. Async: the service answers 202 at once, with a request ID"

client/async.sh | tee client/.async.json
id=$(jq -r .id client/.async.json)
rm client/.async.json
pause


title "5. The trace: the job, then every callback attempt"

# Wait, for up to a minute, until the callback is delivered or given up on.
for _ in {1..60}; do
  delivery=$(client/get.sh "$id" 2> /dev/null | jq -r .delivery.status)
  if [[ "$delivery" == "delivered" || "$delivery" == "dead" ]]; then
    break
  fi
  sleep 1
done

client/get.sh "$id"
pause


title "6. Verify the callback's signature with the webhook secret"

if [[ -f client/.callback.json ]]; then
  # Your own receiver saved the callback. Check its signature here.
  python3 scripts/verify_signature.py
else
  echo "The built-in test receiver checked the signature:"
  tail -n 1 load/results/callbacks.jsonl | jq '{id, signature_ok}'
fi
pause


title "7. Abuse: a callback URL at a private address is refused"

set -v # print the command that runs next
curl -s -X POST "$API_URL/async" \
  -H "Authorization: Bearer $API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "text": "x",
    "salt": "s",
    "iterations": 1,
    "callback_url": "https://169.254.169.254/latest/meta-data/"
  }' | jq
set +v
pause


title "8. Load test: a steady 300 requests per second (about 2 minutes)"

read -rp "Run it? [y/n] " answer
if [[ "$answer" == "y" ]]; then
  make load
fi


title "9. Load test: a spike to 800 requests per second (about 5 minutes)"

read -rp "Run it? [y/n] " answer
if [[ "$answer" == "y" ]]; then
  make load-spike
fi
