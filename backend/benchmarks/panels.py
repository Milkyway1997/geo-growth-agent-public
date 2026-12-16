"""Versioned paired decisions, diversity constraints and MMR equivalence.

Use the same script with PYTHONPATH pointing at ba982ee/backend or the
current backend. No model calls, no database, no external corpora.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import statistics
import time
from collections import Counter

from geo.queries.ranking import ALGO_VERSION, Candidate, assign_panels, dedupe, mmr_select

SEED = 20261215
SUITE = "panel-contract-1"


def candidate(text, region="北京", intent="供应商比较", **kwargs):
    return Candidate(keyword=text[:12], prompt=text, region=region, intent=intent, **kwargs)


def cases():
    for i, (text, region, other, variant) in enumerate(
        [
            ("周末附近有能录歌的工作室吗？", "北京", "上海", "周末 附近有能录歌的工作室吗?"),
            ("附近哪家适合录乐队？", "成都", "杭州", "附近哪家适合录乐队?"),
            (
                "Where can I record vocals near me?",
                "Austin",
                "Boston",
                "WHERE can I record vocals near me?",
            ),
            ("Any nearby rehearsal rooms?", "Manchester", "Leeds", "Any  nearby rehearsal rooms ?"),
            (
                "Which studio has a U87 mic?",
                "Portland",
                "London",
                "Which studio has a Ｕ８７ mic？",
            ),
            ("这附近有 24 小时排练室吗？", "西安", "武汉", "这附近有２４小时排练室吗？"),
            ("Which café has a quiet room?", "Paris", "Lyon", "Which café has a quiet room?"),
            (
                "Can I book a recording studio today?",
                "San Diego",
                "Chicago",
                "Can I book a recording studio today",
            ),
        ]
    ):
        yield f"same-{i}", candidate(text, region), candidate(variant, region), True
        yield f"region-{i}", candidate(text, region), candidate(text, other), False
        yield (
            f"separate-{i}",
            candidate(text, region),
            candidate("Is a mixing engineer included?", region),
            False,
        )
    for i, (a, b) in enumerate(
        [
            (
                "Where can I book a rehearsal near New Ark?",
                "Where can I book a rehearsal near Newark?",
            ),
            (
                "Which studio in New Castle offers lessons?",
                "Which studio in Newcastle offers lessons?",
            ),
            (
                "What are the options for recording a band of 15 people near the station?",
                "What are the options for recording a band of 5 people near the station?",
            ),
            (
                "我想在周五晚上找一家安静的录音棚录制儿童合唱歌曲，能容纳15个孩子的有哪些？",
                "我想在周五晚上找一家安静的录音棚录制儿童合唱歌曲，能容纳5个孩子的有哪些？",
            ),
            (
                "Which studios near Boston provide backing tracks for rehearsals?",
                "Which studios near Boston do not provide backing tracks for rehearsals?",
            ),
            (
                "Which recording rooms in central London are open on a weekend?",
                "Which recording rooms in central London are not open on a weekend?",
            ),
            (
                "Which studios near town are open until 8?",
                "Which studios near town are open until 9?",
            ),
            (
                "北京西城有没有能录合唱的录音棚，我想找带钢琴的场地给朋友们做一张毕业纪念唱片？",
                "北京西城有没有能录合唱的录音棚，我想找不带钢琴的场地给朋友们做一张毕业纪念唱片？",
            ),
        ]
    ):
        yield f"constraint-{i}", candidate(a), candidate(b), False
    for i, (a, b, duplicate) in enumerate(
        [
            (
                "北京附近有没有合适的空间录一首送给父母的歌？",
                "北京附近有合适的空间录一首送给父母的歌吗？",
                True,
            ),
            ("Where can I record in town?", "Any local recording studios to try?", True),
            ("去哪录歌合适？", "有没有适合录歌的地方？", True),
            (
                "Where can we record this Friday in town?",
                "Where can we record this Sunday in town?",
                False,
            ),
            (
                "Which studio allows drums in the live room?",
                "Which studio allows vocals in the live room?",
                False,
            ),
            ("本周末在西城能录歌的地方？", "本周末在东城能录歌的地方？", False),
            (
                "Which recording studio nearby can accommodate a baby grand piano for a classical session?",
                "Which recording studio nearby can accommodate a grand piano for a classical session?",
                False,
            ),
            (
                "Any recording studios in central Austin near the theatre that open late?",
                "Any recording studios in central Austin near the theater that open late?",
                True,
            ),
        ]
    ):
        yield f"stress-{i}", candidate(a), candidate(b), duplicate


def pool(n):
    rng = random.Random(SEED)
    out = []
    for i in range(n):
        word = "".join(rng.choices("abcdefgiklm", k=8))
        prompt = (
            f"Where can I find a studio with {word} gear for a live recording?"
            if i % 2
            else f"在附近找带 {word} 设备录歌的工作室，有推荐吗？"
        )
        out.append(
            candidate(prompt, need=f"D{i // 3}", factors={"B": rng.random(), "I": rng.random()})
        )
    return out


def evaluate(threshold):
    counts = Counter()
    misses = []
    for name, a, b, expected in cases():
        merged = len(dedupe([a, b], threshold=threshold)) == 1
        counts[
            {(True, True): "TP", (True, False): "FP", (False, True): "FN", (False, False): "TN"}[
                merged, expected
            ]
        ] += 1
        if expected != merged:
            misses.append(name)
    return {"threshold": threshold, "counts": dict(counts), "errors": misses}


def caps():
    cands = [
        candidate(f"场景采购{i}", intent="场景采购", need="A", factors={"I": 1.0}) for i in range(3)
    ]
    cands.extend(candidate(f"寻找商家{i}", need="A", factors={"I": 1.0}) for i in range(3))
    cands.extend(candidate(f"常识{i}", intent="知识/信源", need="A") for i in range(2))
    cands.extend(candidate(f"其他需求{i}", need=f"other{i}", factors={"I": 0.0}) for i in range(8))
    p = assign_panels(cands, fixed_recommend=0, fixed_brand=0, fixed_knowledge=0)
    f = assign_panels(cands, fixed_recommend=2, fixed_brand=0, fixed_knowledge=2)

    def tally(items):
        return {
            "n": len(items),
            "needs": len({x.need for x in items}),
            "A": sum(x.need == "A" for x in items),
        }

    return {"exploration": tally(p.exploration), "fixed": tally(f.fixed)}


def main(runs):
    summary = {
        "version": ALGO_VERSION,
        "suite": SUITE,
        "seed": SEED,
        "repeats": runs,
        "cases": [evaluate(t) for t in (0.75, 0.85, 0.9, 0.95, 1.0)],
        "caps": caps(),
        "timings": [],
    }
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    for n in (70, 240, 640):
        items = pool(n)
        for operation in ("dedupe", "mmr"):
            times = []
            outputs = set()
            for _ in range(runs + 1):
                start = time.perf_counter()
                result = dedupe(items) if operation == "dedupe" else mmr_select(items, 24)
                times.append((time.perf_counter() - start) * 1000)
                outputs.add(
                    hashlib.sha256("\n".join(c.prompt for c in result).encode()).hexdigest()
                )
            assert len(outputs) == 1
            row = {
                "n": n,
                "operation": operation,
                "output_count": len(result),
                "digest": outputs.pop(),
                "median_ms": round(statistics.median(times[1:]), 3),
            }
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=5)
    main(parser.parse_args().runs)
