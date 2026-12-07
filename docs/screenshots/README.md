# Screenshots

Suggested set (save as PNG in this folder):

1. `ci-pr-checks.png`: a PR with the green `test` check
2. `deploy-run.png`: the Deploy workflow run (test → build → deploy → smoke test all green)
3. `ghcr-packages.png`: the rf-ingest / rf-alerts images in GHCR tagged with the SHA
4. `swagger.png`: `http://<vm-ip>/docs`
5. `simulator-run.png`: the simulator output in the terminal
6. `alerts-api.png`: `GET /api/v1/alerts` showing OPEN and auto-RESOLVED alerts
7. `health-metrics.png`: `/ingest/health`, `/alerts/health` and part of `/alerts/metrics`
8. `vm-compose-ps.png`: `docker compose ps` on the VM (all healthy)
9. `terraform-apply.png`: `terraform apply` output
