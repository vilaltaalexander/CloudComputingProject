variable "aws_region" {
  description = "Region where CloudJanitor itself is deployed (also the SES region)."
  type        = string
  default     = "us-east-1"
}

variable "recipient_email" {
  description = "Email address that receives the report."
  type        = string
}

variable "sender_email" {
  description = "SES 'From' address. Defaults to recipient_email (fine for SES sandbox)."
  type        = string
  default     = null
}

variable "scan_regions" {
  description = "Regions to scan. Empty list = just aws_region."
  type        = list(string)
  default     = []
}

variable "schedule_expression" {
  description = "EventBridge schedule for the scan."
  type        = string
  default     = "cron(0 15 ? * MON *)"
}

variable "min_age_days" {
  description = "Ignore volumes/EIPs-style resources younger than this. 0 so your first test finds a brand-new volume; use 7+ in real life."
  type        = number
  default     = 0
}

variable "snapshot_age_days" {
  description = "Snapshots older than this (and not used by an AMI) are flagged."
  type        = number
  default     = 180
}

variable "nat_idle_days" {
  description = "A NAT gateway with zero traffic over this many days is flagged. CloudWatch hourly data lives 455 days."
  type        = number
  default     = 30

  validation {
    condition     = var.nat_idle_days >= 7 && var.nat_idle_days <= 455
    error_message = "nat_idle_days must be between 7 and 455 (CloudWatch's 15-month retention)."
  }
}

variable "link_ttl_hours" {
  description = "How long the cleanup links in the email stay valid."
  type        = number
  default     = 168
}

variable "report_retention_days" {
  description = "How long reports/results are kept in S3."
  type        = number
  default     = 90
}

variable "snapshot_before_volume_delete" {
  description = "Take a snapshot of an EBS volume right before deleting it (safety net, but it costs money later)."
  type        = bool
  default     = true
}

variable "create_ses_identities" {
  description = "Have Terraform start SES email verification for sender/recipient (needed in the SES sandbox)."
  type        = bool
  default     = true
}

variable "name_prefix" {
  type    = string
  default = "cloudjanitor"
}
