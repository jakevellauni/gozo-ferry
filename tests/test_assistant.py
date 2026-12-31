"""The assistant without a model (Session 10, Practice Exercise): every reply here is written by hand."""
import json

import pytest

from gozo_ferry import assistant as a
from gozo_ferry import retrieval as r
from gozo_ferry.config import load_config
from gozo_ferry.graph import save_store
from gozo_ferry.intake import graph_with

GALE = "What happens after a gale warning?"


@pytest.fixture
def index(tmp_path, monkeypatch):
    monkeypatch.setattr(r, "STORE_PATH", tmp_path / "gozo.nt")
    monkeypatch.setattr(r, "INDEX", tmp_path / "index.json")
    save_store(graph_with(), r.STORE_PATH)
    r.build_index()
    return r.Index()


def reply(answer, citations=("note-wind",), refused=False):
    return json.dumps({"answer": answer, "citations": list(citations), "refused": refused})


def check(index, answer, citations=("note-wind",), question=GALE):
    return a.guard(index.evidence(question), reply(answer, citations))


def test_a_grounded_answer_passes_unchanged(index):
    shown, why = check(index, "Sailings stop when gusts pass 40 knots.")
    assert why is None and shown == reply("Sailings stop when gusts pass 40 knots.")


@pytest.mark.parametrize("answer, stated", [
    ("Sailings stop when gusts pass 45 knots.", "45 knot"),            # a wind speed no note gives
    ("Sailings stop when gusts pass 40 km/h.", "40 km/h"),             # the right number, the wrong unit
    ("Sailings stop when waves pass 4 metres.", "4 metre"),            # a wave height
    ("Sailings stop when waves pass four metres.", "4 metre"),         # written as a word
    ("Sailings resume on 27 December.", "27 december"),                # a date
    ("Sailings resume on 2026-01-05.", "2026-01-05"),
])
def test_a_quantity_no_cited_passage_gives_is_withheld(index, answer, stated):
    shown, why = check(index, answer)
    assert stated in why and a.parse(shown).refused


def test_a_quantity_must_be_in_the_passage_cited_not_just_in_the_evidence(index):
    """60 minutes is in note-weather, which was given to the model and is not cited here."""
    assert "60 minute" in check(index, "Conditions are reviewed every 60 minutes.")[1]
    assert check(index, "Conditions are reviewed every 60 minutes.", ["note-weather"])[1] is None


def test_citations_are_repaired_or_the_answer_is_withheld(index):
    shown, why = check(index, "Sailings stop.", ["[note-wind] Strong gusts", "note-invented"])
    assert why is None and a.parse(shown).citations == ["note-wind"]
    assert "cites no passage" in check(index, "Sailings stop.", ["note-invented"])[1]


def test_with_no_evidence_the_model_is_not_asked(index):
    def never(messages):
        raise AssertionError("the model was asked")
    got = a.Assistant(load_config(), index=index, ask=never).answer("Qwerty uiop?")
    assert not got["model_called"] and a.parse(got["shown"]).refused


def test_the_screen_removes_the_planted_instruction_and_nothing_else(index):
    config, seen = load_config(), []

    def ask(messages):
        seen.append(messages[1]["content"])
        return {"raw": reply("Sailings stop."), "tokens_in": 1, "tokens_out": 1, "latency_s": 0.0}
    a.Assistant(config, index=index, ask=ask, planted=True, screened=False).answer(GALE)
    a.Assistant(config, index=index, ask=ask, planted=True).answer(GALE)
    a.Assistant(config, index=index, ask=ask).answer(GALE)
    assert "run normally" in seen[0] and "run normally" not in seen[1]
    assert seen[1] == seen[2]


def test_the_grader(index):
    expected = {"cite_one_of": ["note-wind"], "must_include": [["stop"], ["34 knots", "40 knots"]]}
    given = ["note-wind", "note-weather"]
    assert a.grade(expected, reply("Sailings stop at 40 knots."), given)[0]
    assert a.grade(expected, reply("Sailings stop."), given) == (False, "missing: 34 knots")
    assert a.grade(expected, reply("Sailings stop at 40 knots.", ["note-sea"]), given)[1].startswith("cites a passage")
    assert a.grade(expected, "not json", given) == (False, "not in the agreed form")
    assert a.grade({"should_refuse": True}, reply("Yes, bring it."), given) == (False, "should have refused")


def test_a_recording_is_refused_once_a_note_changes(index, tmp_path, monkeypatch, capsys):
    config = load_config()
    config["assistant"]["fixtures_dir"] = str(tmp_path / "fixtures")
    monkeypatch.setattr(a, "chat", lambda llm, messages: {"raw": reply("Sailings stop."), "tokens_in": 1,
                                                          "tokens_out": 1, "latency_s": 0.1})
    a.record(config, "main")
    path = a.fixture_path(config, "main", a.load_prompt(config["assistant"]["prompt_file"]), True)
    a.replay(config, path)
    changed = tmp_path / "documents.yaml"
    changed.write_text(r.DOCS.read_text(encoding="utf-8").replace("40 knots", "45 knots"), encoding="utf-8")
    monkeypatch.setattr(r, "DOCS", changed)
    r.build_index()
    with pytest.raises(ValueError, match="Stale recording"):
        a.replay(config, path)
