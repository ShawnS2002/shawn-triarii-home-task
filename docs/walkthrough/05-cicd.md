# Walkthrough 05: CI/CD (GitHub Actions)

## Flow
```
PR / push to dev,main --> ci.yml: ruff check, ruff format --check, pytest (unit + integration)
merge to main        --> deploy.yml: test -> build+push (GHCR, :SHA) -> deploy over SSH -> smoke test
```

## Secrets you must set (Settings -> Secrets and variables -> Actions)
`VM_HOST` (Elastic IP), `VM_USER` (`ubuntu`), `SSH_PRIVATE_KEY` (deploy key), `POSTGRES_PASSWORD`, `INGEST_DB_PASSWORD`, `ALERTS_DB_PASSWORD`, `RABBITMQ_PASSWORD`. Create a `production` environment (Settings -> Environments). Generate passwords with `openssl rand -hex 24`. Nothing secret is in the repo.

## Rollback (D21)
Roll forward: `git revert <bad-commit>` on a branch, PR to `dev`, then `dev` -> `main`. The pipeline rebuilds and redeploys the previous behaviour and the smoke test verifies it. Emergency alternative: re-run the Deploy workflow of the last good commit from the Actions tab (its SHA images still exist in GHCR) or, on the VM, `cd /opt/rf && IMAGE_TAG=<good-sha> docker compose up -d`. Note: database migrations are forward-only; keep them backward compatible (expand/contract).

## Interview Q&A
- **Why SHA tags?** Immutable and traceable; `latest` hides what runs.
- **Why does deploy depend on test?** `needs:` chains jobs; any failure stops the chain, so broken code is never built or shipped.
- **Why smoke test through the public URL?** It exercises Nginx routing and networking, which unit tests can't.
- **How are secrets handled?** GitHub Secrets -> `.env` on the VM (chmod 600); never in images or git. Weakness: plaintext on disk; next step SSM Parameter Store with an instance role.
- **Why `concurrency` without cancel?** Cancelling a deploy mid-way could leave a half-updated stack.
- **Why SSH?** D5: simplest, no agent on the VM; trade-off is port 22 open (restrict to known IPs where possible).
