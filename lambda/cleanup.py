import html
import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlencode

import boto3
import common as c

s3, sns = boto3.client("s3"), boto3.client("sns")
BUCKET = os.environ["BUCKET"]
SNAP_BEFORE = os.environ["SNAPSHOT_BEFORE_VOLUME_DELETE"] == "true"
NAT_DAYS = int(os.environ["NAT_IDLE_DAYS"])
SNAP_AGE = int(os.environ["SNAPSHOT_AGE_DAYS"])

_clients = {}


def ec2_for(region):
    return _clients.setdefault(("ec2", region), boto3.client("ec2", region_name=region))


def cw_for(region):
    return _clients.setdefault(("cw", region), boto3.client("cloudwatch", region_name=region))


def page(status, title, body):
    return {"statusCode": status,
            "headers": {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
                        "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"},
            "body": f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>{html.escape(title)}</title><body style='font-family:system-ui;max-width:760px;margin:2rem auto;padding:0 1rem'>"
                    f"<h2>{html.escape(title)}</h2>{body}</body>"}


def del_volume(item):
    ec2 = ec2_for(item["region"])
    try:
        v = ec2.describe_volumes(VolumeIds=[item["id"]])["Volumes"][0]
    except ec2.exceptions.ClientError as e:
        if "NotFound" in str(e):
            return "skipped", "already gone"
        raise
    if v["State"] != "available":
        return "skipped", f'no longer unattached (state={v["State"]})'
    if c.is_ignored(v.get("Tags")):
        return "skipped", "tagged CloudJanitor=ignore"
    note = ""
    if SNAP_BEFORE:
        snap = ec2.create_snapshot(VolumeId=item["id"], Description=f'CloudJanitor backup of {item["id"]}',
                                   TagSpecifications=[{"ResourceType": "snapshot",
                                                       "Tags": [{"Key": "CloudJanitor", "Value": "pre-delete-backup"}]}])
        note = f' (safety snapshot {snap["SnapshotId"]})'
    ec2.delete_volume(VolumeId=item["id"])
    return "deleted", "volume deleted" + note


def del_eip(item):
    ec2 = ec2_for(item["region"])
    addrs = ec2.describe_addresses(AllocationIds=[item["id"]])["Addresses"]
    if not addrs:
        return "skipped", "already gone"
    a = addrs[0]
    if a.get("AssociationId") or a.get("NetworkInterfaceId"):
        return "skipped", "now associated"
    if c.is_ignored(a.get("Tags")):
        return "skipped", "tagged CloudJanitor=ignore"
    ec2.release_address(AllocationId=item["id"])
    return "deleted", "address released"


def del_snapshot(item):
    ec2 = ec2_for(item["region"])
    snaps = ec2.describe_snapshots(SnapshotIds=[item["id"]])["Snapshots"]
    if not snaps:
        return "skipped", "already gone"
    if c.is_ignored(snaps[0].get("Tags")):
        return "skipped", "tagged CloudJanitor=ignore"
    if item["id"] in c.ami_snapshot_ids(ec2):
        return "skipped", "now referenced by an AMI"
    ec2.delete_snapshot(SnapshotId=item["id"])
    return "deleted", "snapshot deleted"


def del_nat(item):
    ec2, cw = ec2_for(item["region"]), cw_for(item["region"])
    nats = ec2.describe_nat_gateways(NatGatewayIds=[item["id"]])["NatGateways"]
    if not nats or nats[0]["State"] != "available":
        return "skipped", "already gone or deleting"
    if c.is_ignored(nats[0].get("Tags")):
        return "skipped", "tagged CloudJanitor=ignore"
    idle, total = c.nat_idle(cw, item["id"], NAT_DAYS)
    if not idle:
        return "skipped", f"traffic detected since scan ({total:.0f} bytes)"
    ec2.delete_nat_gateway(NatGatewayId=item["id"])
    return "deleted", "NAT gateway deleting (its Elastic IP stays allocated; next scan will flag it)"


DELETERS = {"ebs_volume": del_volume, "elastic_ip": del_eip, "snapshot": del_snapshot, "nat_gateway": del_nat}


def handler(event, context):
    method = event["requestContext"]["http"]["method"]
    q = event.get("queryStringParameters") or {}
    rid, scope, exp, sig = q.get("r", ""), q.get("s", ""), q.get("e", ""), q.get("sig", "")

    if not re.fullmatch(r"[0-9a-f]{32}", rid) or scope not in c.SCOPES or not c.verify(rid, scope, exp, sig):
        return page(403, "Link invalid or expired", "<p>Run a new scan to get fresh links.</p>")

    try:
        report = json.loads(s3.get_object(Bucket=BUCKET, Key=f"reports/{rid}.json")["Body"].read())
    except s3.exceptions.NoSuchKey:
        return page(404, "Report not found", "<p>It may have expired.</p>")

    items = [f for f in report["findings"] if scope == "all" or f["category"] == scope]
    total = sum(i["monthly_cost"] for i in items)

    if method == "GET":  
        rows = "".join(f'<li><code>{html.escape(i["id"])}</code> [{i["region"]}] {html.escape(c.CATEGORIES[i["category"]])}: '
                       f'{html.escape(i["summary"])} - ${i["monthly_cost"]:,.2f}/mo</li>' for i in items)
        action = "?" + urlencode({"r": rid, "s": scope, "e": exp, "sig": sig})
        snap = "A safety snapshot is taken before each volume is deleted. " if SNAP_BEFORE else "Volumes are deleted WITHOUT a backup. "
        return page(200, f"Delete {len(items)} resources?",
                    f"<p>Estimated savings: <b>${total:,.2f}/month</b>. {snap}Each resource is re-checked just before deletion.</p>"
                    f"<ul>{rows}</ul><form method=post action='{html.escape(action)}'>"
                    f"<button style='padding:.7rem 1.2rem;background:#b00020;color:#fff;border:0;border-radius:6px;font-size:1rem'>"
                    f"Yes, delete these</button></form>")

    if method != "POST":
        return page(405, "Method not allowed", "")

    results = []
    for i in items:
        try:
            status, msg = DELETERS[i["category"]](i)
        except Exception as e:
            status, msg = "error", str(e)
        results.append({"id": i["id"], "region": i["region"], "category": i["category"], "status": status, "message": msg})

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    s3.put_object(Bucket=BUCKET, Key=f"results/{rid}-{scope}-{stamp}.json", Body=json.dumps(results),
                  ContentType="application/json")
    done = sum(r["status"] == "deleted" for r in results)
    sns.publish(TopicArn=os.environ["TOPIC_ARN"], Subject="CloudJanitor cleanup finished",
                Message=f"{done}/{len(results)} deleted for report {rid} (scope: {scope}).\n\n" +
                        "\n".join(f'{r["status"]:8} {r["id"]} {r["message"]}' for r in results))
    rows = "".join(f'<li><b>{r["status"]}</b>: <code>{html.escape(r["id"])}</code> - {html.escape(r["message"])}</li>' for r in results)
    return page(200, f"Cleanup done: {done}/{len(results)} deleted", f"<ul>{rows}</ul>")
