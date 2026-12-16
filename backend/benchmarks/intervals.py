"""Measure coverage of the shipped family bootstrap against a known population.

Run from backend with PYTHONPATH=. python benchmarks/intervals.py --trials 100
Use 10,000 independent panels per cell for a longer calibration run.
No DB, browser, network or model credentials required.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import time
from itertools import product

from geo.metrics.core import SampleRecord, cluster_bootstrap, wilson

SEED = 20261215


def experiment(families, replicates, p, rho, missing, trials, index):
    # Latent family probability with intraclass correlation rho, fresh families per panel.
    rng = random.Random(SEED + index)
    concentration = (1 / rho) - 1
    records = [
        SampleRecord(
            str(i),
            str(i // replicates),
            str(i // replicates),
            "synthetic",
            "fixed",
            "recommendation",
            True,
        )
        for i in range(families * replicates)
    ]
    start = time.monotonic()
    stats = {method: [0, 0, 0.0] for method in ["naive_wilson", "family_bootstrap"]}
    total, retained = 0, 0
    for _ in range(trials):
        judged = []
        for i, rec in enumerate(records):
            if i % replicates == 0:
                prob = rng.betavariate(p * concentration, (1 - p) * concentration)
            rec.mention = rng.random() < prob
            if missing and rng.random() < (0.40 if rec.mention else 0.10):
                continue
            judged.append(rec)
        x = sum(int(r.mention) for r in judged)
        total += x
        retained += len(judged)
        for method, ci in (
            ("naive_wilson", wilson(x, len(judged))),
            ("family_bootstrap", cluster_bootstrap(judged, lambda r: r.mention)),
        ):
            if ci is None:
                continue
            score = stats[method]
            score[0] += 1
            score[1] += ci[0] <= p <= ci[1]
            score[2] += ci[1] - ci[0]
    result = {}
    for method, (n, hits, width) in stats.items():
        cov = hits / n if n else None
        result[method] = {
            "reported": n,
            "covered": hits,
            "conditional_coverage": cov,
            "conditional_mcse": math.sqrt(cov * (1 - cov) / n) if n else None,
            "mean_width": width / n if n else None,
        }
    return dict(
        index=index,
        seed=SEED + index,
        families=families,
        replicates=replicates,
        p=p,
        rho=rho,
        informative_missing=missing,
        trials=trials,
        observed_rate=total / retained if retained else None,
        retention=retained / (len(records) * trials),
        seconds=round(time.monotonic() - start, 3),
        **result,
    )


def cells():
    # Equal 48-answer budget stretched across diverse vs repeated prompts, plus
    # common small-panel designs. Focus the missingness stress test on 3 repeats.
    for p, rho in product((0.05, 0.25, 0.50), (0.15, 0.60)):
        for families, reps in ((6, 3), (12, 2), (16, 3), (24, 2), (12, 4), (24, 3)):
            yield families, reps, p, rho, False
        yield 16, 3, p, rho, True


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--trials", type=int, default=20)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--stop", type=int, default=42)
    args = parser.parse_args()
    if args.trials < 1 or not 0 <= args.start < args.stop <= 42:
        parser.error("select positive trials and a nonempty range of 42 cells")
    for i, params in enumerate(cells()):
        if args.start <= i < args.stop:
            print(json.dumps(experiment(*params, args.trials, i)), flush=True)
