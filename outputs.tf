output "cleanup_url" {
  value = aws_lambda_function_url.cleanup.function_url
}

output "reports_bucket" {
  value = aws_s3_bucket.reports.id
}

output "run_scan_now" {
  description = "Trigger a scan manually instead of waiting for the schedule."
  value       = "aws lambda invoke --region ${var.aws_region} --function-name ${aws_lambda_function.scanner.function_name} /dev/stdout"
}
