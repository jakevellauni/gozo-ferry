"""Finding the evidence for a passenger's question (Session 9, Stages 20 and 21, Practice Exercise).

    gozo-retrieve index                       bind the notes to the checked graph, in retrieval/build/index.json
    gozo-retrieve search --query Q --route R  the passages for a question, with the graph path that led to each
    gozo-retrieve eval                        the three routes on retrieval/questions.yaml, at the same k
    gozo-retrieve verify --subject S --predicate P --object O   check one structured claim against the graph

Routes:
    vector  TF-IDF over the title and text of each passage. It never sees the graph.
    graph   link the reason or the vessel named in the question to the graph, follow skos:broader up from the reason,
            and take the passages linked to what was reached. No other edge is followed.
    hybrid  the graph route, or the vector route when the graph route finds nothing.

The index records the SHA-256 of the store and of the notes. If either has changed since it was built, every command
refuses to use it.
"""
import argparse
import hashlib
import json
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

import yaml
from rdflib import RDF, RDFS
from rdflib.namespace import OWL, SKOS
from sklearn.feature_extraction.text import TfidfVectorizer

from gozo_ferry.graph import GOZO, RELEASE, STORE_PATH, open_store

DOCS = Path("retrieval/documents.yaml")
QUESTIONS = Path("retrieval/questions.yaml")
ALIASES = Path("retrieval/aliases.yaml")
INDEX = Path("retrieval/build/index.json")
ROUTES = ("vector", "graph", "hybrid")
KINDS = {"reason", "vessel", "info"}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_yaml(path):
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def rel(node):
    return str(node).removeprefix(str(GOZO))


def words(text):
    """Lower case, without accents or punctuation: Mġarr, MGARR and mgarr are the same word."""
    text = unicodedata.normalize("NFKD", str(text).casefold()).encode("ascii", "ignore").decode()
    return tuple(re.findall(r"[a-z0-9]+", text))


# ----- the index ------------------------------------------------------------------------------------------------------

def snapshot():
    if not STORE_PATH.exists():
        raise ValueError("No graph store: run make kg-check first.")
    g = open_store(STORE_PATH)
    corpus = read_yaml(DOCS)
    ids = [d["id"] for d in corpus["documents"]]
    if len(ids) != len(set(ids)):
        raise ValueError("Two passages have the same id.")
    for d in corpus["documents"]:
        if not d["title"].strip() or not d["text"].strip() or d["kind"] not in KINDS:
            raise ValueError(f"Invalid passage {d['id']}")
        for entity in d["entities"]:
            if not any(g.objects(GOZO[entity], RDF.type)):
                raise ValueError(f"Unknown linked entity {entity} in {d['id']}")
    return {"kg_release": str(g.value(RELEASE, OWL.versionInfo)), "kg_sha256": sha(STORE_PATH),
            "corpus_version": corpus["version"], "corpus_sha256": sha(DOCS), "index_spec": "tfidf-word-1-2",
            "documents": corpus["documents"]}


def build_index():
    data = snapshot()
    linker(open_store(STORE_PATH))      # an alias of something not in the graph stops the build
    INDEX.parent.mkdir(parents=True, exist_ok=True)
    INDEX.write_text(json.dumps(data, sort_keys=True, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data


# ----- linking a question to the graph --------------------------------------------------------------------------------

def linker(g):
    """Every name the graph and the reviewed aliases know, as normalised words, with the entities it can mean."""
    names = defaultdict(set)
    for cls in (GOZO.Port, GOZO.Reason, GOZO.Vessel):
        for node in g.subjects(RDF.type, cls):
            for p in (SKOS.prefLabel, SKOS.altLabel, RDFS.label):
                for label in g.objects(node, p):
                    names[words(label)].add(node)
    # The names another operator writes for a vessel, accepted under review in Session 8.
    for cancellation, written in g.subject_objects(GOZO.recordedVessel):
        names[words(written)].add(g.value(cancellation, GOZO.onVessel))
    for name, entity in read_yaml(ALIASES)["aliases"].items():
        if not any(g.objects(GOZO[entity], RDF.type)):
            raise ValueError(f"Unknown entity in alias {name}: {entity}")
        names[words(name)].add(GOZO[entity])
    return names


def link(question, names):
    """The names in a question, longest first at each position. A name that can mean two things is reported with both
    and links to neither."""
    tokens, found, i = words(question), [], 0
    while i < len(tokens):
        spans = [n for n in names if n and tokens[i:i + len(n)] == n]
        if not spans:
            i += 1
            continue
        name = max(spans, key=len)
        candidates = sorted(rel(n) for n in names[name])
        found.append({"mention": " ".join(name), "candidates": candidates,
                      "entity": candidates[0] if len(candidates) == 1 else None})
        i += len(name)
    return found


def broader_paths(g, reason):
    """The reason and everything it is a kind of, each with the skos:broader steps that lead to it."""
    paths, node = {reason: []}, reason
    while (parent := g.value(node, SKOS.broader)) is not None and parent not in paths:
        paths[parent] = paths[node] + [[rel(node), "broader", rel(parent)]]
        node = parent
    return paths


class Index:
    def __init__(self):
        if not INDEX.exists():
            raise ValueError("No index: run make retrieval-index.")
        self.data = json.loads(INDEX.read_text(encoding="utf-8"))
        if self.data != snapshot():
            raise ValueError("Stale index: the graph or the notes have changed since it was built. "
                             "Rebuild it with make retrieval-index.")
        self.g = open_store(STORE_PATH)
        self.names = linker(self.g)
        self.aliases_sha256 = sha(ALIASES)
        self.docs = {d["id"]: d for d in self.data["documents"]}
        self.ids = sorted(self.docs)
        self.vectorizer = TfidfVectorizer(ngram_range=(1, 2), stop_words="english", strip_accents="unicode")
        self.matrix = self.vectorizer.fit_transform([self.docs[i]["title"] + " " + self.docs[i]["text"]
                                                     for i in self.ids])

    def vector(self, question, k):
        scores = (self.matrix @ self.vectorizer.transform([question]).T).toarray().ravel()
        ranked = sorted(zip(self.ids, scores), key=lambda x: (-x[1], x[0]))
        return [{"id": i, "score": round(float(s), 4), "path": []} for i, s in ranked if s > 1e-8][:k]

    def graph(self, question, k):
        """One reason, one vessel, or one of each: they play different parts in a question. Two of either would need a
        comparison this route cannot make, and a name with two meanings is not guessed, so both return nothing."""
        mentions = link(question, self.names)
        if any(m["entity"] is None for m in mentions):
            return []
        entities = {m["entity"] for m in mentions}
        reasons = sorted(e for e in entities if e.startswith("reason/"))
        vessels = sorted(e for e in entities if e.startswith("vessel/"))
        if len(reasons) > 1 or len(vessels) > 1:
            return []
        reached = {GOZO[v]: [] for v in vessels}
        for r in reasons:
            reached.update(broader_paths(self.g, GOZO[r]))
        found = []
        for doc in self.docs.values():
            paths = [reached[GOZO[e]] for e in doc["entities"] if GOZO[e] in reached]
            if paths:
                path = min(paths, key=len)
                found.append({"id": doc["id"], "score": round(1 / (1 + len(path)), 4), "path": path})
        return sorted(found, key=lambda x: (-x["score"], x["id"]))[:k]

    def retrieve(self, question, route="hybrid", k=3):
        if route == "vector":
            return self.vector(question, k)
        found = self.graph(question, k)
        if route == "graph":
            return found
        if found:
            return [dict(x, route_used="graph") for x in found]
        return [dict(x, route_used="vector-fallback") for x in self.vector(question, k)]

    def evidence(self, question, route="hybrid", k=3):
        return {key: self.data[key] for key in ("kg_release", "kg_sha256", "corpus_version", "corpus_sha256")} | {
            "aliases_sha256": self.aliases_sha256, "route": route, "mentions": link(question, self.names),
            "evidence": [dict(x, title=self.docs[x["id"]]["title"], text=self.docs[x["id"]]["text"])
                         for x in self.retrieve(question, route, k)]}


# ----- comparing the routes -------------------------------------------------------------------------------------------

def evaluate(index, k=3):
    questions = read_yaml(QUESTIONS)["questions"]
    results = {}
    for route in ROUTES:
        rows = []
        for q in questions:
            got, gold = [x["id"] for x in index.retrieve(q["query"], route, k)], set(q["relevant"])
            hits = len(gold & set(got))
            rows.append({"id": q["id"], "returned": got, "recall": hits / len(gold) if gold else None,
                         "precision": hits / k, "rr": next((1 / n for n, d in enumerate(got, 1) if d in gold), 0)})
        answerable = [r for r in rows if r["recall"] is not None]
        results[route] = {"rows": rows, **{f"{name}_at_{k}": sum(r[name] for r in answerable) / len(answerable)
                                           for name in ("precision", "recall", "rr")},
                          "empty_when_no_evidence": all(not r["returned"] for r in rows if r["recall"] is None)}
    return results


# ----- checking a claim -----------------------------------------------------------------------------------------------

PREDICATES = ("reportedBy", "forReason", "onVessel", "departsFrom")


def verify(g, subject, predicate, obj):
    """Whether the released graph supports one structured claim about a cancellation. Unknown is not false.

    Only departsFrom can be contradicted. The port is part of a cancellation's key (ADR 0001), so a cancellation from
    another port is another cancellation. The rest stay open: the ferry's own log does not say who reported a row, and
    a log that records wind does not say there was no fault as well."""
    if predicate not in PREDICATES:
        raise ValueError(f"Unsupported predicate {predicate}; use one of {', '.join(PREDICATES)}")
    s, p, o = GOZO[subject], GOZO[predicate], GOZO[obj]
    if (s, RDF.type, GOZO.Cancellation) not in g or not any(g.objects(o, RDF.type)):
        return {"status": "unknown", "evidence": [], "reason": "the graph does not know one of the two"}
    if (s, p, o) in g:
        return {"status": "supported", "evidence": [[subject, predicate, obj]], "reason": "stated in the release"}
    recorded = g.value(s, p)
    if predicate == "forReason" and recorded is not None and o in (paths := broader_paths(g, recorded)):
        return {"status": "supported", "evidence": [[subject, predicate, rel(recorded)]] + paths[o],
                "reason": "the recorded reason is a kind of the claimed one"}
    if predicate == "departsFrom" and (o, RDF.type, GOZO.Port) in g:
        return {"status": "contradicted", "evidence": [[subject, predicate, rel(recorded)]],
                "reason": "the port of departure is part of the cancellation's key"}
    return {"status": "unknown", "evidence": [], "reason": "the release does not say"}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Finding the evidence for a passenger's question.")
    parser.add_argument("command", choices=["index", "search", "eval", "verify"])
    parser.add_argument("--query", default="")
    parser.add_argument("--route", choices=ROUTES, default="hybrid")
    parser.add_argument("--k", type=int, default=3)
    for name in ("subject", "predicate", "object"):
        parser.add_argument(f"--{name}", default="")
    args = parser.parse_args(argv)
    try:
        if args.command == "index":
            data = build_index()
            print(f"{len(data['documents'])} passages; knowledge {data['kg_release']} {data['kg_sha256'][:16]}; "
                  f"notes {data['corpus_version']} {data['corpus_sha256'][:16]}")
            return 0
        index = Index()
        if args.command == "search":
            print(json.dumps(index.evidence(args.query, args.route, args.k), indent=2, ensure_ascii=False))
        elif args.command == "verify":
            print(json.dumps(verify(index.g, args.subject, args.predicate, args.object), indent=2))
        else:
            results = evaluate(index, args.k)
            print(f"{'route':<8} {'P@k':>6} {'R@k':>6} {'MRR':>6}  empty when there is no evidence")
            for route, r in results.items():
                print(f"{route:<8} {r[f'precision_at_{args.k}']:>6.3f} {r[f'recall_at_{args.k}']:>6.3f} "
                      f"{r[f'rr_at_{args.k}']:>6.3f}  {'yes' if r['empty_when_no_evidence'] else 'no'}")
            for q in range(len(results["vector"]["rows"])):
                for route in ROUTES[:2]:
                    row = results[route]["rows"][q]
                    recall = "-" if row["recall"] is None else f"{row['recall']:.2f}"
                    print(f"{row['id']:<4} {route:<7} recall {recall:<5} {', '.join(row['returned']) or '(nothing)'}")
        return 0
    except ValueError as err:
        print(err, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
