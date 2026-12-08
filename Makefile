.DEFAULT_GOAL := help
.PHONY: help install up down demo-up demo-seed demo-agent demo-mcp demo-conc demo-down demo-reset demo-tamper demo-untamper demo-hijack demo-custody demo-taint logs ps test test-unit \
        test-integration \
        test-e2e chaos lint fmt typecheck check bench cov clean nuke security sbom \
        benchmarks bench-compare bench-lease-sizing bench-exposure bench-taint bench-lease-model bench-voucher-model bench-witness-journal bench-compromised-pep bench-versus evidence

UV ?= uv

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install: ## Sync the workspace and install pre-commit hooks
	$(UV) sync
	$(UV) run pre-commit install

up: ## Start infrastructure (Postgres, Redis) and wait for healthy
	docker compose up -d --wait

down: ## Stop infrastructure, keeping volumes
	docker compose down

# T-056. An overlay on docker-compose.yml, not a second stack — same shape
# docker-compose.observability.yml uses. `demo-up` is the "one-command demo bring-up"
# T-056 asks for; NFR-8 (<90s) is measured against this in the `demo-stack` CI job.
demo-up: ## Build and start the full demo stack (control plane, PEP, tools) and wait healthy
	docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --wait --build

# The tokens live in the `demo-secrets` volume, written by the `seed` one-shot service
# during `demo-up` — not on the host — so this runs inside a container that mounts it.
# `--no-deps` because everything it needs is already up by the time you run this.
# It ends waiting up to 10 minutes on the bulk buyer's escalation: approve it in the console
# as the CFO and the agent completes the order itself (APICTA-03). Ctrl-C leaves it pending.
demo-seed: ## Drive the demo scenario through a running stack, so the console has content (T-057)
	docker compose -f docker-compose.yml -f docker-compose.demo.yml run --rm --no-deps seed python scripts/seed_demo.py --drive --tokens /secrets/demo-tokens.json --pep-url http://pep:8080 --control-plane-api-url http://controlplane:8000 --await-approval 600

# The sibling race, live (`scripts/demo_concurrency.py`). Every run is a fresh mandate —
# one run spends the pool — so: seed a new one, recreate the three PEPs bound to it, fire.
# Builds first, profile included: a stale `bootstrap` image writes a role map without the
# siblings, and every payment is then refused by policy rather than by the pool. The `up`
# is a no-op on a running, current stack and brings a cold one up.
demo-conc: ## Three siblings, three PEPs, one pool, all at once: show the ledger holds the total
	docker compose -f docker-compose.yml -f docker-compose.demo.yml --profile conc build
	docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --wait
	docker compose -f docker-compose.yml -f docker-compose.demo.yml --profile conc run --rm seed-conc python scripts/demo_concurrency.py --out /secrets --new
	docker compose -f docker-compose.yml -f docker-compose.demo.yml --profile conc up -d --wait --no-deps --force-recreate pep-conc-a pep-conc-b pep-conc-c
	docker compose -f docker-compose.yml -f docker-compose.demo.yml --profile conc run --rm --no-deps seed-conc python scripts/demo_concurrency.py --drive

# Edits one audit record directly so "Verify chain" can be shown failing, then puts it back.
# Runs in the seed container for the same reason demo-seed does: it has the DSN.
demo-tamper: ## Edit one audit record so Verify chain turns red (demo only; undo with demo-untamper)
	docker compose -f docker-compose.yml -f docker-compose.demo.yml run --rm --no-deps seed python scripts/demo_tamper.py

demo-untamper: ## Restore the record demo-tamper edited, so Verify chain is green again
	docker compose -f docker-compose.yml -f docker-compose.demo.yml run --rm --no-deps seed python scripts/demo_tamper.py --undo

# BC-01. Connects to Postgres as the `pep` service's own login (`pep_1`) and tries what a
# hijacked PEP would: raise its ceiling, erase spend, release a neighbour's lease, rewrite the
# audit trail, approve its own escalation. Every attempt runs in a transaction that is rolled
# back, so it is safe to repeat. Run after demo-seed.
demo-hijack: ## A hijacked PEP attacks the ledger with its own credentials; Postgres refuses each attempt
	docker compose -f docker-compose.yml -f docker-compose.demo.yml run --rm --no-deps seed python scripts/demo_hijack.py

# BC-06, spec 12. Exports the custody of the newest approved payment from the control plane,
# verifies it with the published audit key alone (no database), then changes one byte and
# shows the signature it breaks. Run after demo-seed, and after approving the held payment.
demo-custody: ## Export a payment's signed custody, verify it offline, change one byte
	mkdir -p custody-demo
	docker compose -f docker-compose.yml -f docker-compose.demo.yml run --rm --no-deps --user "$$(id -u):$$(id -g)" -v "$(CURDIR)/custody-demo:/app/custody-demo" -e AGENTIAM_CONTROL_PLANE_URL=http://controlplane:8000 seed python scripts/demo_custody.py --out custody-demo

# APICTA-05. The live LLM agent reads a benign invoice and a poisoned one through the PEP as
# agt-doc-reader. `--force-attempt` sends the poisoned payment itself if the model resisted,
# labelled FORCED on screen, so the refusal is shown either way. Run after demo-seed.
demo-agent: ## A live LLM agent meets a prompt injection; the PEP refuses what its token never held
	docker compose -f docker-compose.yml -f docker-compose.demo.yml run --rm --no-deps seed python scripts/demo_live_agent.py --tokens /secrets/demo-tokens.json --pep-url http://pep:8080 --control-plane-url http://controlplane:8000 --force-attempt

# APICTA-06. The refusal ladder again as MCP tools/call messages to POST /proxy/mcp, each rung
# checked against the reason code REST gets for it; exits 1 if any differs. Needs only the
# tokens demo-up's seed wrote, not demo-seed's traffic.
demo-mcp: ## The refusal ladder over MCP tools/call, checked against what REST decides
	docker compose -f docker-compose.yml -f docker-compose.demo.yml run --rm --no-deps seed python scripts/demo_mcp.py --tokens /secrets/demo-tokens.json --pep-url http://pep:8080

# BC-07. The reader reads a bank-change invoice, the payer pays the account it names, and the
# PEP escalates with the read on the record. Waits five minutes for an approval in the console,
# then shows the pinned token paying that payee and refused for any other. Run after demo-up.
demo-taint: ## A payee from an untrusted invoice escalates; the approval pins it
	docker compose -f docker-compose.yml -f docker-compose.demo.yml run --rm --no-deps seed python scripts/demo_taint.py --tokens /secrets/demo-tokens.json --pep-url http://pep:8080 --control-plane-url http://controlplane:8000 --console-url http://localhost:$${CONTROLPLANE_PORT:-8000} --wait 300

demo-down: ## Stop the demo stack, keeping volumes
	docker compose -f docker-compose.yml -f docker-compose.demo.yml down

# The audit chain is append-only and the tree only resets when tokens are re-minted, so a
# rehearsal leaves decisions, spend and escalations behind. This wipes every demo volume —
# database, secrets, Keycloak — and brings the stack back empty. Run `demo-seed` after.
demo-reset: ## Wipe all demo data and bring the stack back up empty (destroys local data)
	docker compose -f docker-compose.yml -f docker-compose.demo.yml down -v
	docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --wait --build

logs: ## Tail infrastructure logs
	docker compose logs -f

ps: ## Show infrastructure status
	docker compose ps

test: ## Run the test suite, excluding tests that need infrastructure
	$(UV) run pytest -m "not integration and not e2e and not chaos and not perf"

test-unit: ## Run unit and property tests only
	$(UV) run pytest tests/unit tests/property

test-integration: ## Run tests that need Docker (testcontainers spins its own Postgres)
	$(UV) run pytest -m integration

test-e2e: ## Run the end-to-end slice (needs Docker; testcontainers spins its own Postgres)
	$(UV) run pytest -m e2e

# Nightly, per PLAN.md §13 — deliberately not part of `check` or `test-integration`.
# CH-1 alone holds Postgres down for 30 s, so this is minutes, not seconds.
chaos: ## Run the chaos scenarios and regenerate the results table (§13.2, T-052)
	$(UV) run pytest -m chaos
	$(UV) run python scripts/generate_chaos_results.py

lint: ## Check formatting and lint rules
	$(UV) run ruff check .
	$(UV) run ruff format --check .

fmt: ## Apply formatting and autofixable lint rules
	$(UV) run ruff format .
	$(UV) run ruff check --fix .

typecheck: ## Run mypy in strict mode
	$(UV) run mypy

check: lint typecheck test ## Everything CI runs

# By marker rather than by directory: `tests/perf/` is empty, so pointing the target at
# it collected nothing and NFR-1 was measured nowhere. Marked tests live next to the
# code they measure.
bench: ## Run benchmarks (PLAN.md §13.1, NFR-1)
	$(UV) run pytest -m perf --benchmark-only

cov: ## Run tests with a coverage report
	$(UV) run pytest --cov --cov-report=term-missing --cov-report=html

# The `security-scan` CI job (`.github/workflows/ci.yml`) is authoritative — trivy and
# gitleaks in particular need binaries CI installs from actions rather than uv. This
# target runs the tools that *are* uv-installable, so a local iteration can find issues
# before pushing.
security: ## Run bandit, pip-audit, the SBOM check, and the log secret-scanning test (T-054)
	$(UV) run bandit -c pyproject.toml -r packages scripts
	$(UV) export --no-emit-workspace --no-editable --format=requirements-txt > /tmp/agentiam-requirements.txt
	$(UV) run pip-audit --disable-pip -r /tmp/agentiam-requirements.txt --strict
	$(UV) run python scripts/generate_sbom.py
	$(UV) run pytest tests/security/test_secret_scanning.py

sbom: ## Regenerate `docs/evidence/sbom.json` from the current venv (T-054)
	$(UV) run python scripts/generate_sbom.py --write

benchmarks: ## Regenerate `docs/benchmarks/performance.md` from the committed JSON (T-053)
	$(UV) run python scripts/generate_benchmark_results.py

# APICTA-08. Measures — needs Docker and, for the third comparison, an LLM backend — and
# writes comparative.json + comparative.md. CI only re-renders it (`--check`).
bench-compare: ## AgentIAM vs token exchange and a per-call ledger check (comparative.md)
	$(UV) run python scripts/run_comparative_benchmarks.py

# BC-03. Measures fixed against adaptive lease sizing on a real Postgres (needs Docker) and
# writes lease-sizing.json + lease-sizing.md.
bench-lease-sizing: ## Fixed vs adaptive lease sizing: refusals, round trips, idle budget held
	$(UV) run python scripts/run_lease_sizing_benchmark.py

# BC-05. The compromised-PEP experiment: seven designs as models over one seeded trace (ADR-089).
# No Docker. Writes exposure.json, exposure.md and exposure-curve.svg.
bench-exposure: ## What a compromised PEP takes under seven designs, and what each refuses
	$(UV) run python scripts/run_exposure_benchmark.py

bench-taint: ## Which injected payees none, lineage and provenance escalate, and the cost (BC-07)
	$(UV) run python scripts/bench_taint.py

bench-lease-model: ## The lease protocol checked exhaustively, as built and with each guard removed (GAP-B)
	$(UV) run python scripts/run_lease_model_check.py

bench-voucher-model: ## Spend vouchers checked exhaustively, with each safeguard removed (spec 14 §7)
	$(UV) run python scripts/run_voucher_model_check.py

bench-witness-journal: ## What the witness's journal costs a payment (ADR-098)
	$(UV) run python scripts/bench_witness_journal.py

bench-versus: ## AgentIAM against agentgateway and LiteLLM on six faults (ADR-099, needs Docker)
	$(UV) run python scripts/run_versus.py

bench-compromised-pep: ## A compromised PEP that over-acquires, replays and under-reports, measured (needs Docker)
	$(UV) run python scripts/run_compromised_pep_experiment.py

evidence: ## Regenerate `docs/evidence/evidence-pack.html` from committed sources (T-055)
	$(UV) run python scripts/generate_evidence_pack.py

clean: ## Remove caches and build artifacts
	rm -rf .pytest_cache .mypy_cache .ruff_cache .hypothesis htmlcov .coverage dist build
	find . -type d -name __pycache__ -prune -exec rm -rf {} +

nuke: down ## Stop infrastructure and delete its volumes (destroys local data)
	docker compose down -v
