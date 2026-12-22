#!/usr/bin/env bash
# Starts a callback receiver on this machine and gives it a public HTTPS
# address through a Cloudflare quick tunnel (no account needed).
# Leave it running, and paste the address it prints into the demo.
# Needs cloudflared: brew install cloudflared

cd "$(dirname "$0")" || exit 1

python3 callback_receiver.py &
trap 'kill $!' EXIT

echo "Starting the tunnel. The address can take a minute to appear."
cloudflared tunnel --url http://localhost:9100 2>&1 |
  grep --line-buffered -o 'https://[a-z0-9-]*\.trycloudflare\.com' |
  while read -r url; do
    # A new address takes a while to appear in DNS, often a minute. Wait
    # until this machine can look it up, so the first callback gets through.
    until python3 -c "import socket, sys; socket.getaddrinfo(sys.argv[1], 443, socket.AF_INET)" \
      "${url#https://}" 2> /dev/null; do
      sleep 5
    done
    echo "Callback address: $url"
  done
