# Builders Congress Sprint — Tickets

The plan for the **International AI Builders Congress · Idea to Unicorn**, replacing the APICTA
sprint ([`APICTA_TICKETS.md`](APICTA_TICKETS.md), all nine done; APICTA is no longer the
target). Written 2026-12-03 against `ac72162`.

**What the sprint is for.** Two things a judge should leave with:

1. **Deep tech that holds up.** A hijacked enforcement server cannot overspend the shared
   budget, and the system can *say in advance* how much any agent or server could lose — a
   number the chaos suite then checks. The lease
   protocol itself is prior art; bounding a compromised enforcement point is not.
2. **A demo they remember.** Every ticket below ends in a beat a judge can watch, live, in
   under a minute.

**Out of scope for this sprint:** drift detection (left as it is), a graph database (Postgres
does everything here at this scale), graph-based drift. [`ENGINEERING-RULES.md`](ENGINEERING-RULES.md)
governs how each ticket is done.

---

## 1. Execution order

| # | Ticket | Size | Demo beat | Why here |
|---|---|---|---|---|
| 1 | **BC-01** Ledger operations inside Postgres, one login per PEP | L | *Hijack a server live* — its attacks on the books are refused | The foundation: without it the bound BC-03…BC-05 show is false. Money path. Migration `0011` |
| 2 | **BC-02** Effective authority | S | *Click an agent: see who narrowed it, and to what* | Independent and quick. Fixes gap 42, the `/run` page claiming a ceiling the token never honours |
| 3 | **BC-03** Adaptive lease sizing, capped in the database | M | *Each PEP drawn against its share; the hijacked one stops at the line* | T-015 + gap 8. Sets the slice size BC-01 bounds a hijacked PEP to. Money path |
| 4 | **BC-04** Exposure graph | L | *"If this is hijacked, worst case ৳X" — then hijack it and measure* | Needs BC-01 and BC-03, or the number it shows is not true |
| 5 | **BC-05** Compromised-PEP experiment and baselines | M | The trade-off curve, in the evidence pack | The research table. Validates BC-04's numbers |
| 6 | **BC-06** Signed custody graph | L | *An auditor verifies a payment's whole chain with one public key* | Answers HDP (signed hops). Upgrades tamper-evident to third-party verifiable |
| 7 | **BC-07** Taint graph | M | *The injected invoice turns the reader orange; its payment goes to a human* | Builds on the live-agent beat (APICTA-05) |
| 8 | **BC-08** Demo script and rehearsal | S | The whole 3-minute run, plus failure drills | Last: it scripts what the others built |

After the sprint, from the pitch's *Next* slide: the full MCP gateway (T-041/T-042) and policy
rules in Bangla. Neither is scheduled here.

## 2. Constraints that cross tickets

- **Migrations in execution order:** `0011` BC-01, then BC-03, BC-06, BC-07 as needed.
  Renumber before writing if the order changes.
- **The PEP hot path stays network-free.** BC-01 changes only the ledger calls, which already
  run off the request path (lease top-ups, the settlement queue, the audit emitter).
- **The pool invariant and fail-closed behaviour are never weakened.** BC-01 and BC-03 touch
  the money path: `make test-integration` and `make chaos` green before DONE.
- **No number on screen that the system cannot back.** BC-04's exposure figure is an upper
  bound with its assumptions stated, and BC-05 measures it.
- **Claims.** A ticket that makes a claim true updates `MASTER.md` §8 and `STATUS.md` in the
  same commit; one that finds a claim false says so there.

## 3. Status

| Ticket | Status |
|---|---|
| BC-01 | DONE 2026-12-03 — integration 393 passed, chaos 10/10; `make demo-hijack` |
| BC-02 | DONE 2026-12-03 — ADR-086; a widening is refused at spawn naming the ancestor; `/run` and the tree show the chain |
| BC-03 | DONE 2026-12-03 — ADR-087, spec 04 §18.3; migration `0012`; `make demo-hijack` ends 10 refused, 2 capped; `make bench-lease-sizing` (adaptive measured, stays off) |
| BC-04 | DONE 2026-12-04 — spec 11, ADR-088; `/v1/exposure/{task_id}`; the tree's overlay; `make demo-hijack` predicts, then measures exactly the prediction |
| BC-05 | DONE 2026-12-04 — ADR-089; `make bench-exposure` → `docs/benchmarks/exposure.md` and `exposure-curve.svg`; the model checked against Postgres |
| BC-06 | DONE 2026-12-04 — spec 12, ADR-091; migration `0014`; `/custody/{decision}`, `scripts/verify_custody.py`, `make demo-custody`; integration 448 passed (the 5 failures are this host's Docker clock, 11 min ahead), chaos 10/10 |
| BC-07 | DONE 2026-12-04 — spec 13, ADR-092; migration `0015`; `make demo-taint`, `make bench-taint` (6 of 8 injected forms, 1 of 4 honest payments; lineage 4 of 4); `/v1/taint/{task}` and the tree overlay; approval pins. Unit 3,577 passed (plus one Windows-only permission test and one benchmark-file ordering side effect, both known), integration 457 passed with none failing, chaos 10/10 |
| BC-08 | DONE 2026-12-04 — `docs/DEMO.md` rewritten as the Builders Congress runbook (3-minute video shot list, 10-minute live run of nine beats, 13 failure drills); the deck's demo, impact and Next slides and both scripts updated; beats 2, 5, 8 and 9 rehearsed on the stack. Rehearsal found F-12 (a pre-0014 volume fails custody, now named by `demo-custody`) and the tree's strips rendering empty |

---

## BC-01 — Ledger operations inside Postgres, one login per PEP

- **Closes:** `research/lease-plan.md` GAP-A; supersedes `research/decisions.md` RD-2's grant
  list; `research/threat-model.md` P4 against A4
- **Money path.** `make test-integration` and `make chaos` green before DONE.

**Problem.** Every PEP connects as `agentiam`, which is a superuser in the Postgres image, so a
compromised PEP can rewrite `budgets.total`, erase spend, or delete the audit chain. RD-2 planned
column-level grants (`UPDATE (leased, committed)` on `budgets`, `INSERT` on `leases`, one shared
PEP role). Reading the ledger against that plan finds three ways it still fails:

1. `UPDATE budgets SET committed = 0` is within the grant and satisfies `ck_budgets_invariant`,
   so a compromised PEP erases the record of spend and the honest PEPs spend the budget again.
   Overspend is unbounded.
2. `INSERT INTO leases` lets it write a lease of any size, then settle against it.
3. One role for every PEP lets it `RELEASE` another PEP's live lease. That PEP goes on spending
   locally, its settlements are refused as late commits (G3), and the money is back in the pool:
   overspend up to that lease.

**Design.**
- `ACQUIRE`, `RELEASE` and `LEDGER_COMMIT` become `SECURITY DEFINER` functions in Postgres,
  carrying guards G1–G4 unchanged. The PEP group role gets `EXECUTE` on those three and no
  write on `budgets`, `leases`, `reservations` or `reconciliation_anomalies`.
- **A lease belongs to the login that took it.** `leases.holder` is set from `session_user`
  inside `ACQUIRE`; `RELEASE` and `LEDGER_COMMIT` refuse a lease another login holds. One login
  per PEP instance.
- `ACQUIRE` caps `expires_at` at the ledger's clock plus a maximum TTL, so a held slice is
  bounded in time as well as amount.
- Audit: `INSERT` on `audit_records`, no `UPDATE`/`DELETE`; the head row is updatable, so a
  compromised PEP can break the chain (detected by `verify_chain`) or append records, never
  rewrite earlier ones.
- Escalations: `INSERT` restricted by row-level security to a pending row with no grant; no
  read of the `grant` column, which holds elevated tokens.
- `agentiam_controlplane.db.ledger` keeps its Python signatures and calls the functions, so
  every existing caller and test keeps working and exercises the SQL.

**What it buys, stated exactly.** A compromised PEP can move money in the books only through
the ledger's three functions, on leases its own login holds, each expiring within the hour.
**In amount it needed BC-03:** under BC-01 alone `ledger_acquire` granted up to what the
budget had available, so a hijacked PEP could keep leasing until the pool was empty. BC-03's
per-login cap turns "one slice" into a fixed number. It cannot change a ceiling, erase
spend, touch another PEP's lease, approve an escalation or rewrite history. **It does not**
stop that PEP calling its own upstream tool directly with the tool's credentials — closing that
needs the tool to verify a ledger-issued authorization, which is future work.

**Steps.** Spec 04 §18 and ADR-085 → failing tests: every legitimate ledger, settlement, audit
and escalation operation as a restricted login, and each attack above refused → migration
`0011` → `ledger.py` → provisioning script, compose and k3s → `make demo-hijack`.

**Demo beat.** `make demo-hijack` connects as `pep-1`'s own database login and runs the
attacks — raise the ceiling, erase spend, release another PEP's lease, rewrite an audit record,
approve an escalation — each refused by Postgres, while the invariant lamp stays green.

---

## BC-02 — Effective authority

- **Closes:** `STATUS.md` gap 42; the identity tree's narrowing story

**Problem.** `/run` lists the ceiling an agent *asked* for. A child spawned at ৳9,000 under a
৳5,000 parent is accepted and listed at ৳9,000, while the token enforces ৳5,000. Nowhere does
the console show *which ancestor* narrowed what.

**Design.** Compute an agent's effective authority as the chain the token already carries: per
delegation hop, the scopes and ceilings that hop held and what it removed. Refuse a widening at
spawn — `attenuate()` takes `ancestor_caveats` for exactly this — instead of accepting and
silently clamping. Show the chain in the identity-tree panel and on `/run`.

**Demo beat.** Click any agent: *"৳500,000 (Farhana, task) → ৳75,000 (procurement) → ৳9,000
asked, ৳5,000 granted (capped by agt-payer)"*. Try to spawn a child wider than its parent: refused
at spawn, naming the ancestor.

---

## BC-03 — Adaptive lease sizing, capped in the database

- **Closes:** T-015 (deferred since M3); `STATUS.md` gap 8. Spec 04 §12 has the algorithm.
- **Money path.**

**Design.** The PEP sizes each request from its observed spend rate over a window; the ledger's
`ACQUIRE` caps what each login may *draw*: `max_fraction × total` per `share_window`, counting
its active leases at `granted` and the ones it closed inside the window at `settled` (spec 04
§18.3, ADR-087). The cap runs inside BC-01's function, so a compromised PEP cannot ask around
it. The first draft capped each grant at `max_fraction × available`; repeated acquires take a
fraction of the rest each time and so take everything, and a cap on what a login *holds* falls
to acquire → settle → release → acquire. Only a cap on draw per window bounds both. Re-measure
fixed against adaptive under a steady and a bursty profile: refusal rate, round trips and
stranded budget.

**Result.** The cap holds: a login's draw never exceeds its share, proved in §18.3 and
pinned by raw-SQL tests run as a PEP login, two of which turn red when the cap is removed.
Adaptive sizing is built and **off by default**, because the measurement says so
(`docs/benchmarks/lease-sizing.md`): with spec 04's defaults it makes 6 round trips instead of
33 under steady load but strands 11.3× the budget, and 57.6× under bursts. No adaptive setting
beat the deployed fixed 5,000 on all three measures.

**Demo beat.** `/budgets` draws each PEP login against its share: a hard line at the share,
the fill for what it has drawn this window, a tick for the lease it holds. `make demo-hijack`
then runs the drain attacks as `pep-1`: it gets its share and Postgres says `capped`.

---

## BC-04 — Exposure graph

**Problem.** No one can say, before anything runs, how much an agent or a PEP could lose if it
were hijacked. Risk teams ask that first.

**Design.** A graph over what already exists: principals → tasks → mandates → agents
(delegation edges, carrying scopes and ceilings) → tools and recipients; PEPs → leases → pools.
For each node, the worst case if it is compromised: for an agent, the most its token and every
token it could still mint can spend (bounded by its ceiling and the pool); for a PEP, what it
holds (BC-01, BC-03). Attack paths: the edges from a node to a critical tool or a payment.
Postgres queries, no graph database. Every figure is labelled an upper bound with its
assumptions.

**Demo beat.** The identity tree gains an exposure overlay: *"worst case if hijacked: ৳45,000"*.
Click *simulate*: the reachable paths light up red. Then the chaos harness hijacks that PEP for
real, and the measured loss lands under the number.

**Result.** Spec 11 and ADR-088. Every figure is a short proof over rules already enforced,
computed by `agentiam_core.exposure` from plain facts and served at `/v1/exposure/{task_id}`.
Building it found two things the design above assumed wrongly:

- **An agent's ceiling does not bound it.** `BudgetCeiling` is checked per call, so a ৳5,000
  token can make any number of ৳5,000 calls. What bounds a hijacked agent is the pool, or the
  rate at which the capped PEP logins can draw from it before the token expires:
  `|logins| × share × ⌈lifetime / window⌉` (spec 11 §3, rule A5). A token with no expiry has
  only the pool.
- **A hijacked PEP reaches every pool, not the ones it serves.** `ledger_acquire` takes any
  mandate id, including an expired mandate's. Spec 04 §18.3's claim 4 now says so, and a
  login's figure sums one slice per pool.

The PEP bound is **tight**. `tests/integration/test_exposure.py` predicts a login's figure, then
drives the ledger's own API as a hijacker would (settle what it holds, release, lease, settle,
release) until Postgres says `capped`. What moved equals the prediction exactly. Removing the
`holding` term from the rule turns that test red, along with two unit tests. Calls a PEP makes
to its own upstream with its own credentials are **not bounded**: the graph draws those edges
as unbounded and the figure says so, rather than leaving them out.

Not built, because none of them changes a figure: principals, tasks and recipients as nodes;
pinning logins to pools (spec 11 §6). The demo's mandate row had no `task_id`, so a task could
not find its pool. `seed_demo` now sets it, through `ensure_row`.

**Demo beat, as built.** On the identity tree, *If hijacked: show worst case* tags every agent
with its bound and the rule that sets it (the reader: ৳0, no scope reaches a spending tool), and
a strip names the worst agent and each PEP login's figure. *Simulate hijack* on an agent draws
its path in red, through the tools to the pool. Clicking a PEP lists its pools and the tools it
could call outside the books. `make demo-hijack` then prints the prediction before the attack,
runs it, and reports *"Measured: the drain leased X BDT before Postgres stopped it; predicted
X. exactly the prediction"*. On the seeded pool X is at most ৳125,000, a quarter of ৳500,000,
less what `pep-1` has already drawn this hour.

---

## BC-05 — Compromised-PEP experiment and baselines

**Design.** Through the chaos harness, a PEP that over-acquires, under-reports, replays and
releases others' leases, against five designs: B1 per-call central lock; static preallocation
(arXiv:2610.00349, the demarcation protocol); fair-share leases (Doorman); B3 fixed leases; B3
adaptive. Measured: loss to a compromised PEP, refusal rate, ledger round trips, behaviour under
partition. Output: `docs/benchmarks/exposure.md` and the trade-off curve.

**Demo beat.** One slide: the curve, and where AgentIAM sits on it.

**Result.** ADR-089. Six designs are run as models of their allocation rules over one seeded
trace: B1, B2 static split, Doorman fair share, B3, and AgentIAM at four shares, with B0 as a
stated row. That is four PEPs on a ৳500,000 pool over an 8-hour day, three demand profiles and
ten seeds. Every design runs under the PEP's own login (BC-01), and B2 is given pinning.
AgentIAM's model is the ledger: `tests/integration/test_compromised_pep_model.py` replays one
trace through the real `ledger_acquire`, `ledger_commit_batch` and `ledger_release` as two PEP
logins. Every decision, grant and take is identical. Counting an active lease at its unspent
remainder turns that test red.

What it found (`docs/benchmarks/exposure.md`):

- **Without a cap, sharing loses what is left of the pool.** B1, Doorman and B3 lose 77–87% of
  it in the first hour.
- **With a cap, the first-hour loss is the share, to the taka.** The share then sets the
  trade-off. On even and skewed demand, a 10% share loses 10% and refuses nothing, against the
  static split's 15–20% lost and up to 16% refused. Under a burst of 30% of the pool on one PEP
  in one hour, no share beats the static split on both axes. 25% loses 25% (static 22%) and
  refuses 7.6% (static 21.6%).
- **The deployed default of 25% loses more in the first hour than the static split.** Its
  advantage is refusing almost nothing. A mandate that wants the static split's loss with
  fewer refusals sets 10%.
- **The share is a rate.** Undetected for four hours, 10% has lost 40%, while the static split
  is still at its 15–22%. Detection is part of the bound.
- **Two costs of the deployed lease, measured for the first time.** Each PEP renews its 60 s
  lease twice a minute whatever it spends, so at this load leases make 240 ledger round trips
  per PEP-hour against B1's 57. None of them is on the request path; every one of B1's is. A
  two-minute ledger outage refuses about 80% of the requests made during it under every lease
  design, 100% under B1 and 0% under the static split. Each lease runs out within its TTL,
  which is what stops a cut-off PEP spending a reclaimed lease.

**Acted on.** `ledger_acquire` refuses an expired mandate (migration `0013`, ADR-090). The
default share stays at 25%, because a 10% default would refuse the demo's ৳75,000 payments.
Spec 04 §12 now says to set the smallest share that covers a mandate's largest payment.

**Demo beat, as built.** `exposure-curve.svg`, one panel per profile: AgentIAM's shares trace a
curve toward the lower-left, the uncapped designs sit at the far right, and the static split
sits above the curve except under a burst.

---

## BC-06 — Signed custody graph

**Problem.** The audit chain is hashed but unsigned, so it is tamper-evident only to someone
without database write access. HDP (arXiv:2604.04522) signs every delegation hop; "every payment
traced to a person" should be verifiable by an outside auditor.

**Design.** Each decision record is signed by the PEP's own key at emit time, and links to the
delegation hops (biscuit blocks are already signed) and the human's approval. Periodic signed
checkpoints of the chain head (closes `STATUS.md` §3's "no checkpoints" row). An export bundle
for one payment, verifiable offline by a separate CLI with public keys only. The custody view
renders it as a graph.

**Demo beat.** Export one payment's custody; an "auditor" laptop verifies it with one command and
no database. Change one byte: the exact signature that fails is named.

---

## BC-07 — Taint graph

**Problem.** The live-agent beat (APICTA-05) shows a prompt injection refused because the
reader never held `payment:initiate`. It does not show what happens when untrusted content
reaches an agent that *does* hold payment authority.

**Design.** A decision record marks when an agent read content from an untrusted source (the
route declares it). Taint propagates down the delegation graph to agents minted after it.
Policy can then require approval for a tainted agent's payment, even within its ceiling.
Enforcement stays in the pipeline; no model decides.

**Demo beat.** The injected invoice turns the reader orange in the tree, and its sibling that
pays goes orange when it acts on the reader's output; its next payment goes to the CFO's queue.

**Built as (2026-12-04): provenance by value, not taint down the tree.** The design above is
the lineage design, and measuring it (`scripts/bench_taint.py`) showed it escalates all 4
honest payments along with all 8 injected forms: every payment follows an invoice read. Built
instead (spec 13, ADR-092): the PEP indexes what it serves on declared routes, and a payee that
came out of untrusted content, with nothing trusted vouching for it, escalates
(`TAINTED_ARGUMENT`); 6 of 8 injected forms and 1 of 4 honest payments. The demo beat is as
written: the reader ringed, the payer filled orange with an edge from the reader, the payment in
the CFO's queue. Added on the way: the approval pins the payee it approved.

---

## BC-08 — Demo script and rehearsal

Replace `DEMO.md`'s APICTA runbook with the Builders Congress one: the 3-minute video
(`pitch/`) and a live version, each beat individually runnable, with failure drills for the new
beats. Supersedes T-057…T-059's remaining parts.
