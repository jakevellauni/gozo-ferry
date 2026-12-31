"""Taking in cancellations from another operator (Session 8, Stages 18 and 19, Practice Exercise).

    gozo-intake validate  check every resource against kg/shapes.ttl; with --batch, the batch as received, in memory;
                          with --corrected too, the batch after the reviewed map and corrections
    gozo-intake infer     what a reasoner adds to the knowledge graph, given kg/ontology.ttl
    gozo-intake plan      row by row, what would be accepted from a batch
    gozo-intake accept    write the accepted cancellations to kg/accepted_cancellations.csv; safe to run again
    gozo-intake source    which operator reported each accepted cancellation, read from the store

Four files decide what is accepted, and each is changed only through a pull request:
    kg/vessel_map.csv                  which vessel of the fleet each of the operator's vessel names means
    kg/operators.yaml                  the operators, their batches, and the vessels each has on charter
    incoming/<batch>.corrections.csv   the values a person corrected, with the reason for each
    kg/shapes.ttl                      what every cancellation must have
The operator's own log, data/gozo_operations_2025.csv, is never written to.
"""
import argparse
import csv
import os
import sys
from pathlib import Path

import pandas as pd
from rdflib import RDF, RDFS, Graph
from rdflib.namespace import OWL, SH, SKOS

from gozo_ferry.graph import GOZO, STORE_PATH, add_knowledge, build_inputs, open_store
from gozo_ferry.knowledge import (ACCEPTED_COLUMNS, ACCEPTED_PATH, cancellation_key, labels, load_accepted,
                                  load_knowledge, load_operators)
from gozo_ferry.logging_setup import setup_logging

ONTOLOGY_PATH = Path("kg/ontology.ttl")
SHAPES_PATH = Path("kg/shapes.ttl")
MAP_PATH = Path("kg/vessel_map.csv")


def read_csv(path):
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def batch_of(path):
    """The entry in kg/operators.yaml for a batch file."""
    for batch in load_operators()["batches"]:
        if Path(batch["file"]) == Path(path):
            return batch
    raise ValueError(f"{path} is not a batch in kg/operators.yaml: add it there first.")


def link_batch(rows, kg, vessel_of):
    """Attach a port, a vessel and a reason to each row where one is known. Unlike link_log this does not stop at a
    row that cannot be linked: the row goes into the graph without the link, and the shapes report it by name."""
    linked = rows.assign(port_id=rows["departure"].map(labels(kg.ports)),
                         reason_id=rows["reason"].map(labels(kg.reasons)), vessel_id=rows["vessel"].map(vessel_of))
    unknown = sorted(linked.loc[linked["port_id"].isna(), "departure"].unique())
    if unknown:   # the port is part of the key, so without one the row has no name to report it by
        raise ValueError(f"departures with no match in kg/ports.yaml: {unknown}")
    linked["cancellation_id"] = [cancellation_key(*r) for r in linked[["date", "time", "port_id"]].values]
    return linked


def as_received(path, kg):
    """The batch as the operator sent it: a vessel is known only if it is written as the fleet writes it."""
    return link_batch(read_csv(path), kg, {v["name"]: vid for vid, v in kg.vessels.items()})


def corrected(path, kg):
    """The batch after the reviewed corrections and the reviewed vessel map, with its operator and batch."""
    batch = batch_of(path)
    rows = read_csv(path)
    rows["corrected"] = ""
    fixes = Path(path).with_suffix(".corrections.csv")
    if fixes.exists():
        for c in read_csv(fixes).itertuples():
            rows.loc[int(c.row) - 1, [c.field, "corrected"]] = [c.value, c.field]
    mapping = read_csv(MAP_PATH)
    mapping = mapping[mapping["operator"] == batch["operator"]]
    vessel_of = dict(zip(mapping["operator_vessel"], mapping["vessel_id"]))
    unmapped = sorted(set(rows["vessel"]) - set(vessel_of))
    if unmapped:
        raise ValueError(f"vessel names with no entry in {MAP_PATH}: {unmapped}")
    linked = link_batch(rows, kg, vessel_of).assign(operator=batch["operator"], batch=batch["id"])
    charter = next(o["vessels"] for o in load_operators()["operators"] if o["id"] == batch["operator"])
    never_ran = linked[~linked["vessel_id"].isin(charter)]
    if len(never_ran):
        raise ValueError(f"{batch['operator']} has no charter for: "
                         + "; ".join(f"{r.vessel} on {r.date} at {r.time}" for r in never_ran.itertuples()))
    return linked


def graph_with(rows=None):
    """The knowledge graph built in memory, with rows added if given. Nothing is written. A row given here takes the
    place of the same cancellation if it has been accepted, so a batch can still be checked as it was received."""
    kg, linked = build_inputs()
    if rows is not None:
        linked = linked[~linked["cancellation_id"].isin(rows["cancellation_id"])]
        linked = pd.concat([linked, rows], ignore_index=True)
    return add_knowledge(Graph(), kg, linked)


def short(term):
    text = str(term)
    for prefix in (str(GOZO), str(SKOS), str(RDF), str(RDFS), str(OWL)):
        text = text.removeprefix(prefix)
    return text


def violations(g):
    """What does not conform to the shapes, as sorted (resource, property, message)."""
    from pyshacl import validate as shacl_validate
    _, report, _ = shacl_validate(g, shacl_graph=Graph().parse(SHAPES_PATH, format="turtle"), inference="none")
    return sorted((short(report.value(r, SH.focusNode)), short(report.value(r, SH.resultPath) or ""),
                   str(report.value(r, SH.resultMessage))) for r in report.subjects(RDF.type, SH.ValidationResult))


def validate(path=None, after_review=False):
    rows = None
    if path:
        kg = load_knowledge()
        rows = corrected(path, kg) if after_review else as_received(path, kg)
    g = graph_with(rows)
    found = violations(g)
    what = f"kg/ with {path}{' after review' if after_review else ', as received'}" if path else "kg/"
    print(f"{what}: {len(g)} triples checked against {SHAPES_PATH}")
    print(f"conforms: {'no' if found else 'yes'}; {len(found)} violations in {len({f[0] for f in found})} resources")
    for resource, path_, message in found:
        print(f"  {resource:<42} {path_:<15} {message}")
    return 1 if found else 0


def infer():
    """What the OWL 2 RL rules, which include those of RDFS, add about the ferry's own resources."""
    from owlrl import DeductiveClosure, OWLRL_Semantics
    g = graph_with()
    ontology = Graph().parse(ONTOLOGY_PATH, format="turtle")
    stated, declared = set(g), set(ontology.subjects())
    closed = Graph()
    for triple in list(g) + list(ontology):
        closed.add(triple)
    DeductiveClosure(OWLRL_Semantics).expand(closed)
    added = {(s, p, o) for s, p, o in closed if (s, p, o) not in stated and s not in declared
             and str(s).startswith(str(GOZO))
             and (str(p).startswith(str(GOZO)) or (p == RDF.type and str(o).startswith((str(GOZO), str(SKOS)))))}
    print(f"stated: {len(stated)} triples; added by the reasoner about the ferry's resources: {len(added)}")
    for triple in sorted(added):
        print("  " + " ".join(short(t) for t in triple))
    print("A reasoner adds statements. It does not report an error.")
    return 0


def show(rows):
    print(f"{'cancellation':<28} {'operator writes':<16} {'vessel':<9} {'reason':<16} corrected")
    for r in rows.itertuples():
        print(f"{r.cancellation_id:<28} {r.vessel:<16} {r.vessel_id:<9} {r.reason or '(empty)':<16} {r.corrected}")


def accept(path):
    """Write the accepted cancellations. Nothing is written unless the result conforms to the shapes, and a row
    already accepted is not written twice."""
    kg = load_knowledge()
    rows = corrected(path, kg)
    show(rows)
    _, linked = build_inputs()
    accepted = load_accepted()
    done = rows["cancellation_id"].isin(accepted["cancellation_id"])
    clash = rows[~done & rows["cancellation_id"].isin(linked["cancellation_id"])]
    if len(clash):
        raise ValueError(f"already in the ferry's own log: {sorted(clash['cancellation_id'])}")
    new = rows[~done]
    found = violations(graph_with(new))
    if found:
        print(f"Not accepted: the result does not conform to {SHAPES_PATH}.", file=sys.stderr)
        for resource, _, message in found:
            print(f"  {resource}: {message}", file=sys.stderr)
        return 1
    if len(new):
        fresh = not ACCEPTED_PATH.exists()
        with open(ACCEPTED_PATH, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            if fresh:
                writer.writerow(ACCEPTED_COLUMNS)
            writer.writerows(new[ACCEPTED_COLUMNS].values)
    print(f"{len(new)} cancellations written to {ACCEPTED_PATH}; {int(done.sum())} were there already")
    return 0


SOURCE_QUERY = """
PREFIX gozo: <https://ari3217.example.org/gozo/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?c ?operator ?received ?written WHERE {
  ?c gozo:reportedBy/rdfs:label ?operator ; gozo:inBatch/gozo:received ?received ; gozo:recordedVessel ?written .
} ORDER BY ?c
"""


def source():
    if not STORE_PATH.exists():
        print(f"No store yet at {STORE_PATH}: run make kg-check first.", file=sys.stderr)
        return 1
    rows = list(open_store().query(SOURCE_QUERY))
    print(f"{'cancellation':<42} {'reported by':<16} {'received':<11} operator writes")
    for r in rows:
        print(f"{short(r.c):<42} {str(r.operator):<16} {str(r.received):<11} {r.written}")
    print(f"{len(rows)} cancellations reported by another operator")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Taking in cancellations from another operator.")
    parser.add_argument("command", choices=["validate", "infer", "plan", "accept", "source"])
    parser.add_argument("--batch", help="a batch listed in kg/operators.yaml")
    parser.add_argument("--corrected", action="store_true", help="validate the batch after the map and corrections")
    args = parser.parse_args(argv)
    setup_logging(os.environ.get("LOG_LEVEL", "WARNING"))
    if args.command in ("plan", "accept") and not args.batch:
        parser.error("a batch is needed: --batch incoming/xlendi-shipping.csv")
    try:
        if args.command == "validate":
            return validate(args.batch, args.corrected)
        if args.command == "infer":
            return infer()
        if args.command == "plan":
            show(corrected(args.batch, load_knowledge()))
            return 0
        if args.command == "accept":
            return accept(args.batch)
        return source()
    except ValueError as err:
        print(err, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
