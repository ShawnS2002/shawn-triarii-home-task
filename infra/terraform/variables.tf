variable "region" {
  description = "AWS region (D33)"
  type        = string
  default     = "eu-central-1"
}

variable "instance_type" {
  description = "EC2 size (D34)"
  type        = string
  default     = "t3.micro"
}

variable "ssh_public_key" {
  description = "Public half of the CI deploy key (the private half goes into the SSH_PRIVATE_KEY secret)"
  type        = string
}

variable "ssh_allowed_cidrs" {
  description = "Who may reach port 22. GitHub-hosted runners have no fixed IPs, so CI deploys need 0.0.0.0/0; key-only auth, no passwords. Narrow it if you deploy from a fixed network."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "http_allowed_cidrs" {
  description = "Who may reach the API on port 80"
  type        = list(string)
  default     = ["0.0.0.0/0"]
}
