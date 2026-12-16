"""离线可测的配对核心。先求同版本、同入口、同配置的共同有效单元，再归并到问题。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import replace

from geo.metrics.core import SampleRecord, known_mention

VERSION = "paired-2"


def _key(r: SampleRecord) -> tuple:
    return (
        r.prompt_revision_id,
        r.surface_key,
        r.connection_id,
        r.config_id,
        r.replicate_index,
        r.observed_model,
        r.observed_search,
        r.observed_region,
        r.judge_version,
    )


def align_mentions(baseline, retest, revisions: set[str], names: list[str]):
    """Project v1/v2 mentions onto one rule for otherwise identical live cells.

    Never rewrite the original judgment or infer a recommendation. Both sides
    use the same frozen names. Ambiguous duplicates remain unknown.
    """
    from geo.evaluation.judge import JUDGE_VERSION, find_mention

    panels = [list(baseline), list(retest)]
    index = []
    for panel in panels:
        positions = {}
        for i, row in enumerate(panel):
            if row.prompt_revision_id not in revisions or row.intent_group == "brand":
                continue
            key = _key(row)[:-1]  # All matching fields except the judgment version.
            positions[key] = None if key in positions else i
        index.append(positions)
    stats = {
        "rejudged": 0,
        "mention_changed": 0,
        "judge_version": JUDGE_VERSION,
        "method": "paired_mention_v1_to_v2",
        "model_calls": 0,
        "current_changed": 0,
    }
    for key in index[0].keys() & index[1].keys():
        i, j = index[0][key], index[1][key]
        if i is None or j is None:
            continue
        a, b = panels[0][i], panels[1][j]
        if JUDGE_VERSION != "judge-v2" or (a.judge_version, b.judge_version) not in (
            ("judge-v1", "judge-v2"),
            ("judge-v2", "judge-v1"),
        ):
            continue
        if not all(
            known_mention(r) and r.answer_text.strip() and not r.judgment.get("refused")
            for r in (a, b)
        ):
            continue
        for panel, pos, r in ((panels[0], i, a), (panels[1], j, b)):
            mention = find_mention(r.answer_text, names) is not None
            if r.judge_version != JUDGE_VERSION:
                stats["rejudged"] += 1
                stats["mention_changed"] += int(r.mention != mention)
            else:
                stats["current_changed"] += int(r.mention != mention)
            panel[pos] = replace(r, judge_version=JUDGE_VERSION, mention=mention)
    return *panels, stats


def _cells(rows: list[SampleRecord], ids: set[str], surface: str) -> dict:
    cells = {}
    for r in rows:
        if r.prompt_revision_id not in ids or r.surface_key != surface:
            continue
        k = _key(r)
        # Duplicated identifiers have no deterministic experimental pairing.
        cells[k] = (
            r.mention if k not in cells and r.intent_group != "brand" and known_mention(r) else None
        )
    return cells


def matched_panel(
    baseline: list[SampleRecord], retest: list[SampleRecord], revisions: set[str], surface: str
) -> dict:
    a = _cells(baseline, revisions, surface)
    b = _cells(retest, revisions, surface)
    pairs = defaultdict(list)
    for key in a.keys() & b.keys():
        if a[key] is not None and b[key] is not None:
            pairs[key[0]].append((a[key], b[key]))
    # A revision remains one unit, even if a platform was asked several times.
    transitions = {}
    room = 0
    before = after = paired_cells = 0
    for revision in sorted(revisions):
        obs = pairs[revision]
        if not obs:
            transitions[revision] = "unknown"
            continue
        n0, n1 = sum(x for x, _ in obs), sum(y for _, y in obs)
        before += n0
        after += n1
        paired_cells += len(obs)
        room += n0 == 0
        transitions[revision] = (
            "improved" if not n0 and n1 else "worsened" if n0 and not n1 else "same"
        )

    counts = Counter(transitions.values())
    known = len(revisions) - counts["unknown"]
    # Include wholly missing revisions. A configuration change leaves two
    # unpaired keys, never a known improvement or a negative response.
    union = a.keys() | b.keys()
    eligible = len(union) + len(revisions - {k[0] for k in union})
    summary = {
        "eligible_n": eligible,
        "known_n": paired_cells,
        "unknown_n": eligible - paired_cells,
    }
    return {
        "paired_known": known,
        "room_to_improve": room,
        "improved": counts["improved"],
        "worsened": counts["worsened"],
        "unknown_pairs": counts["unknown"],
        "transitions": transitions,
        "baseline": {**summary, "positive_n": before},
        "retest": {**summary, "positive_n": after},
        "net_change": (counts["improved"] - counts["worsened"]) / known if known else None,
    }


def contrast(baseline, retest, treated: set[str], control: set[str], surfaces: set[str]) -> dict:
    strata = {}
    for key in sorted(surfaces):
        t = matched_panel(baseline, retest, treated, key)
        c = matched_panel(baseline, retest, control, key)
        # A descriptive difference of changes. Parallel trends and lack of
        # spillovers cannot be established from these two measurements.
        delta = None
        if t["net_change"] is not None and c["net_change"] is not None and not treated & control:
            delta = t["net_change"] - c["net_change"]
        strata[key] = {"treated": t, "control": c, "difference_in_changes": delta}

    if len(strata) == 1:
        single = next(iter(strata.values()))
        main, ctrl = single["treated"], single["control"]
    else:
        # Scalar legacy fields cannot express multiple populations.
        main = matched_panel([], [], treated, "")
        ctrl = matched_panel([], [], control, "")
    return {
        "version": VERSION,
        "surfaces": sorted(surfaces),
        "by_surface": strata,
        "baseline": main["baseline"],
        "retest": main["retest"],
        "paired": {
            **{
                k: main[k]
                for k in (
                    "paired_known",
                    "room_to_improve",
                    "improved",
                    "worsened",
                    "unknown_pairs",
                )
            },
            "control_room": ctrl["room_to_improve"],
            "control_improved": ctrl["improved"],
            "control_worsened": ctrl["worsened"],
        },
    }
