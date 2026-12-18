import argparse
import csv
import itertools
import json
import math
import statistics
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from . import db
from .config import OUT_OF_SCOPE, ROOT, THRESHOLDS_FILE, Rules, Thresholds, load_rules, load_settings, load_thresholds
from .fusion import Decision, decide
from .keywords import KeywordLayer, KeywordVote
from .llm import make_arbiter
from .semantic import SemanticLayer, SemanticVote, load_encoder

LEAK_SIMILARITY = 0.9
MIN_PRECISION_LOWER_BOUND = 0.90


def read(path: Path) -> list[tuple[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        return [(row["text"], row["label"]) for row in csv.DictReader(fh)]


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def score(decisions: list[Decision], labels: list[str], human: set[str]) -> dict:
    auto = correct = caught = 0
    for d, label in zip(decisions, labels, strict=True):
        if d.auto:
            auto += 1
            correct += d.category == label
        if label in human and (d.human or not d.auto):
            caught += 1
    n = len(labels)
    return {
        "auto": auto,
        "correct": correct,
        "wrong": auto - correct,
        "precision": correct / auto if auto else 0.0,
        "ci": wilson(correct, auto),
        "coverage": auto / n if n else 0.0,
        "human_caught": caught,
    }


def single_layer(category: str | None, human: set[str], vetoed: bool) -> Decision:
    if vetoed or category in human:
        return Decision(category, "none", auto=False, human=True)
    return Decision(category, "none", auto=category is not None)


def tune(votes: list[tuple[KeywordVote, SemanticVote]], labels: list[str], human: set[str]) -> Thresholds:
    best, best_key = Thresholds(), None
    human_total = sum(label in human for label in labels)
    grid = itertools.product(
        [round(0.30 + 0.02 * i, 2) for i in range(21)],
        [0.30, 0.35, 0.40],
        [0.0, 0.02, 0.04, 0.06, 0.08],
        [0.0, 0.05, 0.10],
        [1, 2],
    )
    for t, t_low, margin, gap, hits in grid:
        if t_low > t:
            continue
        for t_strict in [round(t + 0.02 * i, 2) for i in range(int((0.80 - t) / 0.02) + 1)]:
            th = Thresholds(t=t, t_low=t_low, t_strict=t_strict, margin=margin, human_gap=gap, kw_min_hits=hits)
            m = score([decide(k, s, th, human)[0] for k, s in votes], labels, human)
            if m["ci"][0] < MIN_PRECISION_LOWER_BOUND or m["human_caught"] < human_total:
                continue
            key = (m["coverage"], m["precision"], t, t_strict)
            if best_key is None or key > best_key:
                best, best_key = th, key
    return best


def compute(
    keyword: KeywordLayer,
    semantic: SemanticLayer,
    rows: list[tuple[str, str]],
) -> tuple[list[tuple[KeywordVote, SemanticVote]], list[float], list[float]]:
    votes, kw_ms, sem_ms = [], [], []
    for text, _ in rows:
        started = time.perf_counter()
        k = keyword.classify(text)
        kw_ms.append((time.perf_counter() - started) * 1000)
        started = time.perf_counter()
        s = semantic.classify(text)
        sem_ms.append((time.perf_counter() - started) * 1000)
        votes.append((k, s))
    return votes, kw_ms, sem_ms


def evaluate(
    rules: Rules,
    votes: list[tuple[KeywordVote, SemanticVote]],
    labels: list[str],
    th: Thresholds,
    arbiter: Callable | None,
    texts: list[str],
) -> tuple[dict, list[float]]:
    human = rules.human_keys
    strategies: dict[str, list[Decision]] = {
        "Keyword only": [single_layer(k.category, human, any(c in human for c in k.candidates)) for k, _ in votes],
        "Semantic only": [
            single_layer(
                s.top[0] if s.top[1] >= th.t and s.margin >= th.margin and s.top[0] != OUT_OF_SCOPE else None,
                human,
                any(c in human and v >= th.t_low and s.top[1] - v <= th.human_gap for c, v in s.ranked[:2]),
            )
            for _, s in votes
        ],
        "Fused (keyword + semantic)": [decide(k, s, th, human)[0] for k, s in votes],
    }
    llm_ms: list[float] = []
    if arbiter:
        decisions = []
        for (k, s), text in zip(votes, texts, strict=True):
            d, vote = decide(k, s, th, human, arbiter, text)
            if vote:
                llm_ms.append(vote.ms)
            decisions.append(d)
        strategies["Fused + LLM tie-break"] = decisions

    names = [*rules.categories, "other"]
    confusion = {r: dict.fromkeys(names, 0) for r in names}
    for d, label in zip(strategies["Fused (keyword + semantic)"], labels, strict=True):
        predicted = d.category if d.category in rules.categories else "other"
        confusion[label][predicted] += 1
    return {
        "n": len(labels),
        "human_total": sum(label in human for label in labels),
        "labels": names,
        "confusion": confusion,
        "strategies": {name: score(ds, labels, human) for name, ds in strategies.items()},
    }, llm_ms


def main() -> None:
    parser = argparse.ArgumentParser(description="Tune on data/dev.csv, report on data/test.csv")
    parser.add_argument("--tune", action="store_true", help="search thresholds on dev and save thresholds.json")
    parser.add_argument("--llm", action="store_true", help="also run the LLM tie-break (needs LLM_URL)")
    args = parser.parse_args()

    settings = load_settings()
    rules = load_rules()
    encoder = load_encoder(settings.model_name)
    keyword = KeywordLayer(rules.keywords())
    semantic = SemanticLayer(encoder, rules.seed_examples())

    dev = read(ROOT / "data" / "dev.csv")
    if args.tune:
        dev_votes, _, _ = compute(keyword, semantic, dev)
        th = tune(dev_votes, [label for _, label in dev], rules.human_keys)
        THRESHOLDS_FILE.write_text(json.dumps(asdict(th), indent=2) + "\n")
        print(f"thresholds saved: {asdict(th)}")
    th = load_thresholds()

    test_all = read(ROOT / "data" / "test.csv")
    all_votes, kw_ms, sem_ms = compute(keyword, semantic, test_all)
    keep = [i for i, (_, s) in enumerate(all_votes) if not s.neighbours or s.neighbours[0].score < LEAK_SIMILARITY]
    test = [test_all[i] for i in keep]
    votes = [all_votes[i] for i in keep]
    arbiter = make_arbiter(settings, rules) if args.llm else None
    metrics, llm_ms = evaluate(rules, votes, [label for _, label in test], th, arbiter, [t for t, _ in test])
    metrics["excluded"] = len(test_all) - len(test)
    metrics["latency"] = {
        "keyword": {"p50": percentile(kw_ms, 0.5), "p95": percentile(kw_ms, 0.95)},
        "semantic": {"p50": percentile(sem_ms, 0.5), "p95": percentile(sem_ms, 0.95)},
    }
    if llm_ms:
        metrics["latency"]["llm (conflicts only)"] = {"p50": percentile(llm_ms, 0.5), "p95": percentile(llm_ms, 0.95)}
        metrics["llm_calls"] = len(llm_ms)

    model = settings.model_name.rsplit("/", 1)[-1] + (f" + {settings.llm_model}" if arbiter else "")
    conn = db.connect(settings.db_path)
    db.init(conn)
    conn.execute(
        "INSERT INTO eval_runs (created_at, model, thresholds, metrics) VALUES (?, ?, ?, ?)",
        (db.now(), model, json.dumps(asdict(th)), json.dumps(metrics)),
    )

    print(
        f"\ntest set: {metrics['n']} emails ({metrics['excluded']} near-seed copies dropped), thresholds {asdict(th)}\n"
    )
    print("| Strategy | Auto-reply precision (95% CI) | Coverage | Wrong auto replies | Complaints to a person |")
    print("| --- | --- | --- | --- | --- |")
    for name, m in metrics["strategies"].items():
        lo, hi = m["ci"]
        print(
            f"| {name} | {m['precision']:.1%} ({lo:.0%} to {hi:.0%}) | {m['coverage']:.1%} | {m['wrong']} |"
            f" {m['human_caught']} / {metrics['human_total']} |"
        )
    print()
    for layer, lat in metrics["latency"].items():
        print(f"{layer}: p50 {lat['p50']:.1f} ms, p95 {lat['p95']:.1f} ms")
    if llm_ms:
        share = len(llm_ms) / metrics["n"]
        print(f"llm calls: {len(llm_ms)} of {metrics['n']} ({share:.0%}), mean {statistics.mean(llm_ms):.0f} ms")


if __name__ == "__main__":
    main()
