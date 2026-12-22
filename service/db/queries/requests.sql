-- Requests as the API writes and reads them.

-- name: InsertSyncResult :one
-- Both timestamps come from the database clock, so that they compare
-- correctly with each other and with every other row.
insert into requests
  (api_key_id, mode, status, input_hmac, salt, iterations, digest_hex,
   created_at, started_at, finished_at)
select
  sqlc.arg(api_key_id)::uuid, 'sync', 'succeeded', sqlc.arg(input_hmac)::bytea,
  sqlc.arg(salt)::text, sqlc.arg(iterations)::integer, sqlc.arg(digest_hex)::text,
  received.at, received.at, now()
from (select now() - sqlc.arg(elapsed)::interval as at) received
returning id, mode, status, digest_hex, iterations, created_at, finished_at;

-- name: InsertJob :one
-- The conflict target is the partial unique index on (api_key_id, idempotency_key).
-- A key that another request inserted a moment ago inserts nothing and returns no row.
insert into requests
  (api_key_id, mode, status, input_hmac, text, salt, iterations,
   callback_url, callback_host, idempotency_key, traceparent)
values
  (sqlc.arg(api_key_id), 'async', 'queued', sqlc.arg(input_hmac), sqlc.arg(text)::text,
   sqlc.arg(salt), sqlc.arg(iterations), sqlc.arg(callback_url)::text,
   sqlc.arg(callback_host)::text, sqlc.narg(idempotency_key), sqlc.narg(traceparent))
on conflict (api_key_id, idempotency_key) where idempotency_key is not null do nothing
returning id, mode, status, created_at;

-- name: InsertJobWithOutbox :one
-- The "cdc" job transport: InsertJob, plus the outbox row that Debezium
-- publishes to Kafka. One statement is atomic, so a job is never stored
-- without being announced, or announced without being stored.
with job as (
  insert into requests
    (api_key_id, mode, status, input_hmac, text, salt, iterations,
     callback_url, callback_host, idempotency_key, traceparent)
  values
    (sqlc.arg(api_key_id), 'async', 'queued', sqlc.arg(input_hmac), sqlc.arg(text)::text,
     sqlc.arg(salt), sqlc.arg(iterations), sqlc.arg(callback_url)::text,
     sqlc.arg(callback_host)::text, sqlc.narg(idempotency_key), sqlc.narg(traceparent))
  on conflict (api_key_id, idempotency_key) where idempotency_key is not null do nothing
  returning id, mode, status, created_at
),
announced as (
  insert into outbox (request_id) select id from job
)
select id, mode, status, created_at from job;

-- name: GetRequestByIdempotencyKey :one
select id, mode, status, created_at, input_hmac
from requests
where api_key_id = sqlc.arg(api_key_id) and idempotency_key = sqlc.arg(idempotency_key)::text;

-- name: ListRequests :many
-- Keyset pagination on the primary key. The IDs are UUIDv7, so ordering by ID
-- is ordering by creation time, and the index on (api_key_id, id desc) serves it.
select
  r.id, r.mode, r.status, r.salt, r.iterations, r.callback_url, r.idempotency_key,
  r.digest_hex, r.error, r.attempts, r.created_at, r.started_at, r.finished_at
from requests r
where r.api_key_id = sqlc.arg(api_key_id)
  and (sqlc.narg(mode)::request_mode is null or r.mode = sqlc.narg(mode)::request_mode)
  and (sqlc.narg(status)::request_status is null or r.status = sqlc.narg(status)::request_status)
  and (sqlc.narg(cursor)::uuid is null or r.id < sqlc.narg(cursor)::uuid)
order by r.id desc
limit sqlc.arg(page_size);

-- name: GetRequest :one
-- One of the caller's requests, with the state of its callback when it has one.
select
  r.id, r.mode, r.status, r.salt, r.iterations, r.callback_url, r.idempotency_key,
  r.digest_hex, r.error, r.attempts, r.created_at, r.started_at, r.finished_at,
  d.status as delivery_status, d.attempt_count, d.next_attempt_at, d.delivered_at, d.last_error
from requests r
left join deliveries d on d.request_id = r.id
where r.id = sqlc.arg(id) and r.api_key_id = sqlc.arg(api_key_id);

-- name: ListDeliveryAttempts :many
select attempt_no, started_at, duration_ms, http_status, outcome, error_kind
from delivery_attempts
where request_id = sqlc.arg(request_id)
order by id;

-- name: Redeliver :one
select redeliver(sqlc.arg(request_id), sqlc.arg(api_key_id)) as queued;
