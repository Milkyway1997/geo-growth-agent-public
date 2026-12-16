"""Offline D7 power study. No DB, network, model, or changes to production policy.

Run from backend with python -m benchmarks.power.
"""

from __future__ import annotations

import argparse
import json
import math
import random
from dataclasses import asdict, dataclass
from functools import lru_cache
from itertools import product
from operator import add

from geo.learning.memory import ASSUMED_DRIFT, MIN_CONTROL, MIN_N
from geo.learning.pairing import VERSION as PAIRING_VERSION
from geo.learning.pairing import matched_panel
from geo.metrics.core import SampleRecord
from geo.planning.planner import PLANNER_VERSION, ChannelIn, FamilyIn, make_plan

VERSION = "family-power-v1"
ALPHA = 0.05
COMPARISONS = 6


@dataclass(frozen=True)
class Scenario:
    name: str
    pairs: int  # matched pairs of question families
    questions: int = 1  # distinct revisions per family
    repeats: int = 1  # per revision, per wave
    effect: float = 0.10  # absolute change in per-answer mention probability
    drift: float = 0.08
    base: float = 0.25
    d0_share: float = 0.0  # fraction of effect already present in the reference
    spill: float = 0.0  # fraction also received by controls at D7
    select_weak: bool = False  # intentionally invalid assignment under the null


SCENARIOS = (
    Scenario("single-null", 1, 6, effect=0),
    Scenario("single-null-2x", 1, 6, 2, effect=0),
    Scenario("single-null-3x", 1, 6, 3, effect=0),
    Scenario("single-3x", 1, 6, 3),
    Scenario("six-null", 6, effect=0),
    Scenario("fixed-rec", 8),
    Scenario("fixed", 10),
    Scenario("lean-2x", 7, 1, 2),
    Scenario("fixed-rec-2x", 8, 1, 2),
    Scenario("fixed-2x", 10, 1, 2),
    Scenario("all-fixed-2x", 13, 1, 2),
    Scenario("variants-80", 10, 2),
    Scenario("families-80", 20),
    Scenario("fixed-3x", 10, 1, 3),
    Scenario("variants-120", 10, 3),
    Scenario("families-120", 30),
    Scenario("families-240", 60),
    Scenario("repeat-480", 40, 1, 3),
    Scenario("variants-480", 40, 3),
    Scenario("families-480", 120),
    Scenario("families-960", 240),
    Scenario("families-1920", 480),
    Scenario("families-2400", 600),
    Scenario("null", 120, effect=0, drift=0),
    Scenario("common-shift", 120, effect=0),
    Scenario("biased-selection", 120, effect=0, select_weak=True),
    Scenario("small-effect", 120, effect=0.05),
    Scenario("large-effect", 120, effect=0.20),
    Scenario("d0-half", 120, d0_share=0.5),
    Scenario("d0-full", 120, d0_share=1),
    Scenario("spill-half", 120, spill=0.5),
    Scenario("high-repeat", 40, 1, 3, base=0.60),
    Scenario("high-families", 120, base=0.60),
)


@lru_cache(maxsize=2048)
def subset_counts(hist: tuple[int, ...]) -> tuple[int, ...]:
    """Coefficients of product (1 + x^w)^n_w, w=1,...,len(hist)."""
    if not hist:
        return (1,)
    if len(hist) == 1:
        return tuple(math.comb(hist[0], k) for k in range(hist[0] + 1))
    counts = subset_counts(hist[:-1])
    shift = (0,) * len(hist)
    for _ in range(hist[-1]):
        counts = tuple(map(add, counts + shift, shift + counts))
    return counts


def upper_tail(hist: list[int], observed: int) -> float:
    """Exact one-sided randomization P(sum(sign_i * |d_i|) >= observed)."""
    max_sum = sum(w * freq for w, freq in enumerate(hist, 1))
    cutoff = (max_sum - observed) // 2
    return sum(subset_counts(tuple(hist))[: cutoff + 1]) / (1 << sum(hist))


def family(
    draw, paired_base: float, before: float, after: float, questions: int, repeats: int
) -> tuple[int, int, int, int]:
    """Independent Bernoulli draws conditional on shared family and wave shocks."""
    center = paired_base + (0.025 if draw() < 0.5 else -0.025)
    p0 = center + before + (0.10 if draw() < 0.5 else -0.10)
    p1 = center + after + (0.10 if draw() < 0.5 else -0.10)
    room = improved = worsened = net_answers = 0
    for _ in range(questions):
        shift = 0.025 if draw() < 0.5 else -0.025
        a = b = 0
        for _ in range(repeats):
            a += draw() < p0 + shift
            b += draw() < p1 + shift
        room += a == 0
        improved += a == 0 and b > 0
        worsened += a > 0 and b == 0
        net_answers += b - a
    return room, improved, worsened, net_answers


def learning_score(room: int, up: int, control_room: int, control_up: int) -> float:
    """Mirror one pooled level of learned_L. No data-dependent fallback across levels."""
    if room < MIN_N:
        return 0.5
    control = (
        (control_up + 1) / (control_room + 2) if control_room >= MIN_CONTROL else ASSUMED_DRIFT
    )
    return round(0.5 + 0.5 * ((up + 1) / (room + 2) - control), 3)


def expected_any(s: Scenario) -> float | None:
    """Integrate out all four binary shocks for each marginal any-hit rate."""
    if s.select_weak:
        return None

    def rate(delta: float) -> float:
        miss = 0.0
        for h, f, u, w in product((-1, 1), repeat=4):
            p = s.base + delta + 0.04 * h + 0.025 * (f + u) + 0.10 * w
            miss += (1 - p) ** s.repeats
        return 1 - miss / 16

    treated = rate(s.drift + s.effect) - rate(s.effect * s.d0_share)
    control = rate(s.drift + s.effect * s.spill) - rate(0)
    return treated - control


def simulate(s: Scenario, trials: int, seed: int) -> dict:
    # Stable per-scenario seeds allow exact reruns of selected rows.
    draw = random.Random(f"{VERSION}:{seed}:{s.name}").random
    q, r = s.questions, s.repeats
    treated_n = s.pairs * q
    before = s.effect * s.d0_share
    after = s.drift + s.effect
    control_after = s.drift + s.effect * s.spill
    # All shock endpoints are included. Clipping would change the simulated effect.
    shifts = (0, before, after, control_after)
    if s.base + min(shifts) < 0.19 or s.base + max(shifts) + 0.19 > 1:
        raise ValueError("probability outside unit interval")
    if s.select_weak and s.effect:
        raise ValueError("post hoc allocation is only simulated for zero effect")

    raw = net = net_sq = answers = 0
    treated_only = reject = adjusted = answer_reject = 0
    ready = assumed = above_prior = strong = contrary = positive = 0
    for _ in range(trials):
        room = up = down = ctrl_room = ctrl_up = ctrl_down = cell_sum = 0
        any_hist = [0] * (2 * q)
        cell_hist = [0] * (2 * q * r)
        for _ in range(s.pairs):
            # Draw the two arms exchangeably. The first receives the intervention.
            p = s.base + (0.04 if draw() < 0.5 else -0.04)
            t = family(draw, p, before, after, q, r)
            c = family(draw, p, 0, control_after, q, r)
            if s.select_weak and draw() < 0.5 and c[0] > t[0]:
                t, c = c, t  # assign the worse baseline to treatment in half the pairs
            room += t[0]
            up += t[1]
            down += t[2]
            ctrl_room += c[0]
            ctrl_up += c[1]
            ctrl_down += c[2]
            difference = (t[1] - t[2]) - (c[1] - c[2])
            if difference:
                any_hist[abs(difference) - 1] += 1
            cells = t[3] - c[3]
            if cells:
                cell_hist[abs(cells) - 1] += 1
            cell_sum += cells
        change = up - down
        contrast = change - (ctrl_up - ctrl_down)
        positive += contrast > 0
        raw += change
        net += contrast
        net_sq += contrast**2
        answers += cell_sum
        # This naive, treated-only test ignores common changes and clustering.
        treated_only += upper_tail([up + down], change) <= ALPHA
        prob = upper_tail(any_hist, contrast)
        reject += prob <= ALPHA
        adjusted += prob <= ALPHA / COMPARISONS
        answer_reject += (prob if r == 1 else upper_tail(cell_hist, cell_sum)) <= ALPHA
        score = learning_score(room, up, ctrl_room, ctrl_up)
        ready += room >= MIN_N
        assumed += room >= MIN_N and ctrl_room < MIN_CONTROL
        above_prior += score > 0.5
        strong += score >= 0.6
        contrary += score > 0.5 and contrast <= 0

    sd = math.sqrt((net_sq - net**2 / trials) / (trials - 1)) / treated_n
    return {
        "scenario": asdict(s),
        "calls": 4 * treated_n * r,
        "treated_change": raw / (trials * treated_n),
        "did": net / (trials * treated_n),
        "did_expected": expected_any(s),
        "did_sd": sd,
        "did_mcse": sd / math.sqrt(trials),
        "did_positive": positive / trials,
        "per_answer_did": answers / (trials * treated_n * r),
        "treated_only_reject": treated_only / trials,
        "any_reject": reject / trials,
        "any_reject_bonferroni": adjusted / trials,
        "per_answer_reject": answer_reject / trials,
        "score_ready": ready / trials,
        "score_assumed": assumed / trials,
        "score_gt_prior": above_prior / trials,
        "score_ge_0_6": strong / trials,
        "score_gt_prior_nonpositive_did": contrary / trials,
    }


def check_pairing() -> dict:
    """Exhaust a small discrete missingness example against real paired-2 logic."""

    def row(i: int, value: bool | None) -> SampleRecord:
        return SampleRecord(
            planned_id=str(i),
            family_id="family",
            query_id="q",
            prompt_revision_id="r",
            surface_key="synthetic",
            panel="fixed",
            intent_group="recommendation",
            recommendation_eligible=True,
            replicate_index=i,
            mention=value,
        )

    old = current = 0
    for a, b, c, d in product(range(4), repeat=4):
        # Each outcome is true with probability 1/4. Only one baseline cell is known.
        old += int(0 in (b, c, d)) - (a == 0)
        baseline = [row(0, a == 0), row(1, None), row(2, None)]
        after = [row(i, x == 0) for i, x in enumerate((b, c, d))]
        out = matched_panel(baseline, after, {"r"}, "synthetic")
        if out["net_change"] != (b == 0) - (a == 0) or out["baseline"]["known_n"] != 1:
            raise AssertionError("incompatible matched-panel denominator")
        current += out["net_change"]
    known = total = net = 0
    for a, b, missing in product(range(4), range(4), range(2)):
        # At D7 half of all negatives are unobserved, independently of baseline.
        after = [row(0, None if b and missing else b == 0)]
        out = matched_panel([row(0, a == 0)], after, {"r"}, "synthetic")
        total += 1
        if out["net_change"] is not None:
            known += 1
            net += out["net_change"]
    if (old, current, known, net) != (84, 0, 20, 3):
        raise AssertionError("unexpected matched-panel outcomes")
    return {
        "legacy_any": old / 256,
        "matched_any": current / 256,
        "selective_coverage": known / total,
        "selective_change": net / known,
    }


def check_assignment() -> dict:
    """Exercise the real planner on two synthetic families, with and without constraints."""
    a = FamilyIn("a", "A", 0.20, 10, 0.5, {}, 0)
    b = FamilyIn("b", "B", 0.25, 10, 0.5, {}, 0)
    channel = ChannelIn("fixture", 0.4, 2)
    result = {}
    for name, a_recent, b_recent in (
        ("clean", False, False),
        ("b_recent", False, True),
        ("both_recent", True, True),
    ):
        a.recently_published, b.recently_published = a_recent, b_recent
        a_treated = b_treated = unpaired = 0
        for i in range(1000):
            plan = make_plan([a, b], [channel], seed=f"fixture:{i}")
            for item in plan["items"]:
                a_treated += item["family_id"] == "a"
                b_treated += item["family_id"] == "b"
                unpaired += item["control_family_id"] is None
        result[name] = {"a": a_treated, "b": b_treated, "unpaired": unpaired}
    return result


def verify() -> dict:
    for values in product((-5, -2, -1, 0, 1, 2, 5), repeat=4):
        hist = [sum(abs(v) == w for v in values) for w in range(1, 6)]
        expected = (
            sum(
                sum(x * sign for x, sign in zip(values, signs)) >= sum(values)
                for signs in product((-1, 1), repeat=4)
            )
            / 16
        )
        if upper_tail(hist, sum(values)) != expected:
            raise AssertionError("sign-flip tail differs from exhaustive enumeration")
    return check_pairing()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=5000)
    parser.add_argument("--seed", type=int, default=20261215)
    parser.add_argument("--case", action="append", choices=[s.name for s in SCENARIOS])
    args = parser.parse_args()
    if args.trials < 2:
        parser.error("at least two trials required")
    report = {
        "version": VERSION,
        "pairing": PAIRING_VERSION,
        "trials": args.trials,
        "seed": args.seed,
        "alpha": ALPHA,
        "comparisons": COMPARISONS,
        "learning": {"min_room": MIN_N, "min_control": MIN_CONTROL, "assumed": ASSUMED_DRIFT},
        "missingness": verify(),
        "planner": PLANNER_VERSION,
        "assignment": check_assignment(),
        "results": [
            simulate(s, args.trials, args.seed)
            for s in SCENARIOS
            if not args.case or s.name in args.case
        ],
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
