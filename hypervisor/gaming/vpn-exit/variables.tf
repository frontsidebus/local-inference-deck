variable "region" {
  description = "AWS region of the exit. Game servers see an address in this region, and latency follows it: pick one near you."
  type        = string
}

variable "client_public_key" {
  description = "WireGuard public key of the hypervisor's end (client-conf.sh key prints it). Not a secret."
  type        = string
  validation {
    condition     = can(regex("^[A-Za-z0-9+/]{43}=$", var.client_public_key))
    error_message = "Not a WireGuard public key (44 base64 characters)."
  }
}

variable "client_cidr" {
  description = "The WireGuard rule's first address only. The default is a documentation address nobody has, so the port starts closed; gaming-vpn-allow on the hypervisor then owns the rule (its current public address while the tunnel is up, closed otherwise) and Terraform ignores later changes. Without gaming-vpn-allow, set 0.0.0.0/0 here before the first apply."
  type        = string
  default     = "192.0.2.1/32"
}

variable "name" {
  description = "Name tag and name prefix of the resources."
  type        = string
  default     = "wg-exit"
}

variable "instance_type" {
  description = "arm64 instance type. Its baseline bandwidth caps long downloads through the tunnel (t4g.nano 32, t4g.micro 64, t4g.small 128 Mbit/s)."
  type        = string
  default     = "t4g.small"
}

variable "wg_port" {
  description = "UDP port WireGuard listens on."
  type        = number
  default     = 51820
}

variable "reboot_time" {
  description = "When the instance may reboot itself after a kernel update (UTC, HH:MM). A reboot drops the tunnel for about a minute."
  type        = string
  default     = "11:00"
  validation {
    condition     = can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]$", var.reboot_time))
    error_message = "Use HH:MM (24 h, UTC)."
  }
}
