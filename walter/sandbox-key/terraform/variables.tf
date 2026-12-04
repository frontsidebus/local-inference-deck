variable "region" {
  description = "AWS region of the secret and the kill switch. Must equal SANDBOX_KEY_REGION in site.env."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Name prefix of the IAM user and roles, and the purpose tag."
  type        = string
  default     = "spark-sandbox-key"
}

variable "secret_name" {
  description = "Name of the Secrets Manager secret that holds the lab-sandbox key. Must equal SANDBOX_KEY_SECRET in site.env."
  type        = string
  default     = "spark/lab-sandbox-key"
}

variable "flag_name" {
  description = "Name of the SSM parameter that is the kill switch. Must equal SANDBOX_KEY_FLAG in site.env."
  type        = string
  default     = "/spark/lab-sandbox/enabled"
  validation {
    condition     = startswith(var.flag_name, "/")
    error_message = "An SSM parameter name with a path starts with a slash."
  }
}

variable "reader_principals" {
  description = "IAM principals (ARNs) that may assume the reader role, with MFA. Empty means the account itself, so any identity in the account that is allowed sts:AssumeRole and has signed in with MFA. Name the operator's IAM user to narrow it."
  type        = list(string)
  default     = []
}

variable "mfa_max_age_seconds" {
  description = "How old the MFA sign-in may be when the reader role is assumed."
  type        = number
  default     = 3600
}

variable "recovery_window_days" {
  description = "Days a deleted secret can still be restored (0 deletes at once, else 7 to 30)."
  type        = number
  default     = 7
}
