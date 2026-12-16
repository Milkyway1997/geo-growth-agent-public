"""Synthetic mention and matched-panel regressions. Local synthetic fixtures only.

cd backend && PYTHONPATH=. .venv/bin/python benchmarks/visibility.py
The legacy rules mirror ba982ee (judge._n, find_mention, memory._state).
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path

from geo.evaluation.judge import find_mention
from geo.metrics.core import SampleRecord

VERSION = "bilingual-1"
SEED = 20261215

# Target = visible brand name in the answer, regardless of polarity. A bare link,
# email address or domain alone is not a visible brand mention.
CASES = {
    "Nivo": (
        [
            "We recommend NIVO.",
            "Avoid Nivo.",
            "推荐Nivo录音。",
            "[Nivo](https://nivo.example)",
            "Ｎｉｖｏ",
            "Nivo's first option",
            "1. Nivo — for vocals",
            "Nivo, then Niva.",
            "Nivo: https://nivo.example/book",
            "首选（ＮＩＶＯ）",
            "Nivo. Great acoustics.",
        ],
        [
            "Univocal choice.",
            "Nivo123",
            "https://nivo.example/a",
            "[详情](https://nivo.example)",
            "[nivo.example](https://nivo.example)",
            "nivo.example",
            "ni vo",
            "No store found.",
            "info@nivo.example",
            "SuperNivo",
            "Try Nivoice",
            "录音棚Nivox不错",
            "nivo_test",
            "https://example.org/nivo",
            "www.nivo.example/path?ref=studio",
        ],
    ),
    "Nivo Studio": (
        ["nivo   studio", "Nivo\nStudio", "可选Nivo Studio，先预约", "Nivo　Studio"],
        ["Nivo Studios", "NivoStudio", "Nivo’s Studio", "n ivo st udio", "Nivo and Studio"],
    ),
    "星弦": (
        [
            "我推荐星弦录音棚。",
            "看「星弦」。",
            "不建议选星弦",
            "星 弦音乐",
            "[星弦](https://x.example)",
        ],
        ["星辰", "看星河的琴弦", "详情 https://x.example/星弦", "未知", ""],
    ),
    "Shore": (
        ["Shore | contact us", "选择Shore录音", "Try **Shore**."],
        ["Seashore Studio", "Offshore", "Shoreline", "shore.org", "The other option."],
    ),
    "Écho": (["ÉCHO", "E\u0301cho"], ["précho", "Échoes", "Echo"]),
}


def legacy(answer, name):
    return re.sub(r"\s+", "", name).lower() in re.sub(r"\s+", "", answer).lower()


def holdout():
    rows = json.loads(Path(__file__).with_name("visible_holdout.json").read_text("utf-8"))
    cases = {}
    for row in rows:
        pos, neg = cases.setdefault(row["name"], ([], []))
        (pos if row["expected"] else neg).append(row["answer"])
    return cases


def score(fn, cases=CASES):
    tp = fp = tn = fn_count = 0
    errors = []
    begin = time.perf_counter()
    for name, (pos, neg) in cases.items():
        for truth, sentences in [(True, pos), (False, neg)]:
            for sentence in sentences:
                prediction = bool(fn(sentence, name))
                tp += prediction and truth
                fp += prediction and not truth
                tn += not prediction and not truth
                fn_count += not prediction and truth
                if prediction != truth:
                    errors.append(sentence)
    return {
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn_count,
        "precision": round(tp / (tp + fp), 4),
        "recall": round(tp / (tp + fn_count), 4),
        "judge_candidates": tp + fp,
        "errors": errors,
        "ms": round((time.perf_counter() - begin) * 1000, 3),
    }


@dataclass(frozen=True)
class Cell:
    key: str
    base: bool | None
    after: bool | None
    surface: str = "alpha"
    rep: int = 0
    changed: str | None = None


def panel():
    return [
        Cell("normal", False, True),
        Cell("drop", True, False),
        Cell("steady", True, True),
        Cell("miss", False, False),
        Cell("timeout", None, False),
        Cell("failed", False, None),
        Cell("cross", False, None),
        Cell("cross", None, True, "beta"),
        Cell("truncated", False, True, changed="truncated"),
        Cell("protocol", False, True, changed="protocol"),
        Cell("refused", False, True, changed="refused"),
        Cell("configuration", False, True, changed="config"),
        Cell("model", False, True, changed="model"),
        Cell("account", False, True, changed="account"),
        Cell("judge", False, True, changed="judge"),
        Cell("nonlive", False, True, changed="fixture"),
        Cell("imbalanced", False, False),
        Cell("imbalanced", None, True, rep=1),
        Cell("balanced", False, True),
        Cell("balanced", False, False, rep=1),
        Cell("split", False, None),
        Cell("split", None, True, rep=1),
    ]


# Expected transitions for each revision on alpha. beta has no matched cells.
EXPECTED = {
    "normal": "improved",
    "drop": "worsened",
    "steady": "same",
    "miss": "same",
    "timeout": "unknown",
    "failed": "unknown",
    "cross": "unknown",
    "truncated": "unknown",
    "protocol": "unknown",
    "refused": "unknown",
    "configuration": "unknown",
    "model": "unknown",
    "account": "unknown",
    "judge": "unknown",
    "nonlive": "unknown",
    "imbalanced": "same",
    "balanced": "improved",
    "split": "unknown",
}


def transition(before, after):
    if before is None or after is None:
        return "unknown"
    if before == after:
        return "same"
    return "improved" if after else "worsened"


def legacy_panel(single_surface=False):
    def state(items):
        known = [x for x in items if x is not None]
        return any(known) if known else None

    outcome = {}
    for key in EXPECTED:
        cells = [
            c for c in panel() if c.key == key and (not single_surface or c.surface == "alpha")
        ]
        outcome[key] = transition(state([c.base for c in cells]), state([c.after for c in cells]))
    return outcome


def samples():
    b, r = [], []
    for c in panel():
        rec = SampleRecord(
            f"{c.key}-{c.surface}-{c.rep}",
            c.key,
            c.key,
            c.surface,
            "fixed",
            "recommendation",
            True,
            mention=c.base,
            prompt_revision_id=c.key,
            replicate_index=c.rep,
            config_id="v1",
            connection_id="a",
            observed_model="m1",
            judge_version="j1",
        )
        b.append(rec)
        changed = {
            "config": {"config_id": "v2"},
            "model": {"observed_model": "m2"},
            "account": {"connection_id": "b"},
            "judge": {"judge_version": "j2"},
            "truncated": {"text_complete": False},
            "refused": {"refused": True},
            "fixture": {"data_origin": "fixture"},
            "protocol": {"protocol_match": "deviated"},
        }.get(c.changed, {})
        r.append(replace(rec, mention=c.after, **changed))
    return b, r


def current_panel():
    from geo.learning.pairing import matched_panel

    b, r = samples()
    return matched_panel(b, r, set(EXPECTED), "alpha")["transitions"]


def summarize(predictions):
    return {
        "correct": sum(predictions[k] == label for k, label in EXPECTED.items()),
        "total": len(EXPECTED),
        "false_improvements": sum(
            predictions[k] == "improved" and label != "improved" for k, label in EXPECTED.items()
        ),
        "errors": [k for k, label in EXPECTED.items() if predictions[k] != label],
    }


def sensitivity(n=20000):
    """Same latent rate on both days, asymmetric missingness at random."""
    rng = random.Random(SEED)
    rows = []
    for repetitions in (1, 2, 3, 5):
        for missing in (0.0, 0.25, 0.5):
            old_net = pair_net = coverage = 0
            for _ in range(n):
                before = [
                    rng.random() < 0.2 if rng.random() >= missing else None
                    for _ in range(repetitions)
                ]
                after = [rng.random() < 0.2 for _ in range(repetitions)]
                co = [a for a, b in zip(after, before, strict=True) if b is not None]
                if co:
                    coverage += 1
                    old_net += int(any(after)) - int(any(before))
                    pair_net += int(any(co)) - int(any(before))
            rows.append(
                [
                    repetitions,
                    missing,
                    coverage,
                    round(old_net / coverage, 5),
                    round(pair_net / coverage, 5),
                ]
            )
    return rows


def main():
    print(
        json.dumps(
            {
                "version": VERSION,
                "seed": SEED,
                "live_calls": 0,
                "legacy": score(legacy),
                "current": score(lambda text, name: find_mention(text, [name])),
                "holdout_legacy": score(legacy, holdout()),
                "holdout_current": score(lambda text, name: find_mention(text, [name]), holdout()),
                "legacy_panel": summarize(legacy_panel()),
                "surface_only": summarize(legacy_panel(True)),
                "matched": summarize(current_panel()),
                "sensitivity": sensitivity(),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
