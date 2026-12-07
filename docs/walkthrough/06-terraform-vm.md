# Walkthrough 06: The VM as code (Terraform + cloud-init)

## Files (`infra/terraform/`)
`versions.tf` (provider), `variables.tf`, `main.tf` (AMI lookup, key pair, security group, instance, Elastic IP), `outputs.tf`, `cloud-init.yaml` (first-boot setup), `terraform.tfvars.example`.

## What cloud-init does on first boot
1. Installs Docker + compose plugin, unattended security upgrades.
2. `daemon.json` caps every container log at 10 MB x 3; journald capped at 100 MB.
3. Creates a 2 GB swap file (the VM has 1 GB RAM).
4. Installs `rf.service` (systemd) so the stack starts on boot; containers also have `restart: unless-stopped`.
5. Creates `/opt/rf` for the deploy job; disables SSH password login and root login.

## Why these choices
- **Security group** exposes only 22 (key auth) and 80. DB, broker and services have no host port.
- **IMDSv2 required**, encrypted root disk, least-open network.
- **Elastic IP** keeps `VM_HOST` stable if the instance is replaced.
- **AMI data source** always finds the current Ubuntu 24.04 image, no hard-coded ID.
- **Immutable**: a change to cloud-init replaces the instance; there is no manual patching.

## Run it (you, because it uses your AWS account and costs money)
```powershell
cd infra/terraform
terraform init
terraform apply          # review the plan, type yes
terraform output public_ip
```
Then set GitHub secrets: `VM_HOST` = that IP, `VM_USER` = `ubuntu`, `SSH_PRIVATE_KEY` = contents of `infra/.keys/id_deploy` (git-ignored).
Tear down with `terraform destroy` to stop charges.

## Interview Q&A
- **Why Terraform + cloud-init, not Ansible?** Declarative, reviewable plan, no config management agent; one VM does not justify Ansible (D6).
- **How do you update the VM?** Change code, apply: it is replaced. Application updates go through the pipeline, not the VM.
- **What is not production-grade?** Open SSH, default VPC, local state, single AZ/instance, no backups.
- **Why swap?** Postgres + RabbitMQ + 2 Python services on 1 GB can spike; swap trades speed for not being OOM-killed.
