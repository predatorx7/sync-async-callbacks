-- The job queue as the compute worker uses it. Every state change goes
-- through a function in db/functions.sql.

-- name: ClaimJobs :many
select id, text, salt, iterations, attempts, traceparent
from claim_jobs(
  sqlc.arg(owner), sqlc.arg(max_jobs),
  sqlc.arg(lease)::interval, sqlc.arg(min_queued_age)::interval);

-- name: ClaimJobById :one
select id, text, salt, iterations, attempts, traceparent
from claim_job_by_id(sqlc.arg(id), sqlc.arg(owner), sqlc.arg(lease)::interval);

-- name: CompleteJob :one
select complete_job(sqlc.arg(id), sqlc.arg(digest_hex)) as changed;

-- name: FailJob :one
select fail_job(sqlc.arg(id), sqlc.arg(error)) as changed;

-- name: DeleteOldOutboxRows :exec
delete from outbox where created_at < now() - sqlc.arg(retention)::interval;
