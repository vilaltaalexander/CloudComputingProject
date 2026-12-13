# CloudJanitor

CloudJanitor is a serverless service that scans an AWS account for unnecessary resources, estimates what each one costs per month, and emails a report. From the report you can approve cleanup of everything, or of one resource type at a time, through a signed confirmation link.

It was built for CS 446 (Cloud Computing). The accompanying report covers the design, the experiment and its results.

**Author:** Alexander Vilalta  

## What it finds

| Resource | Flagged when |
|---|---|
| Unattached EBS volumes | State is `available` and older than `min_age_days` |
| Unassociated Elastic IPs | Not attached to an instance or network interface |
| Old EBS snapshots | Older than `snapshot_age_days` and not used by any AMI (AWS Backup/DLM-managed snapshots are skipped) |
| Idle NAT gateways | Zero traffic in CloudWatch for `nat_idle_days` (7 to 455 days) |

Anything tagged `CloudJanitor=ignore` is never flagged or deleted.

## How it works

```mermaid
flowchart LR
    EB[EventBridge<br/>weekly schedule] --> SC[Scanner Lambda<br/>read-only role]
    SC -->|Describe*, metrics| AWS[(Your AWS account)]
    SC -->|report JSON| S3[(S3 reports bucket)]
    SC -->|HTML email| SES[SES]
    SC -->|scan summary| SNS[SNS topic]
    SES --> U[You]
    U -->|click signed link| CL[Cleanup Lambda<br/>Function URL<br/>delete-capable role]
    CL -->|load report, write results| S3
    CL -->|re-check, then delete| AWS
    CL -->|results| SNS
```

1. **EventBridge** triggers the scanner on a schedule (default: Mondays 15:00 UTC).
2. The **scanner** finds waste, saves a JSON report to **S3**, and sends an **SES** email with one cleanup link per resource type plus one for everything. It also publishes a summary to **SNS**.
3. Each link opens the **cleanup Lambda** (a Lambda Function URL). A `GET` only shows a confirmation page listing what would be deleted.
4. Pressing the button on that page sends a `POST`, which re-checks every resource and then deletes it. Results are saved to S3 and sent via SNS.

### Safety design

- **Deletion needs a POST.** Email security tools prefetch links, so a link that deleted on `GET` would delete resources unprompted.
- **Links are signed and expire.** Each link carries an HMAC (SHA-256) of the report ID, scope and expiry. The key is a random value stored in SSM Parameter Store as a SecureString. Links expire after 7 days by default.
- **Two separate IAM roles.** The scanner is read-only. Only the cleanup role can delete, and both roles are limited to the regions you scan.
- **Everything is re-checked at delete time.** A volume must still be unattached, an Elastic IP still unassociated, a snapshot still not used by an AMI, and a NAT gateway still idle.
- **Safety snapshots.** By default a snapshot is taken of each volume right before it is deleted (`snapshot_before_volume_delete`).

## Repository layout

```
.
├── main.tf  variables.tf  outputs.tf  versions.tf   Terraform for all AWS resources
├── lambda/
│   ├── scanner.py     finds waste, writes the report, sends the email
│   ├── cleanup.py     confirmation page and deletion
│   └── common.py      link signing, pricing, NAT idle check, shared helpers
├── benchmark/
│   ├── benchmark.py   runs the Lambda memory experiment
│   └── analyze.py     computes p50/p95, bootstrap CI, and the figures
├── data/runs.csv      raw experiment data
├── figures/           plots used in the report
└── README.md
```

## Prerequisites

- An AWS account and the AWS CLI configured (`aws sts get-caller-identity` should work)
- Terraform 1.5 or newer (AWS provider ~> 6.0)
- Python 3.11+ with `boto3`, `pandas`, `numpy` and `matplotlib` (only needed for the benchmark)
- An email address you can read. SES starts in sandbox mode, which only sends to verified addresses.

## Deploy

```bash
terraform init
terraform apply -var recipient_email=you@example.com
```

For a quick first test, also pass `-var min_age_days=0 -var snapshot_age_days=0` so brand-new resources are flagged (the defaults are `min_age_days=0` and `snapshot_age_days=180`; use `min_age_days=7` or more in real use).

After applying:

1. Click the **SES verification email** (subject: "Amazon Web Services – Email Address Verification Request"). Nothing is delivered until you do.
2. Click the **SNS subscription confirmation** email.

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `recipient_email` | required | Who receives the report |
| `sender_email` | recipient | SES "From" address |
| `aws_region` | `us-east-1` | Where CloudJanitor is deployed (also the SES region) |
| `scan_regions` | `[]` (= `aws_region`) | Regions to scan |
| `schedule_expression` | `cron(0 15 ? * MON *)` | EventBridge schedule |
| `min_age_days` | `0` | Ignore volumes younger than this |
| `snapshot_age_days` | `180` | Snapshots older than this are flagged |
| `nat_idle_days` | `30` | NAT idle window (7 to 455) |
| `link_ttl_hours` | `168` | How long email links stay valid |
| `report_retention_days` | `90` | S3 report expiry |
| `snapshot_before_volume_delete` | `true` | Back up a volume before deleting it |
| `create_ses_identities` | `true` | Start SES verification for sender and recipient |

## Try it

```bash
# Manually created junk for it to find and clean
aws ec2 create-volume --availability-zone us-east-1a --size 1 --volume-type gp3
aws ec2 allocate-address

# Run the scan that will send the email
aws lambda invoke --region us-east-1 --function-name cloudjanitor-scanner \
  --cli-binary-format raw-in-base64-out --payload '{}' out.json
cat out.json
```

1. Open the email with the subject `CloudJanitor: N items, ~$X/month` (check spam if it is missing).
2. Click a "review & clean up" link. A confirmation page lists the resources. Nothing is deleted yet.
3. Press **Yes, delete these**. When the request finishes you get a results page, plus an SNS email with the same summary.
4. Confirm in the EC2 console that the volume and address are gone (and that a safety snapshot exists).

> The scan email lists **everything** it finds in the account. Use the `CloudJanitor=ignore` tag on anything you want to keep before clicking a link.

## Benchmark experiment

The experiment tests whether raising the scanner Lambda's memory from 256 MB to 1024 MB reduces the median warm scan time by at least 30%. The workload is 200 unattached 1 GiB gp3 volumes plus 20 snapshots (220 findings per scan), with 20 warm runs per memory setting (256, 512, 1024 MB), arm order shuffled across 4 rounds.

**Result:** the median fell by 50.5% (95% bootstrap CI 48.4 to 54.2%), so the hypothesis is supported. 1024 MB is about twice as fast and about twice the compute cost per scan. See the report for the full analysis, limits and threats to validity.

| Arm | p50 (ms) | p95 (ms) |
|---|---|---|
| 256 MB | 735.17 | 834.33 |
| 512 MB | 479.69 | 629.95 |
| 1024 MB | 363.66 | 427.73 |

### Reproduce it

1. Deploy with `-var min_age_days=0 -var snapshot_age_days=0`.
2. Create the workload (tag everything so teardown is easy):

   ```bash
   mkdir -p data figures
   seq 1 200 | xargs -P 5 -I{} aws ec2 create-volume --availability-zone us-east-1a \
     --size 1 --volume-type gp3 \
     --tag-specifications 'ResourceType=volume,Tags=[{Key=Purpose,Value=cloudjanitor-benchmark}]' \
     --query VolumeId --output text > data/volume_ids.txt

   V=$(head -1 data/volume_ids.txt)
   for i in $(seq 1 20); do
     S=$(aws ec2 create-snapshot --volume-id $V --query SnapshotId --output text \
       --tag-specifications 'ResourceType=snapshot,Tags=[{Key=Purpose,Value=cloudjanitor-benchmark}]')
     aws ec2 wait snapshot-completed --snapshot-ids $S
   done
   ```

3. Check the finding count and set `EXPECTED_FINDINGS` in `benchmark/benchmark.py` to match:

   ```bash
   aws lambda invoke --region us-east-1 --function-name cloudjanitor-scanner \
     --cli-binary-format raw-in-base64-out --payload '{"benchmark": true}' out.json
   cat out.json   
   ```

4. Run the experiment and the analysis:

   ```bash
   python benchmark/benchmark.py    
   python benchmark/analyze.py      
   ```

`{"benchmark": true}` makes the scanner skip the S3 write, the email and the SNS publish, so only the scan itself is timed. The harness changes the function's memory setting outside Terraform, so the next `terraform apply` resets it to 256 MB.

## Tear down

Delete anything you created for testing, then destroy the stack:

```bash
# test volumes and snapshots (includes CloudJanitor safety snapshots)
aws ec2 describe-volumes --filters Name=tag:Purpose,Values=cloudjanitor-benchmark \
  --query 'Volumes[].VolumeId' --output text | xargs -n1 aws ec2 delete-volume --volume-id
aws ec2 describe-snapshots --owner-ids self --query 'Snapshots[].SnapshotId' --output text \
  | xargs -n1 aws ec2 delete-snapshot --snapshot-id

terraform destroy -var recipient_email=you@example.com
```

Then check the EC2 console for leftover volumes, snapshots, Elastic IPs and NAT gateways. Cost Explorer should show near-zero spend the next day.

## Cost

The service itself costs pennies per month: Lambda and EventBridge usage is inside the free tier for a weekly scan, SSM standard parameters are free, and S3, SES, SNS and logs are cents. The benchmark workload (200 test volumes) costs about $0.02 per hour while it exists.

## Known limitations

- **Cost figures are estimates.** Prices are hardcoded for us-east-1 on-demand. Other regions differ. Snapshot cost uses the full volume size, so it overstates incremental snapshots.
- **SES sandbox.** New AWS accounts can only send to verified addresses.
- **The Function URL is public.** Security rests on the HMAC-signed, expiring link. Anyone with an email link can open it until it expires, so treat the email like a credential.
- **NAT gateways younger than `nat_idle_days` are skipped**, so idle detection cannot be demonstrated on a brand-new gateway.
- **Deleting a NAT gateway leaves its Elastic IP allocated.** The next scan flags the EIP.
- **Safety snapshots become clutter.** They show up as "old snapshots" after `snapshot_age_days`.
- **The cleanup Lambda timeout is 120 seconds** (set in `main.tf`). Deleting hundreds of volumes at once can exceed it. Raise `timeout`, or use the per-type links. Re-clicking a link is safe, since finished resources are skipped.
- **Single account.** Multi-account scanning would need a role to assume in each account.
- **No undo.** After you confirm, only the volume safety snapshots can bring anything back.

## Troubleshooting

| Problem | Fix |
|---|---|
| `could not archive missing directory: ./lambda` | The Python files must be in a `lambda/` folder next to `main.tf` |
| No report email | Check spam. Confirm the SES address is "Verified" in the SES console. Check the scanner's CloudWatch log group |
| Link says "invalid or expired" | The link is older than `link_ttl_hours`, or was cut off when copied. Run a new scan |
| A resource shows `skipped` | The re-check found it changed since the scan (for example, now attached). This is the safety check working |
| `Forbidden` when opening a link | Check that both `aws_lambda_permission` resources for the Function URL were created |


