import base64, csv, json, random, re, boto3

FN, REGION = "cloudjanitor-scanner", "us-east-1"
ARMS, ROUNDS, RUNS = [256, 512, 1024], 4, 5
EXPECTED_FINDINGS = 220          # 200 volumes + 20 snapshots; adjust to your setup
lam = boto3.client("lambda", region_name=REGION)
PAT = re.compile(r"Duration: ([\d.]+) ms\s+Billed Duration: (\d+) ms\s+Memory Size: (\d+) MB"
                 r"\s+Max Memory Used: (\d+) MB(?:\s+Init Duration: ([\d.]+) ms)?")

def set_mem(mb):
    lam.update_function_configuration(FunctionName=FN, MemorySize=mb)
    lam.get_waiter("function_updated_v2").wait(FunctionName=FN)

def invoke():
    r = lam.invoke(FunctionName=FN, Payload=json.dumps({"benchmark": True}), LogType="Tail")
    m = PAT.search(base64.b64decode(r["LogResult"]).decode())
    body = json.loads(r["Payload"].read())
    return body, m

rows = []
for rnd in range(1, ROUNDS + 1):
    order = random.sample(ARMS, len(ARMS))          # shuffled arm order each round
    for arm in order:
        set_mem(arm)
        for run in range(0, RUNS + 1):              # run 0 is the cold start
            body, m = invoke()
            ok = not body["errors"] and body["findings"] == EXPECTED_FINDINGS
            rows.append(dict(arm=arm, round=rnd, run=run, cold=(run == 0),
                             duration_ms=float(m[1]), billed_ms=int(m[2]),
                             max_mem_mb=int(m[4]), init_ms=m[5] or "",
                             scan_seconds=body["scan_seconds"], findings=body["findings"],
                             ok=ok))
            print(arm, rnd, run, m[1], "ms", "OK" if ok else "CHECK THIS RUN")

with open("data/runs.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=rows[0].keys())
    w.writeheader()
    w.writerows(rows)