import html
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone

import boto3
import common as c

log = logging.getLogger()
log.setLevel(logging.INFO)

REGIONS = [r for r in os.environ["SCAN_REGIONS"].split(",") if r]
MIN_AGE = int(os.environ["MIN_AGE_DAYS"])
SNAP_AGE = int(os.environ["SNAPSHOT_AGE_DAYS"])
NAT_DAYS = int(os.environ["NAT_IDLE_DAYS"])
TTL_H = int(os.environ["LINK_TTL_HOURS"])

s3, ses, sns = boto3.client("s3"), boto3.client("ses"), boto3.client("sns")


def age_days(ts):
    return (datetime.now(timezone.utc) - ts).days


def scan_volumes(ec2, region):
    out = []
    for page in ec2.get_paginator("describe_volumes").paginate(
            Filters=[{"Name": "status", "Values": ["available"]}]):
        for v in page["Volumes"]:
            if c.is_ignored(v.get("Tags")) or age_days(v["CreateTime"]) < MIN_AGE:
                continue
            out.append({"category": "ebs_volume", "id": v["VolumeId"], "region": region,
                        "summary": f'{v["Size"]} GiB {v["VolumeType"]}, created {v["CreateTime"]:%Y-%m-%d} {c.name_of(v.get("Tags"))}'.strip(),
                        "monthly_cost": c.volume_cost(v)})
    return out


def scan_eips(ec2, region):
    out = []
    for a in ec2.describe_addresses()["Addresses"]:
        if a.get("AssociationId") or a.get("NetworkInterfaceId") or "AllocationId" not in a:
            continue
        if c.is_ignored(a.get("Tags")):
            continue
        out.append({"category": "elastic_ip", "id": a["AllocationId"], "region": region,
                    "summary": f'{a.get("PublicIp")} not associated with anything',
                    "monthly_cost": c.EIP_COST})
    return out


def scan_snapshots(ec2, region):
    out, in_use = [], c.ami_snapshot_ids(ec2)
    for page in ec2.get_paginator("describe_snapshots").paginate(OwnerIds=["self"]):
        for s in page["Snapshots"]:
            if age_days(s["StartTime"]) < SNAP_AGE or s["SnapshotId"] in in_use:
                continue
            tags = s.get("Tags", [])
            if c.is_ignored(tags) or any(t["Key"].startswith("aws:") for t in tags) \
                    or "AWS Backup" in s.get("Description", ""):
                continue
            out.append({"category": "snapshot", "id": s["SnapshotId"], "region": region,
                        "summary": f'{s["VolumeSize"]} GiB, taken {s["StartTime"]:%Y-%m-%d}, no AMI references it',
                        "monthly_cost": c.snapshot_cost(s)})
    return out


def scan_nats(ec2, cw, region):
    out = []
    for page in ec2.get_paginator("describe_nat_gateways").paginate(
            Filter=[{"Name": "state", "Values": ["available"]}]):
        for n in page["NatGateways"]:
            if c.is_ignored(n.get("Tags")):
                continue
            if age_days(n["CreateTime"]) < NAT_DAYS:
                continue
            idle, _ = c.nat_idle(cw, n["NatGatewayId"], NAT_DAYS)
            if idle:
                out.append({"category": "nat_gateway", "id": n["NatGatewayId"], "region": region,
                            "summary": f'{n.get("VpcId")}: zero traffic in last {NAT_DAYS} days',
                            "monthly_cost": c.NAT_COST})
    return out


def build_email(report_id, findings, errors):
    exp = int(time.time()) + TTL_H * 3600
    base = os.environ["CLEANUP_URL"]

    def link(scope):
        return f'{base}?r={report_id}&s={scope}&e={exp}&sig={c.sign(report_id, scope, exp)}'

    total = sum(f["monthly_cost"] for f in findings)
    h = [f"<h2>CloudJanitor report</h2><p>Found <b>{len(findings)}</b> items costing about "
         f"<b>${total:,.2f}/month</b> (estimate).</p>"]
    if findings:
        h.append(f'<p><a href="{link("all")}"><b>Review &amp; clean up EVERYTHING</b></a></p>')
    for cat, title in c.CATEGORIES.items():
        items = [f for f in findings if f["category"] == cat]
        if not items:
            continue
        sub = sum(i["monthly_cost"] for i in items)
        h.append(f'<h3>{title} - ${sub:,.2f}/mo (<a href="{link(cat)}">review &amp; clean up these</a>)</h3><ul>')
        for i in items:
            h.append(f'<li><code>{html.escape(i["id"])}</code> [{i["region"]}] '
                     f'{html.escape(i["summary"])} - ${i["monthly_cost"]:,.2f}/mo</li>')
        h.append("</ul>")
    if errors:
        h.append("<h3>Scan problems</h3><ul>" + "".join(f"<li>{html.escape(e)}</li>" for e in errors) + "</ul>")
    h.append(f'<p style="color:#666">Links open a confirmation page; nothing is deleted until you press the button there. '
             f'Links expire in {TTL_H} hours. Costs are estimates. Tag a resource <code>CloudJanitor=ignore</code> to exclude it.</p>')
    return total, "".join(h)


def handler(event, context):
    t0 = time.perf_counter() 
    findings, errors = [], []
    for region in REGIONS:
        ec2 = boto3.client("ec2", region_name=region)
        cw = boto3.client("cloudwatch", region_name=region)
        for name, fn in [("volumes", lambda: scan_volumes(ec2, region)),
                         ("elastic IPs", lambda: scan_eips(ec2, region)),
                         ("snapshots", lambda: scan_snapshots(ec2, region)),
                         ("NAT gateways", lambda: scan_nats(ec2, cw, region))]:
            try:
                findings += fn()
            except Exception as e:  
                log.exception("scan failed: %s %s", region, name)
                errors.append(f"{region}/{name}: {e}")

    if isinstance(event, dict) and event.get("benchmark"):
        return {"scan_seconds": round(time.perf_counter() - t0, 3),
                "findings": len(findings), "errors": errors}
    report_id = uuid.uuid4().hex
    if findings:
        s3.put_object(Bucket=os.environ["BUCKET"], Key=f"reports/{report_id}.json",
                      ContentType="application/json",
                      Body=json.dumps({"report_id": report_id,
                                       "generated": datetime.now(timezone.utc).isoformat(),
                                       "regions": REGIONS, "findings": findings}))

    total, body = build_email(report_id, findings, errors)
    ses.send_email(
        Source=os.environ["SENDER"],
        Destination={"ToAddresses": [os.environ["RECIPIENT"]]},
        Message={"Subject": {"Data": f"CloudJanitor: {len(findings)} items, ~${total:,.2f}/month"},
                 "Body": {"Html": {"Data": body}}})
    sns.publish(TopicArn=os.environ["TOPIC_ARN"], Subject="CloudJanitor scan complete",
                Message=f"{len(findings)} findings (~${total:,.2f}/mo), {len(errors)} errors. Report {report_id}.")
    return {"report_id": report_id, "findings": len(findings), "errors": errors, "monthly_cost": total}
