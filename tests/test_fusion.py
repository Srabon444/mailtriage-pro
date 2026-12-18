from mailtriage.config import Thresholds
from mailtriage.fusion import decide
from mailtriage.keywords import KeywordLayer, KeywordVote
from mailtriage.llm import LlmVote
from mailtriage.semantic import SemanticVote

TH = Thresholds(t=0.5, t_low=0.35, t_strict=0.6, margin=0.05, human_gap=0.05, kw_min_hits=2)
HUMAN = {"complaint"}


def kw(category=None, hits=0, candidates=None):
    return KeywordVote(category, hits, candidates or {})


def sem(*ranked):
    return SemanticVote(list(ranked), [])


def test_both_layers_agree_answers_automatically():
    d, _ = decide(
        kw("loan_inquiry", 1, {"loan_inquiry": ["loan"]}), sem(("loan_inquiry", 0.7), ("card_issue", 0.3)), TH, HUMAN
    )
    assert (d.category, d.path, d.auto) == ("loan_inquiry", "both", True)


def test_keyword_alone_needs_enough_hits():
    strong = kw("statement_request", 2, {"statement_request": ["statement", "transaction history"]})
    weak = kw("statement_request", 1, {"statement_request": ["statement"]})
    low = sem(("statement_request", 0.3), ("card_issue", 0.2))
    assert decide(strong, low, TH, HUMAN)[0].auto
    assert not decide(weak, low, TH, HUMAN)[0].auto


def test_semantic_alone_needs_strict_score_and_no_keyword_hit():
    assert decide(kw(), sem(("card_issue", 0.65), ("loan_inquiry", 0.3)), TH, HUMAN)[0].path == "semantic"
    assert not decide(kw(), sem(("card_issue", 0.55), ("loan_inquiry", 0.3)), TH, HUMAN)[0].auto


def test_disagreement_goes_to_review():
    d, _ = decide(
        kw("loan_inquiry", 2, {"loan_inquiry": ["loan", "emi"]}),
        sem(("statement_request", 0.7), ("loan_inquiry", 0.4)),
        TH,
        HUMAN,
    )
    assert (d.path, d.auto) == ("conflict", False)


def test_ambiguous_semantic_blocks_keyword_alone():
    vote = kw("loan_inquiry", 2, {"loan_inquiry": ["loan", "emi"]})
    d, _ = decide(vote, sem(("statement_request", 0.55), ("account_opening", 0.53)), TH, HUMAN)
    assert not d.auto


def test_out_of_scope_vote_stops_keyword_auto_reply():
    vote = kw("account_opening", 2, {"account_opening": ["savings account", "new account"]})
    d, _ = decide(vote, sem(("other", 0.7), ("account_opening", 0.4)), TH, HUMAN)
    assert (d.path, d.auto) == ("conflict", False)


def test_nothing_confident_is_none():
    d, _ = decide(kw(), sem(("other", 0.8), ("loan_inquiry", 0.2)), TH, HUMAN)
    assert (d.category, d.path, d.auto) == (None, "none", False)


def test_complaint_keyword_in_a_tie_vetoes_auto_reply():
    tie = kw(None, 1, {"statement_request": ["statement"], "complaint": ["unacceptable"]})
    d, _ = decide(tie, sem(("statement_request", 0.9), ("loan_inquiry", 0.2)), TH, HUMAN)
    assert (d.category, d.human, d.auto) == ("complaint", True, False)


def test_complaint_close_second_on_semantic_vetoes():
    d, _ = decide(kw(), sem(("card_issue", 0.62), ("complaint", 0.6)), TH, HUMAN)
    assert d.human
    d, _ = decide(kw(), sem(("card_issue", 0.8), ("complaint", 0.5)), TH, HUMAN)
    assert not d.human


def test_llm_can_only_pick_between_layer_candidates():
    seen = []

    def arbiter(text, candidates):
        seen.append(candidates)
        return LlmVote("statement_request", 5.0)

    vote = kw("loan_inquiry", 1, {"loan_inquiry": ["loan"]})
    d, llm = decide(vote, sem(("statement_request", 0.7), ("loan_inquiry", 0.45)), TH, HUMAN, arbiter, "x")
    assert seen == [["loan_inquiry", "statement_request"]]
    assert (d.category, d.path, d.auto, llm.ms) == ("statement_request", "llm", True, 5.0)


def test_llm_answer_outside_candidates_goes_to_review():
    vote = kw("loan_inquiry", 1, {"loan_inquiry": ["loan"]})
    d, _ = decide(
        vote,
        sem(("statement_request", 0.7), ("loan_inquiry", 0.45)),
        TH,
        HUMAN,
        lambda t, c: LlmVote(None, 1.0),
        "x",
    )
    assert (d.path, d.auto) == ("conflict", False)


def test_llm_never_overrides_complaint():
    calls = []
    vote = kw(None, 1, {"loan_inquiry": ["loan"], "complaint": ["disappointed"]})
    d, _ = decide(vote, sem(("loan_inquiry", 0.7), ("card_issue", 0.2)), TH, HUMAN, lambda t, c: calls.append(c), "x")
    assert d.human and not calls


def test_keyword_layer_counts_distinct_phrases_and_word_boundaries():
    layer = KeywordLayer({"statement_request": ["statement", "bank statement"], "loan_inquiry": ["loan", "emi"]})
    vote = layer.classify("Please send my BANK STATEMENT")
    assert (vote.category, vote.hits) == ("statement_request", 1)
    assert layer.classify("I love remitting money to family").category is None
    assert layer.classify("statement about my loan").category is None


def test_llm_is_not_asked_when_semantic_layer_says_out_of_scope_or_one_candidate():
    called = []
    vote = kw("statement_request", 1, {"statement_request": ["statement"]})
    for semantic in (sem(("other", 0.6), ("statement_request", 0.41)), sem(("statement_request", 0.4), ("other", 0.2))):
        d, llm = decide(vote, semantic, TH, HUMAN, lambda t, c: called.append(c), "x")
        assert (d.auto, llm) == (False, None)
    assert called == []
