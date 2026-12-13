import hashlib
import hmac
import os
import time
from datetime import datetime, timedelta, timezone

import boto3

HOURS_PER_MONTH = 730

EBS_GB_MONTH = {"gp3": 0.08, "gp2": 0.10, "io1": 0.125, "io2": 0.125,
                "st1": 0.045, "sc1": 0.015, "standard": 0.05}
IOPS_MONTH = {"io1": 0.065, "io2": 0.065}
SNAPSHOT_GB_MONTH = 0.05
EIP_HOUR = 0.005
NAT_HOUR = 0.045

CATEGORIES = {
    "ebs_volume": "Unattached EBS volumes",
    "elastic_ip": "Unassociated Elastic IPs",
    "snapshot": "Old EBS snapshots",
    "nat_gateway": "Idle NAT gateways",
}
SCOPES = {"all", *CATEGORIES}

NAT_METRICS = ["BytesOutToDestination", "BytesInFromSource",
               "BytesInFromDestination", "BytesOutToSource"]

_secret = None


def _get_secret() -> bytes:
    global _secret
    if _secret is None:
        ssm = boto3.client("ssm")
        _secret = ssm.get_parameter(Name=os.environ["SECRET_PARAM"],
                                    WithDecryption=True)["Parameter"]["Value"].encode()
    return _secret


def sign(report_id: str, scope: str, exp: int) -> str:
    msg = f"{report_id}:{scope}:{exp}".encode()
    return hmac.new(_get_secret(), msg, hashlib.sha256).hexdigest()


def verify(report_id: str, scope: str, exp: str, sig: str) -> bool:
    try:
        if int(exp) < time.time():
            return False
        return hmac.compare_digest(sign(report_id, scope, int(exp)), sig or "")
    except (ValueError, TypeError):
        return False


def is_ignored(tags) -> bool:
    """Opt-out: tag a resource CloudJanitor=ignore and it is never flagged or deleted."""
    for t in tags or []:
        if t.get("Key", "").lower() == "cloudjanitor" and t.get("Value", "").lower() == "ignore":
            return True
    return False


def name_of(tags) -> str:
    for t in tags or []:
        if t.get("Key") == "Name":
            return t.get("Value", "")
    return ""


def volume_cost(vol) -> float:
    cost = vol["Size"] * EBS_GB_MONTH.get(vol["VolumeType"], 0.10)
    cost += vol.get("Iops", 0) * IOPS_MONTH.get(vol["VolumeType"], 0)
    return round(cost, 2)


def snapshot_cost(snap) -> float:
    return round(snap["VolumeSize"] * SNAPSHOT_GB_MONTH, 2)


EIP_COST = round(EIP_HOUR * HOURS_PER_MONTH, 2)
NAT_COST = round(NAT_HOUR * HOURS_PER_MONTH, 2)


def ami_snapshot_ids(ec2) -> set:
    used = set()
    for page in ec2.get_paginator("describe_images").paginate(Owners=["self"]):
        for img in page["Images"]:
            for bdm in img.get("BlockDeviceMappings", []):
                sid = bdm.get("Ebs", {}).get("SnapshotId")
                if sid:
                    used.add(sid)
    return used


def nat_idle(cw, nat_id: str, days: int):
    """Returns (is_idle, total_bytes) over the last `days` days.

    NAT gateway metrics are only published when there is traffic, so 'no datapoints'
    is treated as zero. Period=86400 keeps 455 days at 455 points (< 1440 API limit).
    """
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    total = 0.0
    for metric in NAT_METRICS:
        r = cw.get_metric_statistics(
            Namespace="AWS/NATGateway", MetricName=metric,
            Dimensions=[{"Name": "NatGatewayId", "Value": nat_id}],
            StartTime=start, EndTime=end, Period=86400, Statistics=["Sum"])
        total += sum(p["Sum"] for p in r["Datapoints"])
    return total == 0, total
