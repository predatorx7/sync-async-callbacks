#!/usr/bin/env bash
# Checks that the API is up.

set -a
source "$(dirname "$0")/.env"

set -v # print the command that runs next
curl -sS "$API_URL/healthz" | jq
