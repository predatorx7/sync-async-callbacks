-- Schema. This file and functions.sql are the declared schema: the single
-- source of truth for the database. A database gets the schema from the
-- migrations in db/migrations. After you edit this file, run
-- "make migration name=<name>" to write the migration for your change.

create type request_mode as enum ('sync', 'async');
create type request_status as enum ('queued', 'running', 'succeeded', 'failed');
create type delivery_status as enum
  ('pending', 'in_flight', 'retry_scheduled', 'delivered', 'dead');

-- A caller. Only a SHA-256 hash of the API key is stored.
--
-- A rotation moves the current key or secret to its "previous" column, where
-- it stays valid until its expiry time. One row per caller with one previous
-- slot is the smallest schema that gives a rotation an overlap period. The
-- cost: a second rotation during the overlap replaces the previous slot, so
-- it ends the older credential at once.
create table api_keys (
  id               uuid primary key default uuidv7(),
  name             text not null unique,
  key_hash         bytea not null unique,
  webhook_secret   text not null,          -- signs this caller's callbacks
  rate_per_sec     integer not null default 50,
  burst            integer not null default 100,
  max_outstanding  integer not null default 2000,  -- fair-share cap
  created_at       timestamptz not null default now(),
  revoked_at       timestamptz,
  previous_key_hash                   bytea,  -- still accepted until its expiry
  previous_key_expires_at             timestamptz,
  previous_webhook_secret             text,   -- still signs until its expiry
  previous_webhook_secret_expires_at  timestamptz,
  key_rotated_at                      timestamptz,
  webhook_secret_rotated_at           timestamptz
);

-- Authentication looks a key up by either hash.
create index api_keys_previous_key_hash on api_keys (previous_key_hash)
  where previous_key_hash is not null;

-- One row per request. For async requests, the row is also the job:
-- workers claim it with a lease.
create table requests (
  id                uuid primary key default uuidv7(),  -- time-ordered
  api_key_id        uuid not null references api_keys (id),
  mode              request_mode not null,
  status            request_status not null,
  input_hmac        bytea not null,   -- keyed hash of the whole input
  text              text,             -- cleared when the job finishes
  salt              text not null,
  iterations        integer not null,
  callback_url      text,
  callback_host     text,
  idempotency_key   text,
  traceparent       text,             -- W3C trace context of the accepting request
  digest_hex        text,
  error             jsonb,
  attempts          integer not null default 0,
  lease_owner       text,
  lease_expires_at  timestamptz,
  created_at        timestamptz not null default now(),
  started_at        timestamptz,
  finished_at       timestamptz
);

create unique index requests_idempotency
  on requests (api_key_id, idempotency_key) where idempotency_key is not null;
create index requests_by_caller on requests (api_key_id, id desc);
create index requests_queued on requests (id) where status = 'queued';
create index requests_running on requests (lease_expires_at) where status = 'running';

-- One row per async request whose work has finished: the callback to send.
create table deliveries (
  request_id        uuid primary key references requests (id),
  api_key_id        uuid not null references api_keys (id),
  callback_host     text not null,
  status            delivery_status not null default 'pending',
  attempt_count     integer not null default 0,
  -- attempt_count at the last redelivery. Attempts after it count against
  -- the retry limits; first_attempt_at is the start of that same window.
  attempts_before_redelivery  integer not null default 0,
  next_attempt_at   timestamptz not null default now(),
  first_attempt_at  timestamptz,
  lease_owner       text,
  lease_expires_at  timestamptz,
  last_error        text,
  delivered_at      timestamptz,
  created_at        timestamptz not null default now()
);

create index deliveries_due on deliveries (next_attempt_at)
  where status in ('pending', 'retry_scheduled');
create index deliveries_in_flight on deliveries (callback_host)
  where status = 'in_flight';

-- One row per callback attempt. Together they are the delivery trace.
create table delivery_attempts (
  id           bigint generated always as identity primary key,
  request_id   uuid not null references requests (id),
  attempt_no   integer not null,
  started_at   timestamptz not null,
  duration_ms  integer not null,
  http_status  integer,
  outcome      text not null check (outcome in ('delivered', 'retry', 'dead')),
  error_kind   text            -- coarse category; never an IP or a body
);

create index delivery_attempts_by_request on delivery_attempts (request_id, attempt_no);

-- The transactional outbox of the "cdc" job transport. The API inserts one row
-- in the same statement that inserts the request, so a job is announced if and
-- only if it's stored. Debezium reads the inserts from the write-ahead log and
-- publishes them to Kafka. Nothing reads this table with a query. The compute
-- worker deletes rows that are more than 24 hours old.
create table outbox (
  id          bigint generated always as identity primary key,
  request_id  uuid not null references requests (id),
  created_at  timestamptz not null default now()
);

-- The only table that Debezium's replication slot decodes.
create publication outbox_pub for table outbox;
