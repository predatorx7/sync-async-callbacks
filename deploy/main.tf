# One EC2 server that runs the whole Docker Compose stack behind Caddy.

locals {
  name         = "callbacks-demo"
  api_host     = "api.${var.domain}"
  grafana_host = "grafana.${var.domain}"

  # Docker CLI plugins that Amazon Linux 2023 doesn't package. The server
  # downloads these exact arm64 builds and checks them against the checksums.
  compose_version = "v5.8.1"
  compose_sha256  = "e169103deb35aa6633a78eca0a2a0658275d573dd689a33c839c71badfa00cce"
  buildx_version  = "v0.39.1"
  buildx_sha256   = "05c88e0f9152825e609a1cdb391faf14d5f94d23d071eaecb87bae69d98da8b8"
}

# --- Network: the default VPC, and a firewall that admits only HTTP and HTTPS.

# Default subnets exist only in the default VPC, so this finds the default VPC
# without a separate lookup. The server goes into the first one.
data "aws_subnets" "default" {
  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

data "aws_subnet" "app" {
  id = sort(data.aws_subnets.default.ids)[0]
}

resource "aws_security_group" "app" {
  name_prefix = "${local.name}-"
  description = "HTTP and HTTPS in, everything out. No SSH: use Session Manager."
  vpc_id      = data.aws_subnet.app.vpc_id

  lifecycle {
    create_before_destroy = true
  }
}

# Port 80 stays open because Let's Encrypt can validate over it, and because
# Caddy redirects HTTP to HTTPS.
resource "aws_vpc_security_group_ingress_rule" "web" {
  for_each = { http = 80, https = 443 }

  security_group_id = aws_security_group.app.id
  description       = each.key
  ip_protocol       = "tcp"
  from_port         = each.value
  to_port           = each.value
  cidr_ipv4         = "0.0.0.0/0"
}

# Outbound is open: the delivery worker sends callbacks to any public host.
resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.app.id
  description       = "all outbound"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# --- Shell access: Session Manager through an instance profile, not SSH.

resource "aws_iam_role" "app" {
  name_prefix = "${local.name}-"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "ec2.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "ssm" {
  role       = aws_iam_role.app.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "app" {
  name_prefix = "${local.name}-"
  role        = aws_iam_role.app.name
}

# --- The server.

data "aws_ssm_parameter" "al2023_arm64" {
  count = var.ami_id == null ? 1 : 0
  name  = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_instance" "app" {
  ami                    = coalesce(var.ami_id, one(data.aws_ssm_parameter.al2023_arm64[*].value))
  instance_type          = var.instance_type
  subnet_id              = data.aws_subnet.app.id
  vpc_security_group_ids = [aws_security_group.app.id]
  iam_instance_profile   = aws_iam_instance_profile.app.name

  # The script runs once, on the first boot. A change to it (a new git_ref,
  # domain, or secret) replaces the server, and the data on it is lost. To
  # update the code in place instead, see the README.
  user_data_replace_on_change = true
  user_data = templatefile("${path.module}/user-data.sh.tftpl", {
    repo_url               = var.repo_url
    git_ref                = var.git_ref
    api_host               = local.api_host
    grafana_host           = local.grafana_host
    compose_version        = local.compose_version
    compose_sha256         = local.compose_sha256
    buildx_version         = local.buildx_version
    buildx_sha256          = local.buildx_sha256
    seed_api_keys          = local.seed_api_keys
    input_hmac_key         = random_password.input_hmac_key.result
    postgres_password      = random_password.postgres.result
    grafana_admin_password = random_password.grafana_admin.result
  })

  # IMDSv2 only. With a hop limit of 1, containers can't reach the metadata
  # service, so they can't read the instance role's credentials.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = var.root_volume_gb
    encrypted   = true
  }

  tags = {
    Name = local.name
  }

  lifecycle {
    # The SSM parameter moves to a newer AMI every few weeks. Without this, a
    # later apply would replace the server only because a new AMI came out.
    ignore_changes = [ami]
  }
}

# A fixed public address, so the DNS records stay valid if the server is
# stopped, started, or replaced.
resource "aws_eip" "app" {
  domain = "vpc"

  tags = {
    Name = local.name
  }
}

resource "aws_eip_association" "app" {
  allocation_id = aws_eip.app.id
  instance_id   = aws_instance.app.id
}
