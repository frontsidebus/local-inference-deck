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
