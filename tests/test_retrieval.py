"""The evidence for a passenger's question (Session 9, Practice Exercise). The store and the index are built in a
temporary folder, from the same files make retrieval-index uses."""
import pytest

from gozo_ferry import retrieval as r
from gozo_ferry.graph import save_store
from gozo_ferry.intake import graph_with

GALE = "cancellation/2025-12-27/06-15/mgarr"


@pytest.fixture
def index(tmp_path, monkeypatch):
    monkeypatch.setattr(r, "STORE_PATH", tmp_path / "gozo.nt")
    monkeypatch.setattr(r, "INDEX", tmp_path / "index.json")
    save_store(graph_with(), r.STORE_PATH)
    r.build_index()
    return r.Index()


def ids(found):
    return [x["id"] for x in found]


def test_the_graph_finds_what_shares_no_word_with_the_question(index):
    question = "What happens after a gale warning?"
    assert index.retrieve(question, "vector") == []
    found = index.retrieve(question, "graph")
    assert ids(found) == ["note-wind", "note-weather"]
    assert found[1]["path"] == [["reason/wind", "broader", "reason/weather"]]


def test_text_finds_what_is_linked_to_nothing(index):
    question = "How do I get a refund for my ticket?"
    assert index.retrieve(question, "graph") == []
    found = index.retrieve(question, "hybrid")
    assert ids(found) == ["info-passengers"] and found[0]["route_used"] == "vector-fallback"


@pytest.mark.parametrize("name, entity", [("Imgarr", "port/mgarr"), ("MĠARR", "port/mgarr"),
                                          ("M/V Ramla", "vessel/ramla"), ("Ramla", "vessel/ramla")])
def test_other_spellings_link_to_the_same_thing(index, name, entity):
    assert [m["entity"] for m in r.link(f"Is {name} open?", index.names)] == [entity]


def test_a_name_with_two_meanings_is_reported_and_not_guessed(index):
    index.names[("ramla",)] = {r.GOZO["vessel/ramla"], r.GOZO["port/mgarr"]}
    assert r.link("Is Ramla late?", index.names)[0]["entity"] is None
    assert index.retrieve("Is Ramla late?", "graph") == []


def test_two_reasons_are_not_joined(index):
    assert index.retrieve("Is fog worse than a gale warning?", "graph") == []


def test_the_routes_on_the_reviewed_questions(index):
    results = r.evaluate(index)
    assert results["graph"]["recall_at_3"] == pytest.approx(0.8)
    assert results["vector"]["recall_at_3"] == pytest.approx(0.4)
    assert results["hybrid"]["recall_at_3"] == pytest.approx(1.0)


def test_claims(index):
    def status(s, p, o):
        return r.verify(index.g, s, p, o)["status"]
    assert status("cancellation/2025-12-27/07-15/cirkewwa", "reportedBy", "operator/xlendi-shipping") == "supported"
    assert status(GALE, "forReason", "reason/weather") == "supported"       # through wind
    assert status("cancellation/2025-01-13/10-45/cirkewwa", "reportedBy", "operator/xlendi-shipping") == "unknown"
    assert status(GALE, "forReason", "reason/technical") == "unknown"       # wind recorded; a fault is not ruled out
    assert status(GALE, "departsFrom", "port/cirkewwa") == "contradicted"   # the port is part of the key
    with pytest.raises(ValueError):
        status(GALE, "sailedWith", "vessel/ramla")


def test_a_changed_note_makes_the_index_stale(index, tmp_path, monkeypatch):
    changed = tmp_path / "documents.yaml"
    changed.write_text(r.DOCS.read_text(encoding="utf-8").replace("14 days", "21 days"), encoding="utf-8")
    monkeypatch.setattr(r, "DOCS", changed)
    with pytest.raises(ValueError, match="Stale index"):
        r.Index()
    r.build_index()
    r.Index()


def test_a_link_to_nothing_stops_the_build(index, tmp_path, monkeypatch):
    changed = tmp_path / "documents.yaml"
    changed.write_text(r.DOCS.read_text(encoding="utf-8").replace("reason/sea", "reason/tsunami"), encoding="utf-8")
    monkeypatch.setattr(r, "DOCS", changed)
    with pytest.raises(ValueError, match="Unknown linked entity"):
        r.build_index()
