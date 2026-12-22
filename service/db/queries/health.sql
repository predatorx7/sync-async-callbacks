-- name: Ping :one
-- The readiness probe: succeeds when Postgres answers.
select 1::integer as ok;
