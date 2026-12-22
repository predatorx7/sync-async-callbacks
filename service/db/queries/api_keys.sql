-- Callers and their API keys. The API runs these.

-- name: GetActiveApiKey :one
-- Finds the caller by its current key, or by its previous key while that key
-- hasn't expired. previous_key_ttl_s is how long a match on the previous key
-- stays valid; it means nothing when is_current is true.
select id, name, rate_per_sec, burst, max_outstanding,
       (key_hash = sqlc.arg(key_hash))::boolean as is_current,
       coalesce(extract(epoch from previous_key_expires_at - now()), 0)::float8
         as previous_key_ttl_s
from api_keys
where revoked_at is null
  and (key_hash = sqlc.arg(key_hash)
       or (previous_key_hash = sqlc.arg(key_hash) and previous_key_expires_at > now()));

-- name: CreateCaller :one
-- Creates a caller with the default limits. Returns no row when the name is taken.
insert into api_keys (name, key_hash, webhook_secret)
values (sqlc.arg(name), sqlc.arg(key_hash), sqlc.arg(webhook_secret))
on conflict (name) do nothing
returning id, name, rate_per_sec, burst, max_outstanding, created_at;

-- name: GetCaller :one
-- A caller's own record, without the key hashes and the secrets.
select id, name, rate_per_sec, burst, max_outstanding, created_at,
       key_rotated_at, webhook_secret_rotated_at,
       previous_key_expires_at, previous_webhook_secret_expires_at,
       coalesce(previous_key_expires_at > now(), false)::boolean as previous_key_valid,
       coalesce(previous_webhook_secret_expires_at > now(), false)::boolean
         as previous_webhook_secret_valid
from api_keys
where id = sqlc.arg(id) and revoked_at is null;

-- name: RotateApiKey :one
-- Makes key_hash the caller's key. The key it replaces stays valid for the
-- overlap. The key that was in the previous slot ends now: replaced_key_hash
-- and ended_key_hash name the cache entries to delete.
with old as (
  select o.id, o.previous_key_hash from api_keys o
  where o.id = sqlc.arg(id) and o.revoked_at is null for update
)
update api_keys k
set previous_key_hash = k.key_hash,
    previous_key_expires_at = now() + sqlc.arg(overlap)::interval,
    key_hash = sqlc.arg(key_hash),
    key_rotated_at = now()
from old
where k.id = old.id
returning k.previous_key_hash as replaced_key_hash, old.previous_key_hash as ended_key_hash,
          k.key_rotated_at, k.previous_key_expires_at;

-- name: RotateWebhookSecret :one
-- Makes webhook_secret the caller's secret. The delivery worker also signs
-- with the secret it replaces until the overlap ends.
update api_keys
set previous_webhook_secret = webhook_secret,
    previous_webhook_secret_expires_at = now() + sqlc.arg(overlap)::interval,
    webhook_secret = sqlc.arg(webhook_secret),
    webhook_secret_rotated_at = now()
where id = sqlc.arg(id) and revoked_at is null
returning webhook_secret_rotated_at, previous_webhook_secret_expires_at;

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
