# AI Usage

I built this project with an AI coding assistant, Claude Code. This file describes how it was used, how I kept control of the design, and how its output was checked.

## How I worked with it

- **I made every decision.** Before any concept, library or tool was adopted, the assistant had to present the options with pros, cons and a recommendation, and I chose. In several places I did not take its recommendation, or I chose between close alternatives:
  - ingest tracks `min_duration_s` (D9)
  - signal identity uses a 0.1 MHz frequency tolerance (D14)
  - no locking in ingest (D31)
  - all-or-nothing batch validation (D8)
  - region and instance size (D33, D34)

  All 43 decisions are recorded in [DECISIONS.md](DECISIONS.md) with the options that were rejected.
- **The AI wrote the code; I directed and reviewed it.** The assistant wrote most of the code, configuration and docs. Each part ended with a walkthrough (`docs/walkthrough/01–07`) written so that I can explain every line. Reading those, and asking follow-up questions, was how I reviewed the work.
- **Process rules I set:**
  - Git flow is `feature/*` → `dev` → `main` through PRs, with merge commits so history stays visible. The assistant started by committing to `main`, and I corrected it (D32).
  - Every decision is documented in depth.
- **Secrets stayed with me.**
  - I created the AWS account and ran `aws configure` myself.
  - I set the GitHub secrets with `gh secret set` myself.
  - I ran `terraform apply` myself, because it creates billable resources.
  - The assistant generated the SSH deploy key pair into a git-ignored folder. It never saw or handled cloud credentials.

## How the output was verified

AI output was not trusted until something independent confirmed it:

1. **Tests against real infrastructure.** Integration tests use testcontainers to start real Postgres and RabbitMQ, and drive both services over HTTP. They cover the full lifecycle in the brief: open, dedup, ack, auto-resolve, a burst that does not alert, a new alert after resolve, and redelivery idempotency. 44 tests in total.
2. **CI on every PR.** ruff lint, ruff format check and pytest must pass before merging.
3. **Running the real stack.** `docker compose up` locally, a simulator run, and the alert states checked by hand. Then the first real deploy to AWS, with the pipeline's smoke test against the public URL.
4. **Reading the walkthroughs.** Anything I could not explain was a signal to ask, or to simplify.

## Where the AI was wrong or needed correction (examples)

| What happened | How it was caught | Fix |
|---|---|---|
| Validation tests returned **500 instead of 422**. FastAPI resolves dependencies (the DB session) *before* it validates the request body, so the tests failed on a missing database | Unit tests | A stub session that only fails when used. Lesson: framework ordering assumptions need testing |
| PowerShell 5.1 `Set-Content -Encoding utf8` silently added a **byte-order mark** to `alembic.ini` and Python files, which can break parsers | Checking the files' bytes after writing | Stripped the BOMs and stopped using that cmdlet for writing files |
| The assistant committed early work **directly to `main`** | My review | The branching strategy was introduced and documented (D32) |
| The first CI run **failed**: `ruff format --check` also checks Python code blocks inside Markdown docs | CI | Fixed the formatting in the doc |
| The simulator's "harmless" background noise could produce -95 dBm in the GNSS band, **above that rule's -100 dBm threshold**, which would have caused false alerts | Reasoning about the threshold before running it | Narrowed the range, and added a test that noise never crosses any rule threshold |
| Deprecated `testcontainers` import paths, and a deprecated Starlette 422 constant | Deprecation warnings in the test output | Switched to the current APIs |
| The pipeline's reusable CI workflow used the same concurrency group (`ci-refs/heads/main`) as the push-triggered CI run, so CI **cancelled the deploy's test job** (the first deploy only succeeded because of timing) | A deploy run showing "cancelled" | The group now includes `github.workflow`, which is the caller's name when the workflow is reused |
| **Nginx resolved upstream hostnames only at startup.** A redeploy recreated both services with swapped IPs, so ingest URLs were served by the alert service. `/health` still passed, because both services answer it | **The smoke test** (`/api/v1/rules` returned 404) | `resolver 127.0.0.11` plus variables in `proxy_pass`, so names are re-resolved per request. The deploy also recreates Nginx, because compose ignores changes to bind-mounted files. Verified locally by force-recreating the containers |
| Shell commands given to me for setting secrets used bash `<` redirection, which does not work in PowerShell, and relative paths that were wrong for my current directory | My terminal output | PowerShell `Get-Content -Raw ... \|` pipe with absolute paths |

## Where the AI helped most

- Turning the brief into a list of concrete design decisions with real trade-offs, such as the dual-write problem leading to the transactional outbox, at-least-once delivery requiring idempotent consumers, and event time versus processing time.
- Boilerplate-heavy parts: Alembic setup, Dockerfile, compose file, Terraform, cloud-init and the GitHub Actions workflows.
- Writing tests that pin down the brief's behaviour, and the explanatory documentation.

## What I would not delegate without review

Security boundaries (credentials, network exposure, DB roles), anything that costs money or is hard to reverse (`terraform apply`, deploys), and the concurrency reasoning (locking, sweeper versus consumer races). For those I read the reasoning in DECISIONS.md and the walkthroughs, not just the code.

## My own notes

<!-- Add your own observations here: what surprised you, what you'd do differently, time spent. -->
