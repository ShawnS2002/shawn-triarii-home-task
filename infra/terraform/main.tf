# Ubuntu 24.04 LTS, newest official Canonical image (owner 099720109477), looked up at plan time.
data "aws_ami" "ubuntu" {
  most_recent = true
  owners      = ["099720109477"]
  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]
  }
}

# Use the account's default VPC to keep the example small (a real setup would own its VPC).
data "aws_vpc" "default" {
  default = true
}

resource "aws_key_pair" "deploy" {
  key_name   = "rf-alert-manager-deploy"
  public_key = var.ssh_public_key
}

# Minimal exposure (brief: "exposes minimal ports"): SSH for deploys and HTTP for the API.
# Postgres, RabbitMQ and the services are never published to the host (see docker-compose.yml).
resource "aws_security_group" "vm" {
  name        = "rf-alert-manager"
  description = "SSH (deploy) and HTTP (API) only"
  vpc_id      = data.aws_vpc.default.id

  ingress {
    description = "SSH (key auth only)"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = var.ssh_allowed_cidrs
  }
  ingress {
    description = "HTTP (Nginx)"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = var.http_allowed_cidrs
  }
  egress {
    description = "All outbound (image pulls, apt)"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_instance" "vm" {
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.instance_type
  key_name               = aws_key_pair.deploy.key_name
  vpc_security_group_ids = [aws_security_group.vm.id]
  user_data              = file("${path.module}/cloud-init.yaml")
  # Changing cloud-init replaces the VM: immutable infrastructure (D6), no config drift.
  user_data_replace_on_change = true

  root_block_device {
    volume_type = "gp3"
    volume_size = 20
    encrypted   = true
  }

  metadata_options {
    http_tokens = "required" # IMDSv2 only (blocks SSRF-style credential theft)
  }

  tags = { Name = "rf-alert-manager" }
}

# Stable public address that survives instance replacement.
resource "aws_eip" "vm" {
  instance = aws_instance.vm.id
  domain   = "vpc"
}
