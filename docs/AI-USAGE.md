# How AI tools were used

I built this project with AI coding tools. This page says what they did, what
I decided, and where they were wrong.

## How the work was split

I used **Claude Code** as an orchestrator. It wrote a shared contract: the
interfaces, the rules, and the files that each part owns. It then briefed a
separate agent for each part, and each brief ended with the steps that verify
the part:

- The API, the workers, the load tooling, and the documents.
- Telemetry, the Kafka transport, migrations, generated queries, the
  deployment files, and signup.

A separate review agent read the code and looked only for bugs.

Before any code was written, I gave the written plan to **Gemini** as a
second, independent reviewer and asked it to find gaps and contradictions.

I set the direction and made the calls.

## How much I trusted the output, module by module

Code that an agent writes quickly is code that I haven't read deeply. I can't
have both speed and deep understanding everywhere, so I chose per module.

**Where a mistake is cheap, the agent owned the code.** I checked that it
runs and that its output makes sense, and I didn't study every line:

- The load scenarios and the report script.
- The Grafana dashboard and the diagrams.
- The mocked tests for the deployment files.

**Where a mistake is expensive or hard to undo, the agent's output was a
first draft.** I read the change, followed its effect through the rest of the
request path, and had the tool explain its reasoning before I accepted it:

- Authentication, signup, and key and secret rotation.
- Callback signing and the guard on callback URLs.
- The queue: the SQL functions that claim, lease, and complete a job.
- Delivery: retries, the deadline, and the `dead` state.
- Rate limiting and admission, which decide what gets refused.
- The database migrations.

Most of the mistakes listed below were in this second group, and that's where
the review agent, the tests, and the failure drills went too.

The time that the first group saved is the time I spent on the second.

## Decisions I made

- No shared state in process memory. It lives in Redis or Postgres.
- Every calculation is checked with a throwaway script.
- The Postgres queue is the default, and the Kafka transport is opt-in.
- A callback URL per request, not registered webhook endpoints.
- Time-ordered IDs (UUIDv7), not a separate counter per caller.
- Every error uses RFC 9457, and the documents follow named standards.
- Curl scripts for the client, in place of a larger CLI.
- The rate limit charges by predicted cost. I asked how a cost could be known
  before the work runs, and the answer was the iteration count.
- Signup and rotation replace hard-coded webhook secrets. I noticed the
  secrets in the test receiver.
- sqlc in full, with its measured cost written down in
  [the design document](DESIGN.md#raw-sql-and-sql-functions-not-an-orm).
- No deployment to a cloud account. The deployment files stay, with tests.

## Where the tools were wrong, and how each mistake was caught

- **An invented test value.** The first specification contained a made-up
  hash as the "known answer". A computed value replaced it before any agent
  used it.
- **A retry schedule that could never reach its deadline.** The schedule was
  described as lasting 24 hours. A simulation showed that it ends long before
  that. The schedule was redesigned and simulated again.
- **Three correctness bugs in the plan, found by the second reviewer.** A
  shared signing secret that would have let one caller forge callbacks to
  another, authentication that would have stopped working when Redis was
  down, and a crash case that could leave a job stuck forever.
- **A throughput cap.** Both workers slept on a timer whenever all their
  slots were full, which capped throughput near 120 jobs per second. The load
  test found it. After the fix, the worker peaks at about 340 to 360.
- **A dropped error and a blocked queue.** An unexpected error during a
  callback attempt was dropped, so the callback was retried forever. And one
  slow receiver could block callbacks to every other host. The review agent
  found both, and each fix has a test.
- **A heartbeat that didn't work.** Debezium's heartbeat setting alone didn't
  advance the replication slot. Watching the slot showed it.
- **Deployment tests that passed for the wrong reason.** A first attempt
  compared mocked IDs that were identical, so the comparison could never
  fail. Breaking the configuration on purpose showed it.

## How it's tested

- **Few tests.** Each one covers a behavior that would hurt if it broke.
- **Load runs**, steady and spike, that count accepted, refused, and failed
  requests.
- **Failure drills** that count missing and duplicate callbacks: the database
  stopped, a worker killed mid-run, Redis stopped, and Debezium stopped.
