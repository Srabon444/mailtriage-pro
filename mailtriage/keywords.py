import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class KeywordVote:
    category: str | None
    hits: int
    candidates: dict[str, list[str]] = field(default_factory=dict)


def _without_contained(phrases: list[str]) -> list[str]:
    return [p for p in phrases if not any(p != q and p in q for q in phrases)]


class KeywordLayer:
    def __init__(self, keywords: dict[str, list[str]]):
        self.patterns = {
            category: [(phrase, re.compile(rf"\b{re.escape(phrase.lower())}\b", re.ASCII)) for phrase in phrases]
            for category, phrases in keywords.items()
        }

    def classify(self, text: str) -> KeywordVote:
        lowered = text.lower()
        candidates = {}
        for category, patterns in self.patterns.items():
            matched = _without_contained([phrase for phrase, rx in patterns if rx.search(lowered)])
            if matched:
                candidates[category] = matched
        if not candidates:
            return KeywordVote(None, 0)
        best = max(len(m) for m in candidates.values())
        leaders = [c for c, m in candidates.items() if len(m) == best]
        return KeywordVote(leaders[0] if len(leaders) == 1 else None, best, candidates)
