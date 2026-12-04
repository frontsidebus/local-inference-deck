output "secret_name" {
  description = "SANDBOX_KEY_SECRET in site.env, and SPARK_KEY_SECRET_ID for the eval harness."
  value       = aws_secretsmanager_secret.key.name
}

output "flag_name" {
  description = "SANDBOX_KEY_FLAG in site.env. The kill switch."
  value       = aws_ssm_parameter.enabled.name
}

output "walter_user" {
  description = "The IAM user whose access key goes to Walter (README.md: made with the CLI, never by Terraform)."
  value       = aws_iam_user.walter.name
}

output "writer_role_arn" {
  description = "SANDBOX_KEY_ROLE_ARN in /etc/spark-sandbox-key/aws.env on Walter."
  value       = aws_iam_role.writer.arn
}

output "reader_role_arn" {
  description = "role_arn of the eval harness's AWS profile (with mfa_serial)."
  value       = aws_iam_role.reader.arn
}

output "kill_command" {
  description = "Disables the key within about a minute. Any value but \"true\" does."
  value       = "aws ssm put-parameter --region ${var.region} --name ${aws_ssm_parameter.enabled.name} --type String --overwrite --value false"
}
