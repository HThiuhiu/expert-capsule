from capsule import recall
from capsule.recall import BM25, Hit, Item, Retriever, check_citations, rrf, tokens, wilson


def _items():
    return [
        Item("E1", "event", "toan", "Task: chứng minh bất đẳng thức\nWanted: viết chứng minh từng bước", 100.0, "s1",
             gold_of=["TX-01"]),
        Item("E2", "event", "toan", "Task: giải phương trình bậc hai\nWanted: nêu điều kiện trước", 200.0, "s2"),
        Item("E3", "event", "toan", "Task: chứng minh định lý\nWanted: viết chứng minh từng bước, nêu định lý dùng",
             300.0, "s3", gold_of=["TX-01"]),
        Item("E4", "event", "swe", "Task: debug Python\nWanted: chạy test trước khi kết luận", 400.0, "s4"),
        Item("R:TX-01", "rule", "toan", "When chứng minh: viết từng bước"),
        Item("S:d1", "section", "toan", "Quy ước\nMọi chứng minh phải viết từng bước"),
    ]


class FakeReranker:
    def score(self, inst, pairs):
        return [1.0 if "Python" in d else 0.1 for _, d in pairs]


def test_tokens_add_bigrams_and_drop_noise():
    t = tokens("Chứng minh 2 bước, a")
    assert "chứng" in t and "chứng_minh" in t and "2" not in t and "a" not in t


def test_bm25_prefers_matching_doc():
    docs = [tokens("chứng minh từng bước"), tokens("debug python test")]
    s = BM25(docs).scores(tokens("chứng minh"), [0, 1])
    assert set(s) == {0}


def test_rrf_rewards_agreement():
    f = rrf([[1, 2, 3], [2, 1, 3]])
    assert f[1] == f[2] > f[3]


def test_pool_filters_time_session_domain():
    r = Retriever(_items())
    names = lambda idx: {r.items[i].id for i in idx}  # noqa: E731
    assert names(r.pool(before=300.0, exclude_sessions=frozenset({"s1"}))) == {"E2", "S:d1"}
    assert names(r.pool(domain="swe")) == {"E4"}
    assert names(r.pool(kinds=("event",), before=250.0)) == {"E1", "E2"}


def test_search_finds_precedent_and_reranks():
    r = Retriever(_items())
    hits = r.search("chứng minh từng bước cho định lý", k=3, kinds=("event",))
    assert hits[0].item.id == "E3"
    r.rr = FakeReranker()
    hits = r.search("chứng minh python", k=2, rerank_top=4, floor=0.5)
    assert [h.item.id for h in hits] == ["E4"]


def test_citation_guard():
    ok = {"answer": "Viết từng bước [E3].", "citations": ["E3"]}
    assert check_citations(ok, {"E3", "R:TX-01"})
    assert not check_citations({"answer": "Theo [E9].", "citations": []}, {"E3"})
    assert not check_citations({"answer": "x", "citations": ["E9"]}, {"E3"})


def test_ask_without_hits_does_not_guess():
    out = recall.ask(None, None, "việc gì đó", [])
    assert out["answer"] is None and "no precedent" in out["note"]


def test_evaluate_counts_hits_against_earlier_gold():
    r = Retriever(_items())
    q = [{"event": "E3", "query": "chứng minh định lý từng bước", "gold": ["E1"], "ts": 300.0, "session": "s3"}]
    res = recall.evaluate(r, q, methods=("bm25",))
    assert res["bm25"]["hit@1"] == 1.0 and res["n_queries"] == 1
    assert 0 < res["random_hit@5"] <= 1


def test_wilson_bounds():
    lo, hi = wilson(5, 10)
    assert 0.2 < lo < 0.5 < hi < 0.8
    assert isinstance(Hit(_items()[0], 1.0), Hit)
