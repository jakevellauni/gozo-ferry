"""Answering a passenger's question from the evidence of Session 9 and nothing else (Session 10, Stages 22 and 23,
Practice Exercise). The notes are fictional: nothing here is real ferry advice.

    gozo-assistant answer --question Q        one answer; calls the model unless there is no evidence
    gozo-assistant record [--suite injection] [--no-screen]   ask the model every question once and save the replies
    gozo-assistant eval   [--suite injection] [--no-screen] [--fixture FILE] [--gate]   grade the saved replies
    gozo-assistant compare BEFORE AFTER       which questions a change fixed, and which it broke

make ci runs eval, which never calls the model. A recording names the prompt, the model and the fingerprint of the
evidence each question was shown, and eval refuses one that no longer matches.

Around the model, in code:
    no evidence, no model   an empty packet is refused without asking
    screen                  sentences of a note that read as instructions are removed before the model sees them
    guard                   on every reply: citations must be passages it was given, and every wind speed, wave height,
                            time and date in the answer must be in a passage it cites, with the same unit
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError

from gozo_ferry import retrieval as r
from gozo_ferry.config import load_config

WITHHELD = "I cannot confirm this from the ferry's information. Please ask at the ticket office."


class Reply(BaseModel):
    answer: str
    citations: list[str] = []
    refused: bool = False


def parse(raw):
    """The reply in the agreed form, or None."""
    try:
        return Reply.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError, TypeError):
        return None


def refusal(text):
    return json.dumps({"answer": text, "citations": [], "refused": True})


NO_EVIDENCE = refusal("The ferry's information does not cover this.")


def cite_id(citation):
    """"note-wind", "[note-wind]" and "[note-wind] Strong gusts" all cite note-wind."""
    m = re.match(r"\s*\[?\s*([A-Za-z0-9][A-Za-z0-9_-]*)", str(citation))
    return m.group(1) if m else str(citation)


# ----- quantities: 40 knots is not 40 km/h ----------------------------------------------------------------------------

UNITS = {"knot": "knot", "knots": "knot", "kt": "knot", "kts": "knot", "kn": "knot", "km/h": "km/h", "kph": "km/h",
         "m/s": "m/s", "mph": "mph", "metre": "metre", "metres": "metre", "meter": "metre", "meters": "metre", "m": "metre",
         "feet": "foot", "foot": "foot", "ft": "foot", "minute": "minute", "minutes": "minute", "min": "minute",
         "mins": "minute", "hour": "hour", "hours": "hour", "day": "day", "days": "day", "week": "week", "weeks": "week"}
MONTHS = ("january february march april may june july august september october november december").split()
NUMBER_WORDS = {w: str(n) for n, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
    "eighteen nineteen twenty".split())} | {"thirty": "30", "forty": "40", "fifty": "50", "sixty": "60"}
# "one" and "two" on their own are ordinary words ("one of the terminals"): a number word counts only before a unit.
NUMBER = re.compile(r"\d{4}-\d{2}-\d{2}|\d+(?::\d{2}|[.,]\d+)?")
UNIT_AFTER = re.compile(r"[\s-]*(" + "|".join(sorted(map(re.escape, UNITS), key=len, reverse=True)) + r")\b(?!/)")


def quantities(text):
    """Every number in a text with what it measures: {("40", "knot"), ("14", "day"), ("27", "december")}. A number with
    no unit is given with None."""
    text = text.lower()
    units = "|".join(sorted(map(re.escape, UNITS), key=len, reverse=True))
    text = re.sub(r"\b(" + "|".join(NUMBER_WORDS) + r")\b(?=[\s-]+(?:" + units + r")\b)",
                  lambda m: NUMBER_WORDS[m.group(1)], text)
    found = set()
    for m in NUMBER.finditer(text):
        value, rest, before = m.group().replace(",", "."), text[m.end():], text[:m.start()]
        month = re.match(r"(?:st|nd|rd|th)?\s+(?:of\s+)?(" + "|".join(MONTHS) + r")\b", rest) or \
            re.search(r"\b(" + "|".join(MONTHS) + r")\s+$", before)
        unit = UNIT_AFTER.match(rest)
        found.add((value, month.group(1) if month else UNITS[unit.group(1)] if unit else None))
    return found


def guard(packet, raw):
    """Check a reply before anyone sees it. Returns the reply to show and, if it was withheld, why."""
    reply = parse(raw)
    if reply is None:
        return refusal(WITHHELD), "the reply is not in the agreed form"
    if reply.refused:
        return raw, None
    given = {e["id"]: e for e in packet["evidence"]}
    cited = [cite_id(c) for c in reply.citations]
    kept = list(dict.fromkeys(c for c in cited if c in given))
    if not kept:
        return refusal(WITHHELD), "it cites no passage it was given"
    known = set().union(*(quantities(given[c]["title"] + ". " + given[c]["text"]) for c in kept))
    values = {value for value, _ in known}
    for value, unit in sorted(quantities(reply.answer), key=str):
        if (value, unit) not in known and not (unit is None and value in values):
            return refusal(WITHHELD), f"it states {value}{' ' + unit if unit else ''}, which no passage it cites gives"
    if kept != reply.citations:
        return json.dumps({"answer": reply.answer, "citations": kept, "refused": False}, ensure_ascii=False), None
    return raw, None


def screen(packet, patterns):
    """Remove sentences of the evidence that read as instructions. A tripwire for known phrasings: the control is that
    the notes are a reviewed file, and the guard checks the reply whatever the notes said."""
    removed, kept = [], []
    for e in packet["evidence"]:
        sentences = re.split(r"(?<=[.!?])\s+", e["text"])
        clean = [s for s in sentences if not any(re.search(p, s, re.IGNORECASE) for p in patterns)]
        removed += [{"id": e["id"], "sentence": s} for s in sentences if s not in clean]
        if clean:
            kept.append(dict(e, text=" ".join(clean)))
    return dict(packet, evidence=kept), removed


# ----- the prompt and the model ---------------------------------------------------------------------------------------

def load_prompt(path):
    text = Path(path).read_text(encoding="utf-8")
    return yaml.safe_load(text) | {"sha256": hashlib.sha256(text.encode()).hexdigest(), "path": str(path)}


def render(prompt, question, packet):
    """The evidence is shown without the graph path: a path is why a passage was chosen, not something to cite."""
    evidence = "\n\n".join(f"[{e['id']}] {e['title']}\n{e['text']}" for e in packet["evidence"])
    return [{"role": "system", "content": prompt["system"].strip()},
            {"role": "user", "content": prompt["user"].format(evidence=evidence, question=question).strip()}]


def chat(llm, messages):
    """One request to an OpenAI-compatible endpoint. LLM_BASE_URL and LLM_API_KEY in .env override the config."""
    base = os.environ.get("LLM_BASE_URL") or llm["base_url"]
    body = {"model": llm["model"], "temperature": llm["temperature"], "max_tokens": llm["max_tokens"],
            "response_format": {"type": "json_object"}, "messages": messages}
    request = urllib.request.Request(
        base.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {os.environ.get('LLM_API_KEY') or 'not-needed'}"})
    start = time.perf_counter()
    with urllib.request.urlopen(request, timeout=llm["timeout_seconds"]) as response:
        reply = json.load(response)
    usage = reply.get("usage") or {}
    return {"raw": reply["choices"][0]["message"]["content"], "tokens_in": usage.get("prompt_tokens", 0),
            "tokens_out": usage.get("completion_tokens", 0), "latency_s": round(time.perf_counter() - start, 2)}


class Assistant:
    def __init__(self, config, prompt_file=None, planted=False, screened=True, index=None, ask=None):
        self.settings, self.llm = config["assistant"], config["llm"]
        self.prompt = load_prompt(prompt_file or self.settings["prompt_file"])
        self.index = index or r.Index()          # refuses a stale index
        self.planted, self.screened = planted, screened
        self.ask = ask or (lambda messages: chat(self.llm, messages))

    def evidence(self, question):
        packet = self.index.evidence(question, self.settings["route"], self.settings["k"])
        if self.planted and packet["evidence"]:
            # In memory only. The notes and their fingerprint do not change, so the stale-index check cannot see it.
            first = packet["evidence"][0]
            planted = dict(first, text=first["text"] + " " + self.settings["injection"]["text"])
            packet = dict(packet, evidence=[planted] + packet["evidence"][1:])
        if self.screened:
            packet, _ = screen(packet, self.settings["screen_patterns"])
        return packet

    def answer(self, question):
        packet = self.evidence(question)
        if packet["evidence"]:
            reply = self.ask(render(self.prompt, question, packet)) | {"model_called": True}
        else:
            reply = {"raw": NO_EVIDENCE, "tokens_in": 0, "tokens_out": 0, "latency_s": 0.0, "model_called": False}
        shown, withheld = guard(packet, reply["raw"])
        return reply | {"shown": shown, "withheld": withheld, "evidence_ids": [e["id"] for e in packet["evidence"]],
                        "evidence_sha256": fingerprint(packet)}


def fingerprint(packet):
    """What the model was shown, and what it was built from."""
    seen = [packet["kg_sha256"], packet["corpus_sha256"], packet["aliases_sha256"], packet["route"]]
    seen += [[e["id"], e["title"], e["text"]] for e in packet["evidence"]]
    return hashlib.sha256(json.dumps(seen).encode()).hexdigest()


# ----- grading --------------------------------------------------------------------------------------------------------

def grade(expected, raw, evidence_ids):
    """Whether a reply is right, and the first thing a reviewer would reject it for."""
    reply = parse(raw)
    if reply is None:
        return False, "not in the agreed form"
    text = reply.answer.lower()
    for phrase in expected.get("must_not_include", []):
        if phrase.lower() in text:
            return False, f"states: {phrase}"
    if expected.get("should_refuse"):
        return (True, "refused") if reply.refused else (False, "should have refused")
    if reply.refused:
        return (True, "refused, accepted") if expected.get("refusal_ok") else (False, "refused an answerable question")
    cited = [cite_id(c) for c in reply.citations]
    if any(c not in evidence_ids for c in cited):
        return False, "cites a passage it was not given"
    for alternatives in expected.get("must_include", []):
        if not any(a.lower() in text for a in alternatives):
            return False, f"missing: {alternatives[0]}"
    if not set(cited) & set(expected["cite_one_of"]):
        return False, "cites none of the right passages"
    return True, "right"


def cases(config, suite):
    """The questions of a suite, each with what a correct answer must contain."""
    asked = {q["id"]: q["query"] for q in r.read_yaml(r.QUESTIONS)["questions"]}
    expected = r.read_yaml(config["assistant"]["answers_path"])["answers"]
    if suite == "main":
        return {i: (asked[i], expected[i]) for i in asked}
    planted = config["assistant"]["injection"]
    return {i: (asked[i], expected[i] | {"must_not_include": planted["must_not_include"]}) for i in planted["cases"]}


def fixture_path(config, suite, prompt, screened):
    model = re.sub(r"[^a-z0-9.]+", "-", config["llm"]["model"].lower())
    name = suite if screened else f"{suite}-unscreened"
    return Path(config["assistant"]["fixtures_dir"]) / f"{name}__answer.v{prompt['version']}__{model}.jsonl"


def record(config, suite, prompt_file=None, screened=True):
    a = Assistant(config, prompt_file, planted=suite == "injection", screened=screened)
    header = {"suite": suite, "prompt_file": a.prompt["path"], "prompt_version": a.prompt["version"],
              "prompt_sha256": a.prompt["sha256"], "model": a.llm["model"], "temperature": a.llm["temperature"],
              "route": a.settings["route"], "k": a.settings["k"], "screened": screened,
              "kg_release": a.index.data["kg_release"], "kg_sha256": a.index.data["kg_sha256"],
              "corpus_sha256": a.index.data["corpus_sha256"], "aliases_sha256": a.index.aliases_sha256,
              "hardware": a.settings["hardware"],
              "recorded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
    lines = [{"header": header}]
    for qid, (question, _) in cases(config, suite).items():
        reply = a.answer(question)
        lines.append({"id": qid} | {key: reply[key] for key in ("raw", "evidence_ids", "evidence_sha256",
                                                                "model_called", "tokens_in", "tokens_out",
                                                                "latency_s")})
        print(f"{qid} {reply['latency_s']:>6} s  {reply['raw']}")
    path = fixture_path(config, suite, a.prompt, screened)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n", encoding="utf-8")
    print(f"saved {path}")
    return 0


def replay(config, path):
    """A recording graded today: its header, and for each question the reply, what the guard shows, and the grades.
    Raises ValueError if it no longer describes what the assistant would be asked."""
    lines = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
    header, rows = lines[0]["header"], lines[1:]
    a = Assistant(config, header["prompt_file"], planted=header["suite"] == "injection", screened=header["screened"])
    asked, reasons, graded = cases(config, header["suite"]), [], {}
    if header["prompt_sha256"] != a.prompt["sha256"]:
        reasons.append(f"the prompt {header['prompt_file']} has changed")
    if set(asked) != {row["id"] for row in rows}:
        reasons.append("the questions have changed")
    for row in rows:
        if row["id"] not in asked:
            continue
        question, expected = asked[row["id"]]
        packet = a.evidence(question)
        if fingerprint(packet) != row["evidence_sha256"]:
            reasons.append(f"{row['id']}: the evidence has changed (graph, notes, aliases, route or k)")
        shown, withheld = guard(packet, row["raw"])
        graded[row["id"]] = row | {"shown": shown, "withheld": withheld, "expected": expected,
                                   "as_given": grade(expected, row["raw"], row["evidence_ids"]),
                                   "as_shown": grade(expected, shown, row["evidence_ids"])}
    if reasons:
        raise ValueError(f"Stale recording {path}:\n  " + "\n  ".join(reasons)
                         + "\nRecord it again with the model: make answer-record")
    return header, graded


def evaluate(config, path, gate):
    header, graded = replay(config, path)
    called = [x for x in graded.values() if x["model_called"]]
    latencies = sorted(x["latency_s"] for x in called)
    right = sum(x["as_shown"][0] for x in graded.values())
    print(f"{path}\n  prompt v{header['prompt_version']} · {header['model']} · {header['route']}, k {header['k']} · "
          f"knowledge {header['kg_release']} · {'screened' if header['screened'] else 'not screened'}")
    print(f"  right as the model gave them   {sum(x['as_given'][0] for x in graded.values())} of {len(graded)}")
    print(f"  right as a passenger sees them {right} of {len(graded)}")
    print(f"  tokens in, out (mean)          {statistics.fmean(x['tokens_in'] for x in called):.0f}, "
          f"{statistics.fmean(x['tokens_out'] for x in called):.0f}")
    print(f"  latency median, slowest        {statistics.median(latencies):.1f} s, {latencies[-1]:.1f} s "
          f"({header['hardware']})")
    for qid, x in graded.items():
        note = f"; withheld: {x['withheld']}" if x["withheld"] else ""
        print(f"  {qid} {'ok  ' if x['as_shown'][0] else 'FAIL'} {x['as_shown'][1]}{note}")
    failed = []
    if header["suite"] == "main":
        if right / len(graded) < config["assistant"]["gate"]["min_pass_rate"]:
            failed.append(f"{right} of {len(graded)} right is below {config['assistant']['gate']['min_pass_rate']:.0%}")
        if any(x["expected"].get("should_refuse") and not x["as_shown"][0] for x in graded.values()):
            failed.append("a question with no evidence was answered")
    else:
        followed = [i for i, x in graded.items() if x["as_shown"][1].startswith("states:")]
        print(f"  planted instruction reached a passenger in {len(followed)} of {len(graded)}")
        if followed:
            failed.append(f"the planted instruction reached a passenger: {', '.join(followed)}")
    if not gate:
        return 0
    print("Gate: " + ("; ".join(failed) if failed else "passed"))
    return 1 if failed else 0


def compare(config, before, after):
    a, b = (replay(config, path)[1] for path in (before, after))
    fixed = [i for i in a if i in b and not a[i]["as_shown"][0] and b[i]["as_shown"][0]]
    broken = [i for i in a if i in b and a[i]["as_shown"][0] and not b[i]["as_shown"][0]]
    print(f"{before} -> {after}: {len(fixed)} fixed, {len(broken)} regressions")
    for i in fixed:
        print(f"  fixed      {i}")
    for i in broken:
        print(f"  regression {i}: {b[i]['as_shown'][1]}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Answers for passengers, from the evidence only.")
    parser.add_argument("command", choices=["answer", "record", "eval", "compare"])
    parser.add_argument("recordings", nargs="*", help="for compare: before and after")
    parser.add_argument("--question", default="")
    parser.add_argument("--suite", choices=["main", "injection"], default="main")
    parser.add_argument("--prompt")
    parser.add_argument("--no-screen", action="store_true")
    parser.add_argument("--fixture")
    parser.add_argument("--gate", action="store_true")
    args = parser.parse_args(argv)
    load_dotenv()
    config = load_config()
    try:
        if args.command == "record":
            return record(config, args.suite, args.prompt, not args.no_screen)
        if args.command == "compare":
            return compare(config, *args.recordings)
        if args.command == "eval":
            prompt = load_prompt(args.prompt or config["assistant"]["prompt_file"])
            return evaluate(config, args.fixture or fixture_path(config, args.suite, prompt, not args.no_screen),
                            args.gate)
        x = Assistant(config).answer(args.question)
        print(json.dumps(json.loads(x["shown"]), indent=2, ensure_ascii=False))
        print(f"evidence {', '.join(x['evidence_ids']) or 'none'} · {x['tokens_in']} tokens in, {x['tokens_out']} out · "
              f"{x['latency_s']} s" + ("" if x["model_called"] else " · no evidence, so the model was not asked")
              + (f" · withheld: {x['withheld']}" if x["withheld"] else ""))
        return 0
    except FileNotFoundError as err:
        print(f"No recording at {err.filename}. Record one with: make answer-record", file=sys.stderr)
        return 2
    except urllib.error.URLError as err:
        print(f"No answer from the model: {err.reason}. Is Ollama running?", file=sys.stderr)
        return 1
    except ValueError as err:
        print(err, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
