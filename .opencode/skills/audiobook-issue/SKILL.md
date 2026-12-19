---
name: audiobook-issue
description: Use when fixing issues, bugs, features, or tests in audiobook-pipeline-rev2
---

# Fix an issue in audiobook-pipeline-rev2

Read `AGENTS.md` before starting.

## Window

- Work in a git worktree on a new branch from `origin/main`:
  `git fetch origin && git worktree add .worktrees/<topic> -b <topic> origin/main`.
- Do not edit the shared primary checkout. Do not push to `main`.
- Do not merge a PR or close an issue. Use `Closes #N` only when Ty approved it.

## Understand and change

1. Read the issue and the relevant tests and code.
2. Follow `docs/explanation/PRINCIPLES.md` and the architecture doc for the area.
3. Make the smallest change that fixes the issue. Keep behavior in one place.
4. Add or update tests for the changed behavior.

## Test

Coordinator tests use a real Postgres and Redis. The `clean_db` fixture truncates
tables and flushes Redis, so never point `DATABASE_URL` or Redis at a live
deployment.

On the dev/test host, start isolated loopback services, then run the tests from
the worktree:

```bash
docker run -d --rm --name abtest-pg \
  -e POSTGRES_USER=audiobook -e POSTGRES_PASSWORD=test \
  -e POSTGRES_DB=audiobook_test -p 127.0.0.1:55432:5432 postgres:16
docker run -d --rm --name abtest-redis \
  -p 127.0.0.1:6379:6379 redis:7 --requirepass audiobook-test

export DATABASE_URL=postgresql://audiobook:test@127.0.0.1:55432/audiobook_test
export REDIS_PASSWORD=audiobook-test

python3 -m pytest coordinator/tests -q
```

Check that port 6379 is free before starting the test Redis. Run the other
relevant test directories for the change, and the whole suite before handing
off:

```bash
python3 -m pytest tests/ supervisor/tests cli/tests coordinator/tests \
  worker/prep/tests worker/tts/tests recipe/ -q
```

Remove the test containers when finished.

## Finish

- Commit on the branch, push it, and open a PR against `main`.
- Report the branch, commit, test command, and result.
- If the task asks to deploy, load the `audiobook-deploy` skill after the
  commit is pushed.
