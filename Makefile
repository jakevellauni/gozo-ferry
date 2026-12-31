# The pipeline as a program (Session 5). Every target is a command you already know.
# Recipes must start with a TAB, not spaces.

# One version, in one place: pyproject.toml. Everything else reads it.
VERSION := $(shell python3 -c "import tomllib; print(tomllib.load(open('pyproject.toml', 'rb'))['project']['version'])")
IMAGE ?= gozo-ferry
# Each image also carries the commit it was built from, so a tag is never reused for different code.
GIT_SHA := $(shell git rev-parse --short HEAD 2>/dev/null || echo nogit)
# On GitHub the workflow passes SOURCE, the repository address. The label links the image to the repository,
# and ghcr.io refuses a push from the workflow without it.
SOURCE ?=
LABELS := $(if $(SOURCE),--label org.opencontainers.image.source=$(SOURCE))
GATE_SPLIT ?= holdout

.PHONY: install lint test validate gate build publish up version ci train register champion ask profile kg-version kg-release \
	kg-load kg-count kg-ask kg-clean kg-check kg-validate kg-infer kg-plan kg-accept kg-source \
	retrieval-index retrieve retrieval-eval retrieval-verify \
	answer answer-record answer-eval answer-compare

install:
	python3 -m pip install -r requirements.txt
	python3 -m pip install --no-deps -e ".[dev]"

lint:
	ruff check src tests

test:
	pytest -q

validate:
	gozo-validate

gate:
	gozo-gate --split $(GATE_SPLIT)

build:
	docker build --build-arg APP_VERSION=$(VERSION) -t $(IMAGE):$(VERSION) -t $(IMAGE):$(VERSION)-$(GIT_SHA) $(LABELS) .

publish:
	docker push $(IMAGE):$(VERSION)
	docker push $(IMAGE):$(VERSION)-$(GIT_SHA)

up:
	APP_VERSION=$(VERSION) docker compose up -d --build

# Session 6: train and track a run, then register it only if it passed the gate.
train:
	gozo-train

register: train
	gozo-registry register

# Point the champion alias at version V and restart the API, which loads it at start-up.
# Rolling back is the same command with the previous version: make champion V=1
champion:
	gozo-registry alias champion $(V)
	docker compose restart api

# Session 7: the operator's questions, answered from the log alone and through the ferry's knowledge.
# ROUTE=keyword or ROUTE=knowledge runs one route; SHOW=--show lists the log entries each route counted.
ROUTE ?= both
SHOW ?=
ask:
	gozo-ask questions --route $(ROUTE) $(SHOW)

profile:
	gozo-ask profile

# Session 7: the knowledge has a version of its own, kept in one place, kg/schema.yaml, and separate from the code's.
# A release of the knowledge is an annotated git tag on a commit whose tests pass, and a tag is never reused:
# git refuses to create one that exists. Push it with: git push origin kg-v$(KG_VERSION)
KG_VERSION := $(shell sed -n 's/^version: "\(.*\)"$$/\1/p' kg/schema.yaml)
kg-version:
	@echo $(KG_VERSION)

# From Stage 17 the release is checked as a graph too, and the tag records the fingerprint of the store it gives.
STORE_SHA = $$(sha256sum kg/build/gozo.nt | cut -c1-16)
kg-release: test kg-check
	@git diff --quiet HEAD || \
		{ echo "Commit your changes before releasing the knowledge."; exit 1; }
	git tag -a kg-v$(KG_VERSION) \
		-m "Gozo ferry knowledge $(KG_VERSION); store sha256 $(STORE_SHA)"
	@echo "Push the tag with: git push origin kg-v$(KG_VERSION)"

# Session 7, Stage 17: the knowledge layer as an RDF graph, in the store kg/build/gozo.nt.
# kg-load is safe to run again; kg-clean empties the store, for a rebuild from the files.
kg-load:
	gozo-kg load

kg-count:
	gozo-kg count

kg-ask:
	gozo-kg ask

kg-clean:
	rm -f kg/build/gozo.nt

# What make ci checks: the store built from nothing, loaded a second time without change, and the questions
# answered from the store as written. It leaves that store in kg/build/gozo.nt, the artefact that was checked.
kg-check:
	gozo-kg check

# Session 8: the knowledge against its shapes, and a batch from another operator, listed in kg/operators.yaml.
# make kg-validate checks kg/ and is part of make ci. BATCH=incoming/xlendi-shipping.csv checks a batch as received,
# and CORRECTED=1 the same batch after the reviewed vessel map and corrections. None of these writes to kg/.
BATCH ?=
CORRECTED ?=
kg-validate:
	gozo-intake validate $(if $(BATCH),--batch $(BATCH)) $(if $(CORRECTED),--corrected)

kg-infer:
	gozo-intake infer

kg-plan:
	gozo-intake plan --batch $(BATCH)

# Writes to kg/accepted_cancellations.csv. Safe to run again: a cancellation already accepted is not added twice.
kg-accept:
	gozo-intake accept --batch $(BATCH)

# Which operator reported each accepted cancellation, read from the store.
kg-source:
	gozo-intake source

# Session 9: the evidence for a passenger's question. The index is bound to the checked graph and to the notes.
Q ?= What happens after a gale warning?
R ?= hybrid
K ?= 3
retrieval-index: kg-check kg-validate
	gozo-retrieve index

retrieve:
	gozo-retrieve search --query "$(Q)" --route $(R) --k $(K)

retrieval-eval:
	gozo-retrieve eval --k $(K)

# make retrieval-verify S=cancellation/2025-12-27/06-15/mgarr P=forReason O=reason/weather
retrieval-verify:
	gozo-retrieve verify --subject $(S) --predicate $(P) --object $(O)

# Session 10: answers from the evidence. answer and answer-record call the model of config/config.yaml. answer-eval
# grades the recorded replies and calls no model, so it is part of make ci.
SUITE ?= main
answer:
	gozo-assistant answer --question "$(Q)"

answer-record: retrieval-index
	gozo-assistant record --suite $(SUITE)

answer-eval: retrieval-index
	gozo-assistant eval --suite main --gate
	gozo-assistant eval --suite injection --gate

# make answer-compare A=fixtures/main__answer.v1__llama3.2-3b.jsonl B=fixtures/main__answer.v2__llama3.2-3b.jsonl
answer-compare:
	gozo-assistant compare $(A) $(B)

version:
	@echo $(VERSION)

# The whole pipeline, in order. make stops at the first command that exits non-zero.
ci: lint test validate gate kg-check kg-validate answer-eval build
