#!/usr/bin/env bash
# Checks that the API is up.

set -a
source "$(dirname "$0")/.env"

curl -sS "$API_URL/healthz" | jq
