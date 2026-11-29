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
  description = "WireGuard in, anything out"
  vpc_id      = data.aws_vpc.default.id

  ingress {
    description = "WireGuard"
    protocol    = "udp"
    from_port   = var.wg_port
    to_port     = var.wg_port
    cidr_blocks = var.client_cidrs
  }
  egress {
    description = "guest traffic and the instance updates"
    protocol    = "-1"
    from_port   = 0
    to_port     = 0
    cidr_blocks = ["0.0.0.0/0"]
  }
  lifecycle {
    create_before_destroy = true
  }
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
