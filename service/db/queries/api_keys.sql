-- Callers and their API keys. The API runs these.

-- name: GetActiveApiKey :one
select id, name, rate_per_sec, burst, max_outstanding
from api_keys
where key_hash = sqlc.arg(key_hash) and revoked_at is null;

-- name: UpsertApiKey :exec
-- Creates the caller, or updates it by name. A limit that's null gets its default.
insert into api_keys (name, key_hash, webhook_secret, rate_per_sec, burst, max_outstanding)
values (
  sqlc.arg(name), sqlc.arg(key_hash), sqlc.arg(webhook_secret),
  coalesce(sqlc.narg(rate_per_sec)::integer, 50),
  coalesce(sqlc.narg(burst)::integer, 100),
  coalesce(sqlc.narg(max_outstanding)::integer, 2000)
)
on conflict (name) do update
set key_hash = excluded.key_hash, webhook_secret = excluded.webhook_secret,
    rate_per_sec = excluded.rate_per_sec, burst = excluded.burst,
    max_outstanding = excluded.max_outstanding;
