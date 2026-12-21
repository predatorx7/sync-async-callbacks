# How AI tools were used

This project was built with AI coding tools. This page says what they did,
what I decided, and where they were wrong.

## Tools

- **Claude Code** for research, planning, writing code, and review.
- **Gemini** as a second, independent reviewer of the plan.

## How the work was split

1. **Design first, in conversation.** Before any code, I worked through the
   design with Claude Code: what the job should be, how the queue works, how
   retries behave, how to block unsafe callback URLs, and how the service
   refuses load. I asked for the alternatives and the reason for each choice,
   and I asked for every calculation to be checked with a short script.
1. **An independent review.** I gave the written plan to Gemini and asked it
   to find gaps and contradictions. It found real bugs (see the next section).
1. **A written contract, then parallel agents.** The database schema and the
   queue functions were written and tested first. A short specification then
   fixed the interfaces, and separate agents built the API, the workers, the
   load tooling, and the documents at the same time, each owning its own
   files.
1. **Verification.** The pieces were put together and run in Docker, the load
   tests were run, and a separate review agent read the code for correctness
   and security bugs. Its findings were fixed before anything else was added.
1. **Failure drills.** Stopping Debezium and killing a worker during a load
   run, then counting callbacks: none missing, none sent twice.

## Decisions I made

- A callback URL per request, not registered webhook endpoints.
- Raw SQL and SQL functions for the queue steps, not an ORM.
- Time-ordered IDs (UUIDv7), not a separate counter per caller.
- Shared state lives in Postgres or Redis, never in process memory.
- Timing details stay in logs, not in responses to callers.
- Every error uses RFC 9457, and the documents follow named standards.
- The Postgres queue is the default. The outbox with change data capture is
  built as an opt-in transport, so both can be measured side by side.

## Where the AI was wrong, and how it was caught

- **A retry schedule that never reached its deadline.** The first schedule
  (15 attempts, 15-minute cap) was described as lasting 24 hours. A script
  showed it ends within 1.28 hours. The schedule was redesigned and simulated.
- **Three correctness bugs in the plan, found by the second reviewer.** A
  shared signing secret that would have let one caller forge callbacks to
  another, authentication that would have stopped working when Redis was down,
  and a crash case that could leave a job stuck forever.
- **A throughput cap, found by the load test.** Both workers slept on a timer
  whenever all their slots were busy. The first spike test showed about 120
  jobs per second where the CPU allowed about three times that. The workers
  now wake when a slot frees.
- **Two serious bugs in the first working version, found by a review agent.**
  An unexpected error during a callback attempt was logged and dropped, so the
  callback was retried forever with nothing recorded. And one slow receiver
  could block callbacks to every other host. Both were confirmed by running
  them, then fixed, each with a test.
- **A heartbeat that didn't work.** Debezium's heartbeat setting alone didn't
  move the replication slot forward. Watching the slot showed it; the fix was
  an extra heartbeat query.
- **A made-up test value.** A draft of the specification contained an invented
  hash as the "known answer". It was replaced with the computed value before
  any agent used it.

## What I take from it

The AI tools were fast at producing code and good at listing options. They
were not reliable on numbers or on behavior under failure. Everything that
mattered was checked by running it: a script, a test, or a load test.
