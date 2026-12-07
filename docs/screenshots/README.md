# Screenshots

Evidence for the deliverables in the brief, taken against the live deployment at `http://52.29.21.5`.

## The VM

**01. EC2 instance.** `rf-alert-manager` is running in eu-central-1 as a t3.micro, with 3/3 status checks passed.

![EC2 instance](01-vm-aws-ec2.png)

**02. Infrastructure as code.** `terraform plan` against the live VM reports no changes, so the running environment matches `infra/terraform`.

![terraform plan](02-terraform-plan.png)

## The running containers

**03. `docker compose ps` on the VM.** All five containers are healthy. `ingest` and `alerts` run the GHCR images tagged with commit `94ad423…`, and only Nginx publishes a port to the host (80).

![docker compose ps](03-vm-compose-ps.png)

## A commit going through the pipeline to a live deployment

**04. Deploy workflow.** The merge of PR #17 into `main` (commit `94ad423`) runs test → build → deploy. The deploy job ends with a smoke test against the public URL. This is the same SHA the VM runs in screenshot 03.

![Deploy pipeline](04-deploy-pipeline.png)

**05. CI test job.** Lint (ruff) and the full test suite (unit and integration tests) pass before anything is built.

![CI test job](05-ci-test-job.png)

**06. Container registry.** Every merge to `main` pushes images to GHCR, tagged with the commit SHA (no `latest`). Older tags stay available for rollback.

![GHCR image versions](06-ghcr-image-versions.png)

## The simulator producing and resolving alerts

**07. Simulator run.** `rf-simulator --url http://52.29.21.5 --duration 80 --seed 42` runs every scenario (background noise, persistent emitter, short burst, disappearing emitter) with no failed requests.

![Simulator run](07-simulator-run.png)

**08. Alerts open.** During the run, the persistent ISM emitter opens a HIGH alert and the GNSS interference opens a CRITICAL one. The 4-second burst at 2450 MHz opens nothing, because it is shorter than `min_duration_s`.

![Alerts open](08-alerts-open.png)

**09. Alerts auto-resolved.** After the emitters stop, both alerts resolve on their own once `resolve_after_s` has passed (plus the allowed lateness, see D12).

![Alerts resolved](09-alerts-resolved.png)

## API and observability

**10. Swagger UI** at `/docs`.

![Swagger UI](10-swagger.png)

**11. Alert service health.** `/alerts/health` reports database and broker connectivity. It returns 503 if the database is unreachable.

![Alerts health](11-alerts-health.png)

**12. Prometheus metrics.** `/alerts/metrics` includes the custom counters, such as broker events consumed by outcome.

![Alerts metrics](12-alerts-metrics.png)

**13. Ingest service health.** `/ingest/health` also reports the transactional outbox backlog (0: every event has reached the broker).

![Ingest health and alerts metrics](13-ingest-health-and-alerts-metrics.png)

## Merge gate

**14. Pull request checks.** `main` and `dev` are branch-protected: the CI `test` check (lint and all tests) must pass before a PR can merge, with no bypass for admins. A failing test blocks the merge.

![PR with required check](14-pr-required-check.png)
