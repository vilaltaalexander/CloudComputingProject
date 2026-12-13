import numpy as np, pandas as pd, matplotlib.pyplot as plt

df = pd.read_csv("data/runs.csv")
assert df.ok.all(), "Fix or rerun the flagged runs first"
warm, cold = df[~df.cold], df[df.cold]
PRICE_GBS = 0.0000166667   # us-east-1 x86; check the current price

summary = warm.groupby("arm").duration_ms.agg(
    n="count", p50=lambda s: np.percentile(s, 50), p95=lambda s: np.percentile(s, 95),
    min="min", max="max")
warm = warm.assign(gb_s=warm.billed_ms / 1000 * warm.arm / 1024)
summary["median_gb_s"] = warm.groupby("arm").gb_s.median()
summary["median_cost_usd"] = summary.median_gb_s * PRICE_GBS
print(summary.round(2))

# Bootstrap CI for the median reduction, 256 MB -> 1024 MB
rng = np.random.default_rng(0)
a = warm[warm.arm == 256].duration_ms.values
b = warm[warm.arm == 1024].duration_ms.values
red = [1 - np.median(rng.choice(b, len(b))) / np.median(rng.choice(a, len(a)))
       for _ in range(10000)]
print("median reduction %.1f%%, 95%% CI [%.1f, %.1f]" %
      (100 * (1 - np.median(b) / np.median(a)), *np.percentile(red, [2.5, 97.5]) * 100))

# Fig 1: all runs per arm
arms = sorted(warm.arm.unique())
fig, ax = plt.subplots()
ax.boxplot([warm[warm.arm == x].duration_ms for x in arms], labels=arms, showfliers=False)
for i, x in enumerate(arms, 1):
    d = warm[warm.arm == x].duration_ms
    ax.scatter(np.random.normal(i, 0.04, len(d)), d, s=12, alpha=0.6)
ax.set(xlabel="Lambda memory (MB)", ylabel="Warm scan duration (ms)")
fig.savefig("figures/fig_duration_by_arm.png", dpi=150)

# Fig 2: per-round medians (drift / run-to-run spread)
fig, ax = plt.subplots()
for x in arms:
    m = warm[warm.arm == x].groupby("round").duration_ms.median()
    ax.plot(m.index, m.values, marker="o", label=f"{x} MB")
ax.set(xlabel="Round", ylabel="Median duration (ms)"); ax.legend()
fig.savefig("figures/fig_round_medians.png", dpi=150)

# Fig 3: cold start init time
fig, ax = plt.subplots()
ax.boxplot([cold[cold.arm == x].init_ms.astype(float) for x in arms], labels=arms)
ax.set(xlabel="Lambda memory (MB)", ylabel="Init duration (ms)")
fig.savefig("figures/fig_cold_start.png", dpi=150)