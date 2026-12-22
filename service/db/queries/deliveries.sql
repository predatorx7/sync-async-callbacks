-- The callback queue as the delivery worker uses it. Every state change goes
-- through a function in db/functions.sql.

-- name: ClaimDeliveries :many
select request_id, attempt_count, attempts_before_redelivery, first_attempt_at
from claim_deliveries(
  sqlc.arg(owner), sqlc.arg(max_deliveries), sqlc.arg(lease)::interval, sqlc.arg(host_cap));

-- name: GetCallbackRequest :one
-- What one callback needs, with the caller's current secret and revocation.
-- previous_webhook_secret is set only while a rotation's overlap lasts.
select r.id, r.status, r.digest_hex, r.iterations, r.error, r.callback_url,
       r.created_at, r.finished_at, r.traceparent, k.webhook_secret, k.revoked_at,
       k.previous_webhook_secret,
       coalesce(k.previous_webhook_secret_expires_at > now(), false)::boolean
         as previous_webhook_secret_valid
from requests r
join api_keys k on k.id = r.api_key_id
where r.id = sqlc.arg(id);

-- name: RecordAttempt :one
select record_attempt(
  sqlc.arg(request_id), sqlc.arg(owner), sqlc.arg(outcome), sqlc.arg(started_at),
  sqlc.arg(duration_ms), sqlc.narg(http_status)::integer, sqlc.narg(error_kind)::text,
  sqlc.narg(next_attempt_at)::timestamptz) as recorded;
