-- Adds what a caller needs to rotate its API key and its webhook secret: one
-- "previous" slot for each, with an expiry time. See api_keys in db/ddl.sql.

-- migrate:up

/*
Statement 0
*/
SET SESSION statement_timeout = 3000;
SET SESSION lock_timeout = 3000;
ALTER TABLE "public"."api_keys" ADD COLUMN "key_rotated_at" timestamp with time zone;

/*
Statement 1
*/
SET SESSION statement_timeout = 3000;
SET SESSION lock_timeout = 3000;
ALTER TABLE "public"."api_keys" ADD COLUMN "previous_key_expires_at" timestamp with time zone;

/*
Statement 2
*/
SET SESSION statement_timeout = 3000;
SET SESSION lock_timeout = 3000;
ALTER TABLE "public"."api_keys" ADD COLUMN "previous_key_hash" bytea;

/*
Statement 3
*/
SET SESSION statement_timeout = 3000;
SET SESSION lock_timeout = 3000;
ALTER TABLE "public"."api_keys" ADD COLUMN "previous_webhook_secret" text COLLATE "pg_catalog"."default";

/*
Statement 4
*/
SET SESSION statement_timeout = 3000;
SET SESSION lock_timeout = 3000;
ALTER TABLE "public"."api_keys" ADD COLUMN "previous_webhook_secret_expires_at" timestamp with time zone;

/*
Statement 5
*/
SET SESSION statement_timeout = 3000;
SET SESSION lock_timeout = 3000;
ALTER TABLE "public"."api_keys" ADD COLUMN "webhook_secret_rotated_at" timestamp with time zone;

/*
Statement 6
  - ACQUIRES_SHARE_LOCK: Non-concurrent index creates will lock out writes to the table during the duration of the index build.
*/
SET SESSION statement_timeout = 3000;
SET SESSION lock_timeout = 3000;
CREATE INDEX api_keys_previous_key_hash ON public.api_keys USING btree (previous_key_hash) WHERE (previous_key_hash IS NOT NULL);

-- migrate:down

drop index api_keys_previous_key_hash;
alter table api_keys
  drop column key_rotated_at,
  drop column previous_key_expires_at,
  drop column previous_key_hash,
  drop column previous_webhook_secret,
  drop column previous_webhook_secret_expires_at,
  drop column webhook_secret_rotated_at;
