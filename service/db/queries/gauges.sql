-- The queue gauges. The compute worker publishes them to Redis, and the API
-- reads the queue age itself when the gauge is missing.

-- name: GetOldestQueuedAge :one
-- Request ids are time-ordered, so the queued request with the smallest id is
-- the oldest one, and the partial index on queued requests finds it directly.
select coalesce(
  (select extract(epoch from now() - created_at)::float8
   from requests where status = 'queued' order by id limit 1),
  0)::float8 as age_s;

-- name: CountOutstanding :many
-- Only async requests are ever queued or running, so there's no mode filter.
-- Each branch matches the predicate of one partial index.
select api_key_id, count(*) as outstanding, count(*) filter (where queued) as queued
from (
  select api_key_id, true as queued from requests where status = 'queued'
  union all
  select api_key_id, false from requests where status = 'running'
  union all
  select api_key_id, false from deliveries where status in ('pending', 'retry_scheduled')
  union all
  select api_key_id, false from deliveries where status = 'in_flight'
) open_work
group by api_key_id;
