from dataclasses import dataclass
from typing import Protocol

import numpy as np


class Encoder(Protocol):
    def encode(self, sentences: list[str], normalize_embeddings: bool = ...) -> np.ndarray: ...


@dataclass(frozen=True)
class Neighbour:
    category: str
    text: str
    score: float


@dataclass(frozen=True)
class SemanticVote:
    ranked: list[tuple[str, float]]
    neighbours: list[Neighbour]

    @property
    def top(self) -> tuple[str | None, float]:
        return self.ranked[0] if self.ranked else (None, 0.0)

    @property
    def margin(self) -> float:
        if len(self.ranked) < 2:
            return self.top[1]
        return self.ranked[0][1] - self.ranked[1][1]


def load_encoder(model_name: str) -> Encoder:
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(model_name, device="cpu")


class SemanticLayer:
    def __init__(self, encoder: Encoder, examples: list[tuple[str, str]]):
        self.encoder = encoder
        self.categories = [c for c, _ in examples]
        self.texts = [t for _, t in examples]
        self.matrix = (
            encoder.encode(self.texts, normalize_embeddings=True) if examples else np.zeros((0, 1), dtype=np.float32)
        )

    def classify(self, text: str) -> SemanticVote:
        if not self.texts:
            return SemanticVote([], [])
        vector = self.encoder.encode([text], normalize_embeddings=True)[0]
        sims = self.matrix @ vector
        best: dict[str, float] = {}
        for category, score in zip(self.categories, sims.tolist(), strict=True):
            if score > best.get(category, -1.0):
                best[category] = score
        ranked = sorted(best.items(), key=lambda item: item[1], reverse=True)
        order = np.argsort(-sims)[:3]
        neighbours = [Neighbour(self.categories[i], self.texts[i], float(sims[i])) for i in order]
        return SemanticVote(ranked, neighbours)
