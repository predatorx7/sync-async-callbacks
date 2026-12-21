-- Queue steps. Workers call these functions; they never write queue state
-- with ad hoc SQL. Every function uses "create or replace", so you can apply
-- this file again to a database that already has them.

-- Starts the given jobs for p_owner. This is the only statement that turns a
-- job into a running one, and it rechecks that each job can still be claimed:
-- it's queued, or it's running and its lease expired (its worker died). When
-- another transaction holds a row, the update waits for it and then checks the
-- new state of the row, so two workers never start the same job.
create or replace function start_jobs(p_ids uuid[], p_owner text, p_lease interval)
returns setof requests
language sql
as $$
  update requests r
  set status = 'running',
      lease_owner = p_owner,
      lease_expires_at = now() + p_lease,
      started_at = coalesce(r.started_at, now()),
      attempts = r.attempts + 1
  where r.id = any(p_ids)
    and (r.status = 'queued'
         or (r.status = 'running' and r.lease_expires_at < now()))
  returning r.*;
$$;

-- The signature of claim_jobs gained a parameter, and "create or replace"
-- can't change a signature. Dropping the old one keeps this file safe to
-- apply again.
drop function if exists claim_jobs(text, integer, interval);

-- Claims up to p_limit jobs: queued ones, and running ones whose lease
-- expired. SKIP LOCKED lets workers claim in parallel without waiting on each
-- other. With p_min_queued_age, a queued job is claimed only after it has
-- waited that long: the "cdc" transport uses this as its safety net, so that
-- it picks up only the jobs that Kafka didn't bring in time.
create or replace function claim_jobs(
  p_owner text, p_limit integer, p_lease interval,
  p_min_queued_age interval default '0 seconds')
returns setof requests
language sql
as $$
  with expired as (
    select id from requests
    where status = 'running' and lease_expires_at < now()
    order by id limit p_limit
    for update skip locked
  ),
  queued as (
    select id from requests
    where status = 'queued' and created_at <= now() - p_min_queued_age
    order by id limit p_limit
    for update skip locked
  ),
  picked as (
    select id from (
      select id from expired union all select id from queued
    ) candidates
    order by id limit p_limit
  )
  select * from start_jobs(array(select id from picked), p_owner, p_lease);
$$;

-- Claims one job by id: the "cdc" transport calls this for each Kafka message.
-- Returns nothing when the job is already finished or another worker holds a
-- live lease on it, which makes a message that arrives twice or late harmless.
create or replace function claim_job_by_id(p_id uuid, p_owner text, p_lease interval)
returns setof requests
language sql
as $$
  select * from start_jobs(array[p_id], p_owner, p_lease);
$$;

-- Saves a result and, in the same transaction, creates the callback to send.
-- The work is deterministic, so any worker may finish a running job; the
-- status check makes sure only the first one counts.
create or replace function complete_job(p_id uuid, p_digest_hex text)
returns boolean
language plpgsql
as $$
declare
  r requests;
begin
  update requests
  set status = 'succeeded', digest_hex = p_digest_hex, text = null,
      finished_at = now(), lease_owner = null, lease_expires_at = null
  where id = p_id and status = 'running'
  returning * into r;
  if not found then
    return false;
  end if;
  if r.callback_url is not null then
    insert into deliveries (request_id, api_key_id, callback_host)
    values (r.id, r.api_key_id, r.callback_host)
    on conflict do nothing;
  end if;
  return true;
end;
$$;

-- Marks a job as failed for good. The failure is still delivered.
create or replace function fail_job(p_id uuid, p_error jsonb)
returns boolean
language plpgsql
as $$
declare
  r requests;
begin
  update requests
  set status = 'failed', error = p_error, text = null,
      finished_at = now(), lease_owner = null, lease_expires_at = null
  where id = p_id and status = 'running'
  returning * into r;
  if not found then
    return false;
  end if;
  if r.callback_url is not null then
    insert into deliveries (request_id, api_key_id, callback_host)
    values (r.id, r.api_key_id, r.callback_host)
    on conflict do nothing;
  end if;
  return true;
end;
$$;

-- Claims up to p_limit callbacks that are due, oldest first, while keeping
-- each callback host at or under p_host_cap callbacks in flight. A host that
-- is already at the cap is left out before the candidates are picked, so a
-- slow receiver with a long backlog can't hide the callbacks of other hosts.
-- The cap is approximate when several workers claim at the same instant.
create or replace function claim_deliveries(
  p_owner text, p_limit integer, p_lease interval, p_host_cap integer)
returns setof deliveries
language sql
as $$
  with busy as (
    select callback_host, count(*) as in_flight
    from deliveries
    where status = 'in_flight' and lease_expires_at >= now()
    group by callback_host
  ),
  locked as (
    select d.request_id, d.callback_host, d.next_attempt_at
    from deliveries d
    where ((d.status in ('pending', 'retry_scheduled') and d.next_attempt_at <= now())
        or (d.status = 'in_flight' and d.lease_expires_at < now()))
      and not exists (
        select 1 from busy b
        where b.callback_host = d.callback_host and b.in_flight >= p_host_cap)
    order by d.next_attempt_at
    limit p_limit * 4
    for update of d skip locked
  ),
  ranked as (
    select l.request_id, l.next_attempt_at,
           row_number() over (
             partition by l.callback_host order by l.next_attempt_at, l.request_id
           ) + coalesce(b.in_flight, 0) as host_slot
    from locked l
    left join busy b using (callback_host)
  ),
  picked as (
    select request_id from ranked
    where host_slot <= p_host_cap
    order by next_attempt_at limit p_limit
  )
  update deliveries d
  set status = 'in_flight',
      lease_owner = p_owner,
      lease_expires_at = now() + p_lease,
      attempt_count = d.attempt_count + 1,
      first_attempt_at = coalesce(d.first_attempt_at, now())
  from picked
  where d.request_id = picked.request_id
  returning d.*;
$$;

-- Records the result of one callback attempt and moves the delivery on.
-- p_outcome is 'delivered', 'retry', or 'dead'. A worker that lost its
-- lease changes nothing and gets false.
create or replace function record_attempt(
  p_request_id uuid, p_owner text, p_outcome text, p_started_at timestamptz,
  p_duration_ms integer, p_http_status integer, p_error_kind text,
  p_next_attempt_at timestamptz)
returns boolean
language plpgsql
as $$
declare
  d deliveries;
begin
  update deliveries
  set status = case p_outcome
                 when 'delivered' then 'delivered'::delivery_status
                 when 'retry' then 'retry_scheduled'::delivery_status
                 else 'dead'::delivery_status
               end,
      next_attempt_at = coalesce(p_next_attempt_at, next_attempt_at),
      delivered_at = case when p_outcome = 'delivered' then now() end,
      last_error = p_error_kind,
      lease_owner = null,
      lease_expires_at = null
  where request_id = p_request_id
    and status = 'in_flight' and lease_owner = p_owner
  returning * into d;
  if not found then
    return false;
  end if;
  insert into delivery_attempts
    (request_id, attempt_no, started_at, duration_ms, http_status, outcome, error_kind)
  values
    (p_request_id, d.attempt_count, p_started_at, p_duration_ms, p_http_status,
     p_outcome, p_error_kind);
  return true;
end;
$$;

-- Puts a dead callback back in the queue. Returns false if it isn't dead
-- or doesn't belong to the caller. attempt_count keeps counting, so attempt
-- numbers in the trace never repeat. The retry limits start over instead:
-- attempts_before_redelivery marks where the new attempt budget begins, and
-- clearing first_attempt_at starts a new retry window at the next claim.
create or replace function redeliver(p_request_id uuid, p_api_key_id uuid)
returns boolean
language sql
as $$
  with updated as (
    update deliveries
    set status = 'pending', next_attempt_at = now(),
        attempts_before_redelivery = attempt_count,
        first_attempt_at = null, last_error = null
    where request_id = p_request_id and api_key_id = p_api_key_id
      and status = 'dead'
    returning 1
  )
  select exists (select 1 from updated);
$$;
