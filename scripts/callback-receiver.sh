#!/usr/bin/env bash
# Starts a callback receiver on this machine, on port 9100.
# It prints each callback and saves the last one for verify_signature.py.
# Stop it with Ctrl-C.

cd "$(dirname "$0")"

echo "The receiver listens on http://localhost:9100"
echo
echo "To give it a public HTTPS address, run this in another terminal:"
echo
echo "    cloudflared tunnel --url http://localhost:9100"
echo
echo "It prints an address like https://example.trycloudflare.com"
echo "A new address can take a minute to start working."
echo
echo "Waiting for callbacks."

python3 callback_receiver.py
