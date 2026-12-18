import time
from dataclasses import dataclass

from .config import OUT_OF_SCOPE, Rules, Thresholds
from .keywords import KeywordLayer, KeywordVote
from .llm import Arbiter, LlmVote
from .semantic import Encoder, SemanticLayer, SemanticVote
from .text import strip_reply


@dataclass(frozen=True)
class Decision:
    category: str | None
    path: str
    auto: bool
    human: bool = False


def _human_hit(kw: KeywordVote, sem: SemanticVote, th: Thresholds, human: set[str]) -> str | None:
    for category in kw.candidates:
        if category in human:
            return category
    top_score = sem.top[1]
    for category, score in sem.ranked[:2]:
        if category in human and score >= th.t_low and top_score - score <= th.human_gap:
            return category
    return None


def _real(sem: SemanticVote) -> list[tuple[str, float]]:
    return [(c, v) for c, v in sem.ranked if c != OUT_OF_SCOPE]


def _arbiter_candidates(kw: KeywordVote, sem: SemanticVote, th: Thresholds) -> list[str]:
    ordered = list(kw.candidates) + [c for c, score in _real(sem)[:2] if score >= th.t_low]
    return list(dict.fromkeys(ordered))


def decide(
    kw: KeywordVote,
    sem: SemanticVote,
    th: Thresholds,
    human: set[str],
    arbiter: Arbiter | None = None,
    text: str = "",
) -> tuple[Decision, LlmVote | None]:
    sem_top, sem_score = sem.top
    s_vote = sem_top if sem_score >= th.t and sem.margin >= th.margin else None
    ambiguous = sem_score >= th.t and s_vote is None
    real = _real(sem)
    real_top, real_score = real[0] if real else (None, 0.0)
    k_cat = kw.category

    if k_cat and k_cat == s_vote:
        path = "both"
    elif k_cat and not s_vote:
        path = "keyword"
    elif s_vote and s_vote != OUT_OF_SCOPE and not kw.candidates:
        path = "semantic"
    elif kw.candidates or (real_score >= th.t_low and s_vote != OUT_OF_SCOPE):
        path = "conflict"
    else:
        path = "none"

    vetoed = _human_hit(kw, sem, th, human)
    if vetoed:
        return Decision(vetoed, path, auto=False, human=True), None

    if path == "both":
        return Decision(k_cat, "both", auto=True), None
    if path == "keyword" and kw.hits >= th.kw_min_hits and not ambiguous:
        return Decision(k_cat, "keyword", auto=True), None
    if path == "semantic" and sem_score >= th.t_strict:
        return Decision(s_vote, "semantic", auto=True), None

    guess = k_cat or (s_vote if s_vote != OUT_OF_SCOPE else None) or (real_top if real_score >= th.t_low else None)
    review_path = "none" if path == "none" else "conflict"
    candidates = _arbiter_candidates(kw, sem, th)
    if arbiter and len(candidates) > 1 and s_vote != OUT_OF_SCOPE and path != "none":
        vote = arbiter(text, candidates)
        if vote.category in candidates:
            return Decision(vote.category, "llm", auto=True), vote
        return Decision(guess, review_path, auto=False), vote
    return Decision(guess, review_path, auto=False), None


@dataclass(frozen=True)
class Result:
    keyword: KeywordVote
    semantic: SemanticVote
    llm: LlmVote | None
    decision: Decision
    keyword_ms: float
    semantic_ms: float


class Triage:
    def __init__(
        self,
        rules: Rules,
        encoder: Encoder,
        examples: list[tuple[str, str]],
        thresholds: Thresholds,
        arbiter: Arbiter | None = None,
    ):
        self.rules = rules
        self.encoder = encoder
        self.thresholds = thresholds
        self.arbiter = arbiter
        self.keyword_layer = KeywordLayer(rules.keywords())
        self.semantic_layer = SemanticLayer(encoder, examples)

    def reload(self, examples: list[tuple[str, str]]) -> None:
        self.semantic_layer = SemanticLayer(self.encoder, examples)

    def classify(self, text: str, use_arbiter: bool = True) -> Result:
        main = strip_reply(text)
        started = time.perf_counter()
        kw = self.keyword_layer.classify(main)
        keyword_ms = (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        sem = self.semantic_layer.classify(main)
        semantic_ms = (time.perf_counter() - started) * 1000
        hidden = main != text and next(
            (c for c in self.keyword_layer.classify(text).candidates if c in self.rules.human_keys), None
        )
        decision, vote = decide(
            kw,
            sem,
            self.thresholds,
            self.rules.human_keys,
            self.arbiter if use_arbiter and not hidden else None,
            main,
        )
        if hidden and not decision.human:
            decision = Decision(hidden, decision.path, auto=False, human=True)
        return Result(kw, sem, vote, decision, keyword_ms, semantic_ms)
