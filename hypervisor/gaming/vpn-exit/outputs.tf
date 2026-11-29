output "endpoint" {
  description = "The tunnel's endpoint, for client-conf.sh."
  value       = "${aws_eip.exit.public_ip}:${var.wg_port}"
}

output "instance_id" {
  value = aws_instance.exit.id
}

output "server_public_key_command" {
  description = "Prints the server's WireGuard public key (not a secret) once the first boot has finished, a minute or two after apply."
  value       = "aws ec2 get-console-output --region ${var.region} --instance-id ${aws_instance.exit.id} --latest --output text | grep -o 'WG_EXIT_PUBLIC_KEY=.*' | tail -1"
}

output "allow_settings" {
  description = "For client-conf.sh allow: where gaming-vpn-allow finds the WireGuard rule."
  value       = "region=${var.region} group_id=${aws_security_group.exit.id} rule_id=${aws_vpc_security_group_ingress_rule.wg.security_group_rule_id} port=${var.wg_port}"
}

output "allow_user" {
  description = "IAM user whose access key gaming-vpn-allow uses (aws iam create-access-key --user-name ...)."
  value       = aws_iam_user.allow.name
}
