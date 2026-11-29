# The gaming VM's VPN exit: one small instance that does nothing but WireGuard and NAT.
# No SSH, no key pair, no IAM role, one open UDP port. To change it, change this and apply: the instance
# is replaced, and the Elastic IP (the tunnel's endpoint) stays.

data "aws_vpc" "default" {
  default = true
}

data "aws_ec2_instance_type_offerings" "here" {
  location_type = "availability-zone"
  filter {
    name   = "instance-type"
    values = [var.instance_type]
  }
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
  filter {
    name   = "default-for-az"
    values = ["true"]
  }
  filter {
    name   = "availability-zone"
    values = data.aws_ec2_instance_type_offerings.here.locations
  }
}

data "aws_ssm_parameter" "ubuntu" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"
}

resource "aws_security_group" "exit" {
  name_prefix = "${var.name}-"
  description = "WireGuard in from the allowed client only, anything out"
  vpc_id      = data.aws_vpc.default.id

  lifecycle {
    create_before_destroy = true
  }
}

# The one way in. Terraform creates this rule closed (var.client_cidr) and then leaves its address alone:
# gaming-vpn-allow on the hypervisor sets it to the hypervisor's current public address while the tunnel
# is up, and back to the closed placeholder when it goes down.
resource "aws_vpc_security_group_ingress_rule" "wg" {
  security_group_id = aws_security_group.exit.id
  description       = "WireGuard (address set by gaming-vpn-allow)"
  ip_protocol       = "udp"
  from_port         = var.wg_port
  to_port           = var.wg_port
  cidr_ipv4         = var.client_cidr
  lifecycle {
    ignore_changes = [cidr_ipv4, description]
  }
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.exit.id
  description       = "guest traffic and the instance updates"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# The hypervisor's credential for that: it may modify this one rule of this one group, nothing else.
# Its access key is made outside Terraform (README, Deploy), so no secret is in the state.
data "aws_caller_identity" "current" {}

resource "aws_iam_user" "allow" {
  name = "${var.name}-allow"
}

resource "aws_iam_user_policy" "allow" {
  name = "modify-wg-rule"
  user = aws_iam_user.allow.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = "ec2:ModifySecurityGroupRules"
      Resource = [
        "arn:aws:ec2:${var.region}:${data.aws_caller_identity.current.account_id}:security-group/${aws_security_group.exit.id}",
        "arn:aws:ec2:${var.region}:${data.aws_caller_identity.current.account_id}:security-group-rule/${aws_vpc_security_group_ingress_rule.wg.security_group_rule_id}",
      ]
    }]
  })
}

resource "aws_instance" "exit" {
  ami                         = nonsensitive(data.aws_ssm_parameter.ubuntu.value)
  instance_type               = var.instance_type
  subnet_id                   = sort(data.aws_subnets.default.ids)[0]
  vpc_security_group_ids      = [aws_security_group.exit.id]
  associate_public_ip_address = true
  # A new peer key or port means a new instance (and a new server key: run client-conf.sh again).
  user_data_replace_on_change = true
  user_data = templatefile("${path.module}/user-data.sh.tftpl", {
    client_public_key = var.client_public_key
    wg_port           = var.wg_port
    reboot_time       = var.reboot_time
  })

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }
  credit_specification {
    cpu_credits = "standard" # never bill for burst credits
  }
  root_block_device {
    volume_type = "gp3"
    volume_size = 8
    encrypted   = true
  }
  lifecycle {
    # A newer Ubuntu image must not replace the instance by itself: unattended-upgrades keeps it patched.
    ignore_changes = [ami]
  }
}

resource "aws_eip" "exit" {
  domain = "vpc"
}

resource "aws_eip_association" "exit" {
  allocation_id = aws_eip.exit.id
  instance_id   = aws_instance.exit.id
}
