"""The shapes, the ontology and a second operator's batch (Session 8, Practice Exercise)."""
import shutil
from pathlib import Path

import pandas as pd
import pytest
from rdflib import RDF, Graph
from rdflib.namespace import OWL, SH

from gozo_ferry import intake
from gozo_ferry.graph import GOZO, build_inputs
from gozo_ferry.knowledge import load_knowledge, load_schema

BATCH = "incoming/xlendi-shipping.csv"
PROPERTY_OF = {"DEPARTS_FROM": "departsFrom", "ON_VESSEL": "onVessel", "FOR_REASON": "forReason",
               "REPORTED_BY": "reportedBy", "IN_BATCH": "inBatch", "RECEIVED_FROM": "receivedFrom"}


@pytest.fixture(scope="module")
def kg():
    return load_knowledge()


def test_the_ontology_declares_the_schema():
    ontology = Graph().parse(intake.ONTOLOGY_PATH, format="turtle")
    schema = load_schema()
    classes = {str(c).removeprefix(str(GOZO)) for c in ontology.subjects(RDF.type, OWL.Class)}
    assert set(schema["classes"]) - {"Label"} <= classes          # a label is a literal, not a resource
    properties = {str(p).removeprefix(str(GOZO)) for p in ontology.subjects(RDF.type, OWL.ObjectProperty)}
    names = {r["name"] for r in schema["relationships"]} - {"BROADER", "MEANS"}   # these two are SKOS
    assert {PROPERTY_OF[n] for n in names} <= properties


def test_there_is_a_shape_for_every_class_of_the_schema():
    shapes = Graph().parse(intake.SHAPES_PATH, format="turtle")
    targets = {str(c).removeprefix(str(GOZO)) for c in shapes.objects(None, SH.targetClass)}
    assert targets == set(load_schema()["classes"]) - {"Label"}


def test_the_released_knowledge_conforms():
    assert intake.violations(intake.graph_with()) == []


def test_the_batch_as_received_fails_on_the_two_faulty_rows(kg):
    found = intake.violations(intake.graph_with(intake.as_received(BATCH, kg)))
    assert {(r, p) for r, p, _ in found} == {
        ("cancellation/2025-12-27/07-15/cirkewwa", "onVessel"),
        ("cancellation/2025-12-28/16-15/mgarr", "forReason"),
        ("cancellation/2025-12-28/16-15/mgarr", "recordedReason")}


def _only(rows, kg):
    from gozo_ferry.graph import add_knowledge
    return add_knowledge(Graph(), kg, rows)


def test_the_batch_conforms_after_the_reviewed_map_and_corrections(kg):
    rows = intake.corrected(BATCH, kg)
    assert len(rows) == 5
    assert intake.violations(_only(rows, kg)) == []


def test_a_vessel_the_operator_never_ran_conforms_and_is_still_refused(kg, tmp_path, monkeypatch):
    """MV Dwejra is a ship of the fleet, so every shape is satisfied. Only the charter list knows Xlendi Shipping never
    ran it."""
    rows = pd.read_csv(BATCH, dtype=str, keep_default_na=False)
    rows.loc[0, "vessel"] = "MV Dwejra"
    path = tmp_path / "batch.csv"
    rows.drop(index=[1, 2]).to_csv(path, index=False)
    assert intake.violations(_only(intake.as_received(path, kg), kg)) == []
    mapping = tmp_path / "map.csv"
    mapping.write_text(Path("kg/vessel_map.csv").read_text() + "xlendi-shipping,MV Dwejra,dwejra,\n")
    monkeypatch.setattr(intake, "MAP_PATH", mapping)
    monkeypatch.setattr(intake, "batch_of", lambda _: {"id": "test", "operator": "xlendi-shipping"})
    with pytest.raises(ValueError, match="no charter for: MV Dwejra on 2025-12-27"):
        intake.corrected(path, kg)


def test_an_unmapped_vessel_name_stops_the_plan(kg, tmp_path, monkeypatch):
    empty = tmp_path / "map.csv"
    empty.write_text("operator,operator_vessel,vessel_id,note\nxlendi-shipping,MV Calypso,calypso,\n")
    monkeypatch.setattr(intake, "MAP_PATH", empty)
    with pytest.raises(ValueError, match="M/V Ramla"):
        intake.corrected(BATCH, kg)


def test_accepting_twice_writes_once_and_a_fault_writes_nothing(kg, tmp_path, monkeypatch):
    target = tmp_path / "accepted.csv"
    empty = pd.DataFrame(columns=intake.ACCEPTED_COLUMNS)
    own_kg, linked = build_inputs()
    own = linked[linked["operator"] == ""]
    monkeypatch.setattr(intake, "build_inputs", lambda: (own_kg, own))
    monkeypatch.setattr(intake, "ACCEPTED_PATH", target)
    monkeypatch.setattr(intake, "load_accepted", lambda: intake.read_csv(target) if target.exists() else empty)
    # Without the corrections file the reason is still empty: refused, and nothing is written.
    copy = tmp_path / "xlendi-shipping.csv"
    shutil.copy(BATCH, copy)
    batch = intake.batch_of(BATCH)
    monkeypatch.setattr(intake, "batch_of", lambda _: batch)
    assert intake.accept(copy) == 1 and not target.exists()
    assert intake.accept(BATCH) == 0
    once = target.read_bytes()
    assert intake.accept(BATCH) == 0 and target.read_bytes() == once
    assert len(once.decode().splitlines()) == 6


def test_every_accepted_cancellation_is_traced_to_its_operator():
    g = intake.graph_with()
    accepted = intake.load_accepted()
    traced = set(g.subjects(GOZO.reportedBy, GOZO["operator/xlendi-shipping"]))
    assert len(accepted) == len(traced) == 5
    assert all(g.value(c, GOZO.inBatch) and g.value(c, GOZO.recordedVessel) for c in traced)
