# Status

What is built, what is left, and what is known to be wrong — current state only. The history
lives in [`JOURNAL.md`](JOURNAL.md): every ticket's narrative, the fix queue from the manual
passes (former `TODO.md`, items 1–34), and every closed gap with its original finding.

**Last updated:** 2026-12-04. Keep this current at every ticket — a stale status page is worse
than none.

---

## 1. At a glance

| | |
|---|---|
| **Tickets** | **50 of 54 in scope done** (T-015 in BC-03) · T-057, T-058 superseded by BC-08 · T-059, T-061 (reduced) left · 7 deferred · 61 defined (`PLAN.md` §9). Sprint: BC-01…BC-08 of 8 done |
| **Milestones** | Everything through hardening (T-051…T-056) is complete. Demo and submission (T-057…T-061) is in progress |
| **Tests** | 4,386 collected (2026-12-05). 3,800 need no infrastructure; the other 586 are `integration`, `e2e`, `chaos` and `perf`, each run by its own target and CI job. On the Windows development host one unit test fails by design of the platform (`test_bootstrap_demo_secrets`, POSIX file modes) |
| **Coverage** | `agentiam-core` 100% of statements, held since T-005. Whole tree ~98% when last measured (T-051). Reported, not gated — gap 14 |
| **CI** | Nine jobs on push/PR: lint, types and tests with the NFR-1 benchmark · integration against real Postgres · end-to-end slice · core purity · evidence pack, `performance.md` and `chaos-results.md` drift checks · compose health · full demo stack (NFR-8) · security scan (bandit, pip-audit, trivy, gitleaks, SBOM, log secret scanner) · nightly chaos. `release.yml` is tag-triggered and has never run against a real tag |
| **Specs** | 14 (`specs/01`…`14`), each written before its code |
| **ADRs** | 100 (ADR-001…ADR-100) |

---

## 2. Tickets

### Done

| Area | Done | Deferred |
|---|---|---|
| Specs, models, tokens, attenuation, SDK (T-001…T-011) | T-001…T-009, T-011 | T-010 |
| Ledger, leases, invariants, sibling budgets (T-012…T-017) | all (T-015 in BC-03) | — |
| PEP, decision pipeline, extractor, pool, emitter, Cedar, thin slice, bundles (T-018…T-025) | all | — |
| Activation gate, Cedar UI, NL compiler (T-026…T-031) | all (T-031 in APICTA-01 Part D) | — |
| Drift (T-032…T-036) | T-032, T-033, T-036 | T-034, T-035 |
| Escalation, revocation, Bloom cache, subtree revocation (T-037…T-040) | all | — |
| MCP, Keycloak, SPIRE (T-041…T-044) | T-043; `tools/call` extraction of T-042 in APICTA-06 | T-041, T-042, T-044 |
| Console screens, Grafana/OTEL, escalation UI (T-045…T-050) | all | — |
| Red team, chaos, load, security scan, evidence pack, deployment (T-051…T-056) | all | — |
| Demo and submission (T-057…T-061) | — | T-060 |

What each ticket delivered, and what it found, is in `JOURNAL.md`. Work done outside a
ticket number — the settlement path (ADR-049), the scheduled reaper (gap 27), the Datalog
reader (gap 2), the tool catalogue and per-path roles (ADR-069), lease renewal on a timer
(ADR-070) — is there too, under the fix queue.

### Remaining

**The sprint is [`BUILDER_TICKETS.md`](BUILDER_TICKETS.md)** (from 2026-12-03) — eight
tickets for the International AI Builders Congress: the ledger moved inside Postgres with one
login per PEP, effective authority, adaptive leases, the exposure graph and its experiment, a
signed custody graph, a taint graph, and the demo script. APICTA is no longer the target; its
sprint, [`APICTA_TICKETS.md`](APICTA_TICKETS.md), finished all nine tickets on 2026-10-18.
BC-08 supersedes the remaining parts of T-057…T-059 below.

**BC-01 is done (2026-12-03).** Each PEP connects to Postgres as its own login, which can call
`ledger_acquire`, `ledger_release` and `ledger_commit_batch` on its own leases and write no
ledger table (migration `0011`, spec 04 §18, ADR-085). A compromised PEP can no longer raise a
ceiling, erase spend, mint or steal a lease, approve an escalation or rewrite the audit trail.
It can still lease through `ledger_acquire`, up to its share (BC-03). Shown by
`make demo-hijack`. Still open: the PEP's own
direct calls to its upstream tool.

**BC-02 is done (2026-12-03).** A spawn is checked against the parent's whole chain and refused
naming the ancestor that set each limit; `/run` and the identity tree show the chain (ADR-086,
gap 42 closed).

**BC-03 is done (2026-12-03).** `ledger_acquire` caps what each PEP login may draw from a pool:
`max_fraction × total` per `share_window`, a quarter per hour by default, set per mandate
(migration `0012`, spec 04 §18.3, ADR-087). A PEP cut off within one window has drawn at most
one share of each pool — every pool on the ledger, as BC-04 found; past it Postgres answers `capped`, which the PEP retries and
does not mistake for an exhausted mandate. `/budgets` draws each login against its share, and
`make demo-hijack` ends with the drain attacks capped. Adaptive sizing (T-015) is built and off
by default: measured against fixed 5,000 it trades fewer round trips for 2–58× the stranded
budget, and no setting won on all three measures (`docs/benchmarks/lease-sizing.md`). Gap 8 is
closed.

**BC-04 is done (2026-12-04).** Before anything runs, `/v1/exposure/{task_id}` gives every agent
and every PEP login its worst case if hijacked: an upper bound, the rule that sets it, and the
assumptions it rests on (spec 11, ADR-088). The identity tree overlays it and draws an agent's
attack path. Two findings: a token's spend ceiling is checked per call, so it does not bound a
hijacked agent (the pool and the capped logins' draw rate do); and a PEP login can lease from
every pool, not only the mandates it serves (spec 04 §18.3 claim 4 corrected). The PEP bound is
tight: `make demo-hijack` prints it, attacks, and the drain moves exactly that amount. A PEP's
direct calls to its own upstream are shown as unbounded, which is what they are.

**BC-05 is done (2026-12-04).** The first comparison of AgentIAM's budget path against the
designs it replaces (ADR-089, `make bench-exposure`, `docs/benchmarks/exposure.md`). It runs
six designs as models over one seeded trace, and AgentIAM's model is checked against the real
ledger decision for decision. Without a cap, every shared design loses 77–87% of the pool to
one compromised PEP in the first hour. With one, the loss is the share exactly: 10% loses 10%
and refuses nothing on even and skewed demand, where the static split loses 15–20% and refuses
up to 16%. Under a one-hour burst no share beats the static split on both axes. Two costs of the
deployed lease are now measured. Renewal makes 240 round trips per PEP-hour at this load, more
than B1's 57 but none on the request path. A two-minute ledger outage refuses about 80% of the
requests made during it. `research/lease-plan.md` GAP-D is closed for the budget path.

**Acted on after BC-04 and BC-05 (2026-12-04).** `ledger_acquire` now refuses an expired
mandate, for every caller (migration `0013`, spec 04 §18.5, ADR-090), so a hijacked PEP no
longer reaches expired mandates' pools; settlement of what was leased before expiry is
unchanged. The default share stays at 25%: a 10% default would refuse the demo's own ৳75,000
payments, so a mandate lowers its share instead (ADR-087, revisited). Not acted on, with
reasons: pinning logins to pools (changes no figure in the demo; spec 11 §6), a cumulative
per-token ceiling (per-agent allocation rows already bound an agent cumulatively), and fewer
lease renewals (no request waits on them).

**BC-06 is done (2026-12-04).** Every record is signed by the PEP that wrote it, with a key
bound to that PEP's database login. The audit service seals the chain into signed RFC 9162
Merkle checkpoints and signs every approval (spec 12, ADR-091, migration `0014`).
`/custody/{decision}` exports a payment's whole custody as one file, verifies it, and draws it
from the person to the trust anchor. `scripts/verify_custody.py` checks the same file with the
audit public key and no database, and `make demo-custody` changes one byte and shows the
verifier name the signature that broke. Two attacks the hash chain missed are now caught: a
hijacked PEP writing a record in a neighbour's name, and an owner rewriting the chain with
every hash recomputed (`verify_audit_chain.py --audit-key`). Cost: the drain task does 179 µs
of work per record instead of 145 µs, none of it on the request path.

**BC-07 is done (2026-12-04).** A payee that came out of an untrusted document, and that nothing
trusted in the task vouches for, escalates with `TAINTED_ARGUMENT`, and the record names the
read it came from (spec 13, ADR-092, migration `0015`). The PEP indexes what it serves on
routes declared `untrusted` or `trusted`, as digests, before the agent holds the whole
response, and shares them across PEPs through Redis. An approval now pins the payee it
approved into the elevated token, so it pays that payee and no other
(`PINNED_ARGUMENT_MISMATCH`), which closes a gap that had nothing to do with taint: approving
৳75,000 to one account used to approve it to any. `make demo-taint` runs the beat on the stack;
the identity tree joins reader to payer with an orange edge. Measured (`make bench-taint`):
6 of 8 injected forms escalated, the 2 missed being ones the model has to compute; 1 of 4
honest payments escalated, against 4 of 4 for the lineage design it replaced.

**The research gaps are closed (2026-12-05), except GAP-E.** A PEP login's lease runs on the
ledger's clock (ADR-093, migration `0016`): a lagging PEP's lease had been reapable while live.
A lease is never released while settlements against it are queued (ADR-094): CH-6 measured ৳660
of ৳3,000 lost without it in its first run, ৳430 of ৳2,990 in the committed one
(`CH-06-before.json`). All twelve chaos scenarios run (`chaos-results.md`). The protocol
model is committed and checked against the SQL (`lease-model.md`). The compromised-PEP
experiment found the books and the pool bounded but not money sent to a trusting upstream;
**spend vouchers close that** (ADR-096, spec 14, migration `0017`): when the payment rail
counts against a per-lease voucher, an under-reporting login moved ৳125,000, one share, against
৳2,276,163 unwitnessed, and an honest renewing PEP was charged what it spent
(`compromised-pep.md`). Off by default; `deployment.md` §3 turns it on. The bound is
model-checked, each of six safeguards shown necessary, and the model replayed against the real
ledger and witness (`voucher-model.md`). The witness writes every payment to a synced journal
before the money moves, so a crash forgets nothing, at 0.44 ms a payment (ADR-098,
`witness-journal.md`). Who must collude to break the bound is measured
(`tests/integration/test_collusion.py`).
Every ledger statement a PEP sends is now bounded (ADR-095): CH-6 at
small leases found top-ups, releases and audit writes waiting for ever on a dead connection.
With it a partitioned PEP shuts down in 35.1 s without the partition healing, which closes
gap 21. NFR-2 still needs a second machine (gap 46). Against real gateways from their own images (ADR-099, `versus.md`): agentgateway's local limit paid 300 of a 100-payment budget on three replicas, LiteLLM's default 185 with Redis down; their safe settings held by refusing everything while a store was down; AgentIAM held 100 in all 18 runs and kept paying from its leases.

| Ticket | State |
|---|---|
| **T-057** Demo scenario scripting | **Superseded by BC-08.** `DEMO.md` runs nine beats, each one command or one page: `demo-seed`, `demo-agent`, `demo-conc`, `demo-taint`, `demo-hijack`, `demo-custody`, `demo-mcp`, plus `/run`, `/policy` and the tree's revoke. Goal drift is not a beat: it needs the opt-in Ollama model and a route with drift on, and no `make demo-drift` exists (`MASTER.md` §7.8) |
| **T-058** Failure drills | **Superseded by BC-08.** `DEMO.md` §3 has F-1…F-13 with recoveries, including the BC-07 and BC-06 beats. Rehearsing them is the presenters' job; the checklist is `DEMO.md` §6 |
| **T-059** Submission package | Not started. `PLAN.md` §19 |
| **T-061** OSS release (reduced) | Public repo, README, demo video. Whether the repo goes public is a team decision |

### Deferred — 7 tickets

Each has a resumption trigger, recorded in `PLAN.md` §21.

| Ticket | Why | Resumption trigger |
|---|---|---|
| T-010 | Token reference for oversized chains. **Measured unreachable**: at `max_depth = 8` a token is 4,892 base64 chars — 60% of the 8 KB limit (ADR-006) | `max_depth` above ~16 |
| T-034 | Drift dataset — 2,000+ labelled pairs, weeks of human labelling | Research phase |
| T-035 | Calibrated drift classifier | After T-034 |
| T-041 | MCP streamable-HTTP gateway: `initialize`, scope-filtered `tools/list`, SSE. The HTTP PEP proves the pipeline; MCP is the adoption path | Adoption push |
| T-042 | MCP scope extractor. **`tools/call` is built** (APICTA-06, ADR-082); what is left is "tested against ≥ 3 real MCP servers" — there is one stub | With T-041 |
| T-044 | SPIRE workload identity. The original rationale — "mTLS gives the same outcome" — does not hold: there is no TLS between any services (§3) | Enterprise SPIFFE requirement, after TLS exists |
| T-060 | Paper draft. BIIN scores the demo and report. The research track is planned in `research/` | Post-BIIN |

**Built in reduced scope:** 8 of 9 caveat kinds (`RateLimit` dropped) · Cedar only, no OPA ·
2 of 4 Grafana dashboards · 22 of 33 red-team attacks · all 12 chaos scenarios, but CH-9's
expectation is not met by design (drift fails open) · 100 and 500 RPS load profiles, and 500 could not be offered on one machine · drift features f1, f2, f5 of
six · no `mutmut` run.

---

## 3. Presented as working, but not wired

Found by an audit of the running system on 2026-10-16. Each row is something the console or
the docs present as working that is not connected to anything. Either wire it or reword the
claim; `MASTER.md` §8 has the talk-track version.

| What the console or docs say | What is actually true | Gap |
|---|---|---|
| "One URL change to install" (MCP gateway) | MCP `tools/call` over HTTP runs the same ten steps and is decided as REST is (APICTA-06; `make demo-mcp` checks every refusal layer against REST). But only `tools/call` is mapped: a stock MCP client's `initialize` is refused as unmapped (the SDK's `Client` sends it first — read from `mcp` 2.3.0), there is no scope-filtered `tools/list`, and SSE is forwarded uninspected. A raw JSON-RPC client works; an off-the-shelf one does not, yet | T-041 |
| Drift detection | Rule-based v0, three of six features, opt-in Ollama profile, NFR-9 never measured. Every demo route has drift `off` | — |
| "mTLS in place; SPIFFE deferred" (`PLAN.md` T-044) | No TLS between any services | — |
| "Full OpenAPI is generated and committed to `docs/openapi/`" (`PLAN.md` §8) | The directory does not exist | — |
| "Model-checked" (spec 04 header) | 400 random interleavings in a scratchpad script that was never committed | — |
| Roles are attested | A static JSON map read at boot | 28 |
| The overview's "Real-Time Enforcement Radar" | Shows the three *oldest* decisions, with operation `execute`, resource `system` and latency `sub-ms` — fields the API does not send, and a literal string. The records it stands in for read `invoice:read`, `invoice_api`, 4–24 ms | 39 |
| The overview's ✓ guarantees (balance invariant, reaper, hash-chained audit) | Static text, ticked whatever the system's state: it showed ✓ for the audit chain while *Verify chain* reported it broken | 40 |

`research/gap-analysis.md` and `research/threat-model.md` §6 list the rest of the
claim-versus-code mismatches.

---

## 4. Known gaps

Open gaps only, most consequential first. Closed gaps keep their numbers and their original
findings in `JOURNAL.md`'s appendix; a number is never reused.

| # | Gap | Impact if left | Where it lands |
|---|---|---|---|
| 28 | **An agent's Cedar role is static deployment configuration.** ADR-069 gave the PEP a per-agent role source — `AGENTIAM_PEP_ROLE_ASSIGNMENTS_PATH`, a JSON map of delegation path to role — which is what made the shipped bundle's `principal.role != "senior"` forbid able to discriminate at all; before it, one process-wide `default_role` made every role-conditioned policy always-on or always-off. It is organization-asserted (ADR-057 unchanged: never the parent's claim in the token) and keyed on the *path* rather than the `agent_id`, since the id is written by the delegating parent | Roles do not rotate, expire or attest, and an agent the organization has not written down gets `default_role`. Adding or re-roling an agent needs a file edit and a PEP restart. One residual is refused at boot rather than at request time: an ancestor assigned *less* than its own descendant could mint that descendant, so `_refuse_widening_roles` rejects the shape | Attested roles from an issuer are the real answer; mandates and policy are now issued and published (gaps 7, 25, 26 closed), roles are not, and the path-keyed map is what is available until they are |
| 6 | **A1 re-verification is manual.** The security rests on biscuit scoping block facts; nothing fails if a library upgrade changes it | Silent collapse of INV-1 on a dependency bump | Partly covered: `tests/security/test_datalog_labels.py` shows an injected `admin(true)` block fact is invisible to the authorizer. Nothing injects `operation`, `scope`, `requested` or `current_depth` — see §6.1 |
| 14 | **Coverage is reported but never gated.** No `fail_under` in `pyproject.toml`, and CI's `quality` job uploads `coverage.xml` without asserting on it. This page claimed 100% across four packages while the tree measured 98% | The "core stays at 100%" rule is discipline, not a check. It has already slipped once — `agentiam-core` dropped to 96% during T-033 and was caught by hand, not by CI | One line in `[tool.coverage.report]`, plus a per-package floor for `agentiam-core` |
| 4 | **`mutmut` not yet run.** T-009 asks for ≤10% surviving mutants on `attenuation.py` and `caveats.py` | Coverage says the lines run; mutation says the assertions bite. Untested claim | One run; `evidence-pack.html` states it has not happened |
| 10 | **`tests/integration/test_budget_schema.py` duplicates `conftest.py`'s fixtures.** T-012 predates the shared conftest; noted in its header and left alone | Two copies of the container and migration fixtures drift apart | Same cleanup as §4.3 |
| 12 | **No HTTP trailer support, and none available.** Measured across httpx, Starlette and uvicorn: no layer exposes trailers (ADR-020) | One T-018 acceptance criterion consciously unmet. Costs nothing for the demo; trailers are rare on HTTP/1.1 | Only reopens if T-041 (MCP, deferred) needs them — and the fix would be in the ASGI server, not here |
| 35 | **The deployed PEP's recorded decision latency is ~1–2 ms, not the 0.43 ms in-process figure.** `latency_us` spans `authorize()` steps 1–7. Measured on the demo stack (APICTA-05): warm, a scope refusal records 0.8–2.0 ms and an allowed read 1.1–2.6 ms; the first request after idle, 11.7 ms. T-053's 145 µs `decide()` + 209 µs `verify()` is the in-process benchmark and does not include extraction, chain-identity parsing, principal resolution or a containerized host. `DEMO.md` beat 3 said *"Denied in 0.4 ms"* with the latency panel visible, which shows the recorded number | A presenter quoting 0.4 ms beside a panel reading 1.7 ms | First reading, from `flamegraph.svg` (APICTA-08's uncounted 100 RPS pass on the load harness): `pipeline.authorize()` is 37% of the PEP's on-CPU samples — `verify()` ~10, `decide()` ~10 (Cedar 7.5), and parsing the token's block source for its principal and caveats ~10, which NFR-1's figure does not include; the upstream call is 20% and response streaming 9%. Not yet a breakdown of the recorded 1–2 ms on the demo stack, which this harness is not |
| 39 | **The overview's enforcement radar shows placeholder data as live.** `overview.html:362–379` reads `d.action`/`d.resource` (absent; the API sends `scope`/`tool_id`), prints the literal `sub-ms`, and `GET /v1/decisions?limit=3` returns the oldest records, not the newest. Found by the 2026-10-18 browser pass | The first page a judge sees misstates what the PEP decided and how fast. Measured: the three rows shown were seq 1–3, recorded at 23.6, 4.4 and 5.0 ms | Read `scope`, `tool_id`, `latency_us`; fetch the newest (the decisions stream's last rows) |
| 40 | **The overview's three ✓ guarantees are static** (`overview.html:134–136`) | A ✓ beside "Hash Chained Audit" while the chain is broken is a claim the page cannot back | Drive each from `/readyz`, the invariant sweep and `verify_chain`, as the invariant lamp already is |
| 41 | **The escalation queue goes stale after an approve.** The server records it (`200`, gone from `GET /v1/escalations`), but the list keeps it as PENDING beside an empty detail pane until a reload | On stage, the CFO's approval looks as if it did nothing | Re-render the list after a successful approve or deny |
| 43 | **`/run`'s Role field has no effect on authorization.** Roles come from the role map by delegation path (ADR-069), so only seeded names (`agt-payer`, `agt-treasury`, …) are senior: a judge's agent named anything else is refused `POLICY_DENIED` on every payment whatever "Role" says | Beat 4 handed to a judge fails confusingly unless they name the agent `agt-payer` | Say so on the form, or let `/run` record organization-asserted roles for the agents it mints (gap 28's direction) |
| 44 | **The offline compiler's approval shape can never be activated against the corpus.** "Payments over N need approval" passes its own three tests and fails 5 of 51 corpus cases (`beat4_payment_at_ceiling`, …) at ৳40,000 and ৳60,000 alike, so activation is refused. `DEMO.md` F-1 named it as a rehearsed sentence (corrected 2026-10-18) | One of the six "demo shapes" is not demonstrable end to end; "Quarantine agent agt-payer" is | Decide whether the corpus cases or the template are wrong — they disagree about whether an approval requirement may apply to an at-ceiling payment |
| 45 | **Cosmetic, from the browser pass.** Identity-tree labels overlap on nearby nodes and the root shows the principal id; the decision drawer renders "@block 2block 2's"; the `/run` task card lacks the panels' box styling; the Cedar editor's `v3.2` label does not match the bundle serial | Polish before stage | One pass over the console CSS and labels |
| 36 | **The console names the wrong block for a failing caveat.** `CaveatRef.block_index` is the caveat's position in the flattened list `token_caveats()` returns, and `explain()` prints it as *"block N"*. Measured live: the doc reader's scope refusal reads *"block 0's scope_subset caveat"* — block 0 is the authority block, and the caveat sits in block 1 — and a depth-2 settlement agent's ceiling reads *"block 3"* on a chain with blocks 0–2 | The drawer points an operator at the wrong delegation step. The reason code and caveat kind are right | Carry the block index through `token_caveats()` (one block per caveat group), or print the caveat kind without a block number |

---

## 5. Open follow-ups from the manual passes

The full entries are in `JOURNAL.md` under "the fix queue", with their original numbers.

| Item | What | Done when |
|---|---|---|
| 46 | **Run NFR-2 on two machines.** *(Numbered 21 until 2026-12-05, which duplicated the partitioned-shutdown gap every citation means.)* Re-measured on one host with the deployed composition (APICTA-08, ADR-083): 100 RPS enforcement p99 7.995–9.364 ms across three runs, worst past the 8 ms budget, the generator on schedule; at 500 RPS the PEP's bare hop peaked at 331–342 RPS while the stub alone reached 497.5. The tooling for two hosts exists and was checked across a network boundary, not on two machines | `run_load_test.py --role server` on one machine, the printed `--role client` command on another, then `make benchmarks`: `performance.md`'s "NFR-2 across two machines" section fills in |
| 23 | **One unexplained integration-job failure** at `ec616d1`, not reproduced in four local runs. `pytest-randomly` is not installed, so `-p no:randomly` does nothing | If it recurs, read the failing test's name from the Actions log first |
| 30 | **No demo beat shows role discrimination.** Both role-conditioned forbids are enforced, but every agent that can reach `payment_api` holds a senior role | A seeded agent with `payment:initiate` and no senior role is refused with `POLICY_DENIED`, and `DEMO.md` points at it |
| 33, 34 | Operational, no fix intended: demo tokens expire 8 h after seeding; re-seeding a used volume leaves older generations in the identity tree | Documented in `RUNNING.md` |

---

## 6. Improvements worth making

Not in any ticket. Ordered by value per hour.

### 6.1 Pin assumption A1 with a test — **high value, ~30 minutes**

The design rests on biscuit scoping block facts so a later block cannot widen authority
(`threat-model.md` §4). `tests/security/test_datalog_labels.py` shows an injected
`admin(true)` fact is invisible to the authorizer; nothing does the same for the facts that
matter. A test that appends a block injecting `operation`, `scope`, `requested` and
`current_depth` facts and asserts it authorizes nothing it was narrowed out of turns *"we
checked once"* into *"CI checks every push"*. It is also the guard against a `biscuit-python`
upgrade silently collapsing INV-1 (gap 6).

### 6.2 Gate coverage — **high value, ~15 minutes**

One `fail_under` line in `[tool.coverage.report]` plus a 100% floor for `agentiam-core`
(gap 14). It slipped once during T-033 and was caught by hand.

### 6.3 Property-test the `to_datalog` / `evaluate` agreement — **high value, ~1 hour**

The conformance suite covers 60 hand-written cases. The agreement is a security property
(ADR-008), and T-009's generators already exist. A hypothesis property searches the space
rather than the cases someone thought of — the move that found ADR-011.

### 6.4 Finish the test-fixture module — **medium value, ~40 minutes**

`tests/fixtures/tokens.py` holds `a_mandate()`, `a_root_client()` and a frozen clock; four
older modules still carry near-duplicate copies. The integration side has the same problem
(gap 10). Adding the deterministic keypair and golden depth-4 chain `PLAN.md` §10.4 asks for
would make integration tests cheaper to write and comparable.

### 6.5 Make the milestone review a script — **medium value, ~1 hour**

`ENGINEERING-RULES.md` §4 and §5 define a self-review checklist and a spec-drift check. Several
items are mechanical — TODOs without ticket ids, deny paths not mapped to a reason code, floats
near money, I/O in core. A `scripts/review.py` would make them reliably run rather than
reliably intended.

### 6.6 Record the `biscuit-python` version in the evidence pack — **low value, ~15 minutes**

Every measured claim in specs 01–03 is "against `biscuit-python` 1.x". Surfacing the exact
locked version next to the measurements makes them reproducible by a reviewer.

### 6.7 CI on Windows — **low value, ~30 minutes**

Two problems so far were platform-specific (mojibake, the missing `make`), and the SBOM is
OS-dependent. A Windows job would catch path, encoding and line-ending issues at push time.

---

## 7. Risks currently live

From `PLAN.md` §17, with the current reading.

| Risk | State |
|---|---|
| **R-2** Python latency undermines the story | **In-process: retired.** `decide()` is 261 µs p99 with real Cedar and real Datalog, inside NFR-1's 1 ms (re-measured 2026-10-18). **Under load: open, and sharper.** At 100 RPS enforcement p99 straddles 8 ms (7.995–9.364 ms) with the generator on schedule, and at 500 RPS one PEP process cannot carry even its own proxy hop on this host (331–342 RPS). The two-machine run (§5 item 21) tells whether that is the host or the process |
| **R-3** Lease protocol bug found late | **Reduced.** Protocol modelling in T-004 found one (ADR-009), guard-proof testing in T-014 a second (ADR-017), and the chaos suite found the double spend (gap 23, closed). Not formally model-checked (§3) |
| **R-8** Single developer, no second reviewer | Live and structural. Mitigated by specs-first and property tests |
| **R-6** Scope creep | Holding. Every deviation is an ADR with a stated cost |
| **R-1** Others ship equivalent agent IAM | Tracked in `research/related-work.md` §4: attenuation and single-node budgets have prior work; the distributed lease half is still unclaimed |
