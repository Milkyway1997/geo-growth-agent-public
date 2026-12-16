"""Compare the shipped channel policies under paired synthetic worlds.

The estimator receives only lagged observations of the selected channel. All
policies have the same potential outcomes by world, week and arm. Expected
incremental mentions are known in simulation, never observable from one run.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import time
from collections import deque

from geo.planning.planner import PLANNER_VERSION, ChannelIn, FamilyIn, make_plan

VERSION = "policy-stress-1"
# Each entry is an array of treatment effects before and after half-time.
WORLDS = {
    "aligned": ((0.15, 0.06, 0.0), (0.15, 0.06, 0.0)),
    "inverted": ((0.0, 0.06, 0.15), (0.0, 0.06, 0.15)),
    "reversal": ((0.15, 0.06, 0.0), (0.0, 0.06, 0.15)),
    "harm": ((-0.10, -0.06, -0.03), (-0.10, -0.06, -0.03)),
    "null": ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0)),
}
POLICIES = ("fit", "default", "thompson", "rotation")
CHANNELS = ("a", "b", "c")
PRIOR = (0.6, 0.35, 0.15)
BASE = 0.25


def simulate(effects, seed: int, weeks: int, lag: int):
    rng = random.Random(seed)
    # Same externally generated potential outcomes, including the control,
    # no matter how many random numbers a policy consumes on its own.
    outcomes = [(rng.random(), rng.random()) for _ in range(weeks)]
    families = [FamilyIn(k, k, 0.2, 2, 0.7, {}, 0) for k in ("left", "right")]
    result = {}
    for policy in POLICIES:
        channels = [ChannelIn(key, p, 1) for key, p in zip(CHANNELS, PRIOR, strict=True)]
        pending = deque()
        lift = 0.0
        for week, (treated, control) in enumerate(outcomes):
            if pending and pending[0][0] <= week:
                _, key, up, cu = pending.popleft()
                c = channels[key]
                c.room += 1
                c.improved += int(up)
                c.control_room += 1
                c.control_improved += int(cu)
            if policy in ("default", "thompson"):
                plan = make_plan(
                    families, channels, f"{seed}:{week}", max_items=1, explore=policy == "thompson"
                )
                assert len(plan["items"]) == len(plan["controls"]) == 1
                key = CHANNELS.index(plan["items"][0]["channel"])
            elif policy == "fit":
                key = PRIOR.index(max(PRIOR))
            else:
                key = week % len(CHANNELS)
            gain = effects[int(week >= weeks // 2)][key]
            lift += gain
            pending.append((week + lag, key, treated < BASE + gain, control < BASE))
        result[policy] = lift / weeks
    return result


def compare(name, seed, trials, weeks, lag):
    rows = [simulate(WORLDS[name], seed + i, weeks, lag) for i in range(trials)]
    out = {}
    for policy in POLICIES:
        diffs = [100 * (row[policy] - row["default"]) for row in rows]
        out[policy] = {
            "effect_pp": round(100 * statistics.mean(r[policy] for r in rows), 4),
            "vs_default_pp": round(statistics.mean(diffs), 4),
            "paired_mcse_pp": round(statistics.stdev(diffs) / trials**0.5, 4),
        }
    return {"scenario": name, "lag": lag, "policies": out}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=20261215)
    parser.add_argument("--trials", type=int, default=1000)
    parser.add_argument("--weeks", type=int, default=24)
    args = parser.parse_args()
    if args.trials < 2 or args.weeks < 2:
        parser.error("weeks and trials must be at least two")
    start = time.monotonic()
    print(
        json.dumps({"version": VERSION, "policy": PLANNER_VERSION, **vars(args), "paid_calls": 0})
    )
    for scenario in WORLDS:
        for lag in (1, 4):
            print(
                json.dumps(compare(scenario, args.seed, args.trials, args.weeks, lag)), flush=True
            )
    print(json.dumps({"seconds": round(time.monotonic() - start, 3)}))
