# Architecture Decision Log

Append-only. Newest entries at the bottom. One entry per non-obvious choice.

Format:

```
## ADR-NNN — <title>
**Date:** YYYY-MM-DD
**Status:** accepted | superseded by ADR-NNN | reversed
**Context:** what forced the decision
**Decision:** what was chosen
**Consequences:** what this costs, and what it rules out
```

---

## ADR-001 — Infrastructure is introduced per-ticket, not front-loaded in M1

**Date:** 2026-08-14
**Status:** accepted

**Context:** The original milestone plan placed the full service stack — Postgres, Redis,
Keycloak, Ollama with a ~5 GB model, OTEL Collector, Prometheus, Tempo, Loki, Grafana — in
Milestone 1, so that an infrastructure owner could work in parallel with protocol development.
This project has a single developer, so there is no parallel track to fill. Front-loading eight
services means one to two weeks of environment debugging before any protocol code exists, and
it de-risks nothing: the real risk in this project lives in the attenuation algebra (§6.3) and
the lease protocol (§6.4), neither of which needs more than a database.

**Decision:** `docker-compose.yml` grows one service at a time, each added by the first ticket
that requires it.

| Milestone | Services present |
|---|---|
| M1 | Postgres, Redis |
| M3 | + Alembic against real Postgres; testcontainers in the test suite |
| M4 | unchanged — the end-to-end slice needs neither Keycloak nor Grafana |
| M5 | + Ollama/Qwen2.5-7B (T-028/T-029), Keycloak (T-043) |
| M6 | + OTEL Collector, Prometheus, Tempo, Loki, Grafana (T-049) |

NFR-8 (cold start of the full stack under 90 s) is measured in M6/M7 once the stack is
complete, rather than chased against a partial stack in M1.

**Consequences:** The correctness core (M1–M4) is reachable in days rather than weeks, and the
first demoable state (T-023) arrives without any dependency on OIDC or observability wiring.
The cost is that infrastructure risk is discovered later — Keycloak realm configuration and the
Grafana datasource wiring are both known multi-hour tasks, and they now land in M5/M6 rather
than M1. This is accepted: those tasks are tedious but low-risk, whereas a lease-protocol
correctness bug found late is project-ending (risk R-3).

---

## ADR-002 — Single-developer execution; role-partitioned planning removed

**Date:** 2026-08-14
**Status:** accepted

**Context:** `docs/ROADMAP.md` was originally written for a three-person team, partitioning
work into Infrastructure, Core Logic, and Demo/Console tracks with a parallelism map across
milestones. This project is executed by one developer.

**Decision:** Scope is unchanged — all seven milestones and all eight demo beats remain in
scope, including the NL→Cedar compiler and drift detection. Only sequencing changes: the three
parallel tracks collapse into one dependency-ordered track, per-ticket ownership columns are
removed, and the "Build / Verify" split is retained because the distinction between writing
code and proving it against real infrastructure remains real for one person.

**Consequences:** Calendar time is longer than the three-person estimate; there is no fixed
submission deadline, so this is acceptable. Risk R-8 in `PLAN.md` §17 ("team member leaves") is
restated as a single-point-of-failure risk. The mitigation is unchanged and already in place:
every contract is specified in writing before implementation, and the property tests on
attenuation plus the invariant checker serve as the standing second pair of eyes on the two
components where a silent bug would be fatal.

---

## ADR-003 — Windows development host; `make.ps1` mirrors the Makefile

**Date:** 2026-08-14
**Status:** accepted

**Context:** Development happens on Windows 11. `make` is not available there, but the Makefile
is a specified deliverable of T-001 and CI runs on `ubuntu-latest`, where it works natively.
Three options were considered: install a Windows `make` port (adds a machine-specific setup
step and a second `make` dialect to reason about); drop the Makefile and drive everything
through `uv run` directly (loses the single documented entry point, and CI diverges from local);
or keep the Makefile authoritative and add a thin Windows shim.

**Decision:** The Makefile stays authoritative and is what CI invokes. `make.ps1` mirrors its
targets one-for-one for local use on Windows, so `.\make.ps1 check` and `make check` do the same
thing.

**Consequences:** The two files must be kept in step by hand — a target added to one and not the
other is a real, if small, drift risk. Accepted because the shim is short and target changes are
rare. The shim is a convenience wrapper only: it must never contain logic that the Makefile
lacks, or CI stops being the source of truth about whether the project builds.

---

## ADR-004 — Ruff does not format Markdown

**Date:** 2026-08-14
**Status:** accepted

**Context:** Ruff 0.16 formats Python code blocks embedded in Markdown files. Applied to
`docs/`, it rewrites the illustrative Python in `PLAN.md` §6 and §7 — collapsing the aligned
trailing comments on the `Budget` and `DecisionRecord` models, among others.

**Decision:** `extend-exclude = ["*.md"]` in the Ruff configuration.

**Consequences:** Code blocks in documentation are not format-checked, so they can drift from
the style of the real code. That is the right trade: the blocks in `PLAN.md` are specification
prose, chosen for readability, and they are never compiled. A formatter rewriting a
specification to satisfy a line-length rule is the tool overruling the spec. The
milestone spec-drift check (`ENGINEERING-RULES.md` §5) is what keeps documented code honest,
not the formatter.

---

## ADR-005 — Token checks constrain verifier-supplied request facts

**Date:** 2026-08-14
**Status:** accepted
**Affects:** `docs/specs/01-token-format.md`, T-005, T-007, T-009

**Context:** `PLAN.md` §6.1 sketches the token format: attenuation blocks carry `depth(n)`
facts and checks described as "scope subset, budget ceilings, time window". Implementing that
sketch literally produces a token that appears to enforce restrictions and does not. Three
problems, all confirmed by measurement against `biscuit-python` before any code was written:

1. **Biscuit checks are existential.** `check if scope($s), ["invoice:read"].contains($s)` asks
   whether *some* granted scope is in the list, not whether the scope *being requested* is. A
   token granting `invoice:read` and `vendor:read` authorizes `vendor:read` under a caveat
   naming only `invoice:read`. Measured: the narrowing had no effect.
2. **A `depth` fact in a block is attacker-controlled.** Combined with existential semantics,
   `check if depth($d), $d <= 8` is satisfied by the authority block's own `depth(0)` no matter
   how deep the chain runs. Measured: a depth-9 chain authorized successfully.
3. **A budget ceiling cannot be a string.** §6.1 shows `budget("spend_bdt", "500000")`. Datalog
   cannot compare strings numerically, so the token could not enforce its own budget caveat
   offline — which is the reason for carrying it at all.

**Decision:**

1. Token blocks carry only the **grant**. The verifier supplies the **request context** —
   `operation`, `requested(dimension, value)` for every dimension, `current_depth`,
   `request_intent`, `time` — and every check is written against those facts.
2. Authorization depth is `block_count - 1`, computed by the verifier. A `declared_depth` fact
   may appear in a block for audit and console rendering, and MUST NOT be used for
   authorization.
3. Budget values are integers scaled by 10⁴ (`BUDGET_SCALE`), matching `NUMERIC(20,4)`. Every
   dimension, money or count, uses the same scale so one comparison rule covers all of them.

A corollary that is easy to miss: a check whose fact is absent **fails**. So the verifier must
supply a `requested` fact for every dimension on every call, defaulting to zero. Omitting a
dimension denies the request rather than leaving it unconstrained.

**Consequences:** The verifier becomes responsible for assembling a complete, trustworthy
request context on every call — a real obligation, and the natural place for a bug. T-019 must
test that each context fact is populated, and T-051 should include a red-team case for a
partially-populated context. In exchange, INV-1, INV-2, INV-6, and INV-7 hold against a direct
fact-injection attack, verified: a block appending `operation(...)`, `scope(...)`,
`requested(...)`, and `current_depth(0)` could not re-grant anything it had been narrowed out
of.

This changes the wire format only, not the caveat language, the attenuation semantics, or the
lease protocol. Those remain as specified in `PLAN.md` §6.2–§6.4.

---

## ADR-006 — Token reference mode stays deferred, now with a measured reason

**Date:** 2026-08-14
**Status:** accepted
**Affects:** T-010, `PLAN.md` §21 item 6

**Context:** T-010 (opaque token references for chains that overflow HTTP headers) was deferred
on the assumption that the demo runs at depth 3–4 and would not reach the 8 KB limit. That was
a guess. The token format spec required real byte counts, so the growth curve was measured.

**Decision:** Keep T-010 deferred. The measurement supports it more strongly than the original
reasoning did.

**Consequences:** Measured growth is ~410 base64 bytes per attenuation block. At `max_depth = 8`
— the *maximum permitted chain*, not the demo's depth — a token is 4,940 base64 characters:
over the 4 KB warning threshold, but 60% of the 8 KB hard limit. Reference mode is therefore
unreachable within the permitted depth range, and T-010 is dead code until `max_depth` rises
above roughly 16.

Two live consequences remain. The 4 KB warning fires at depth 6, so that path is reachable and
EC-T11 must test it. And the full `Authorization` header at depth 5 approaches nginx's 4 KB
default `large_client_header_buffers` line size — T-018 must raise it deliberately rather than
discovering it at depth 6.

---

## ADR-007 — `check if` for mandatory facts, `reject if` for optional ones

**Date:** 2026-08-14
**Status:** accepted
**Affects:** `docs/specs/02-caveat-language.md`, T-008, T-019

**Context:** Biscuit offers two clause forms, and they behave oppositely when the fact they
constrain is absent. `check if BODY` passes only if BODY has a solution, so it **denies** when
the fact is missing. `reject if BODY` fails only if BODY has a solution, so it **passes** when
the fact is missing. Both are supported by `biscuit-python`; this was verified before choosing.

Picking one form for all caveats breaks half of them in opposite directions:

- As `check if`, an `ArgPredicate` on `payment.amount` denies an `invoice:read` call, which
  carries no such argument. Measured: exactly that happened.
- As `reject if`, a `TimeWindow` becomes vacuous whenever the verifier omits `time()` — the
  token would simply never expire. This is the worse failure, because it fails *open*.

**Decision:** The form follows the fact, not the caveat.

- Caveats constraining facts the verifier supplies on **every** request — `operation`,
  `requested(dimension, …)` for every dimension, `current_depth`, `request_intent`, `time` —
  compile to `check if`.
- Caveats constraining facts that may legitimately be **absent** — `tool`, `arg` — compile to
  `reject if`.

`ToolAllow` is the deliberate exception: it constrains the optional `tool` fact but uses
`check if`, because a call with no tool identity must not satisfy an allow-list. Fail closed.

**Consequences:** The two forms must not be mixed up per caveat type, so T-008's table-driven
tests must cover the absent-fact case for every type — not just the present-and-passing and
present-and-failing cases, which is the natural thing to write and would miss the entire class
of bug. Verified as sound: `reject if` is vacuous when its fact is absent, binding when present,
and a later block adding a benign `tool` fact cannot escape an earlier block's `reject`.

---

## ADR-008 — `RequiresApproval` is a block fact evaluated in Python, not a Datalog clause

**Date:** 2026-08-14
**Status:** accepted
**Affects:** `docs/specs/02-caveat-language.md` §4.9, T-008, T-019, T-037

**Context:** `RequiresApproval` must produce the outcome `escalate` — raise the decision to a
human rather than allow or deny it. A biscuit authorizer has no third answer; it returns
authorized or not. Encoding `RequiresApproval` as a check would turn every escalation into a
silent denial, which contradicts both `PLAN.md` §6.6 ("escalation raised to a human, not a
silent block") and demo Beat 6.

**Decision:** `RequiresApproval` compiles to a **fact** (`requires_approval("scope")`) rather
than a clause. The PEP reads block sources via `Biscuit.block_source(i)`, reconstructs the
caveat set in `agentiam-core`, and evaluates it there. Verified: block sources are readable for
every block in a chain.

**Consequences:** This is not a weaker guarantee, and the reason is worth being precise about.
The fact cannot be removed, because blocks are append-only and signed. It also cannot influence
a Datalog decision in either direction: `authorizer.query` returns authority-block facts but
**nothing** for block facts — verified — so block facts are inert to the Datalog engine. That
same scoping is what makes fact injection unable to widen authority (ADR-005), and here it is
what forces evaluation into Python.

The cost is that `agentiam-core` now needs a caveat evaluator that agrees with the Datalog
compilation on allow/deny for every input. That agreement is a **security property**, not a
nicety: the PEP trusts Datalog for the decision and the evaluator for the explanation, so a
divergence means a decision record naming a caveat that did not actually fire. T-008 must
enforce it with a conformance test over a generated corpus.

A second, welcome consequence: the same evaluator is what lets a decision record name the exact
failing caveat, since biscuit reports only *that* authorization failed, not which clause caused
it.

---

## ADR-009 — Commits against a non-active lease are rejected and flagged, not applied

**Date:** 2026-08-14
**Status:** accepted
**Affects:** `docs/specs/04-lease-protocol.md` §11, T-013, T-014, T-047

**Context:** `RELEASE`, `REAP`, and `REVOKE` each return a lease's full `outstanding` amount to
the pool. The pseudocode in `PLAN.md` §6.4 does not say what happens when a `LEDGER_COMMIT` for
that lease arrives *afterwards* — a buffered batch from a crashed PEP, or a partitioned PEP
reconnecting. Applied normally, it decrements `leased` a second time for budget that was already
returned.

This was found by model-checking the protocol before writing the spec, not by reasoning about
it. Random interleavings drove `leased` negative in 55 of 400 runs. It is not a corner case: any
`REAP` racing an in-flight commit reaches it, which is precisely the crash scenario the protocol
exists to survive.

**Decision:** `LEDGER_COMMIT` against a lease whose state is not `active` MUST be rejected. It
MUST NOT modify `committed` or `leased`. It MUST be recorded as a reconciliation anomaly with
the lease id, amount, and terminal state. The anomaly count appears on the budget dashboard
(T-047) and must be zero in a clean chaos run.

**Consequences:** A spend that really happened is not recorded against the budget. That is the
cost, and it is the right one: the pool invariant is preserved by construction and the
divergence is surfaced loudly rather than silently corrupting the ledger. AgentIAM emits
settlement instructions rather than moving money (`PLAN.md` §1.4), so an anomaly is a
reconciliation item, not a lost payment.

The stranded-lease window is what makes this reachable at all, so the two limitations are
linked: shortening `ttl` reduces stranded budget but increases the rate of late commits. Both
are stated in spec 04 §14 with their bounds.

---

## ADR-010 — Idempotency protects the books, not the pool

**Date:** 2026-08-14
**Status:** accepted
**Affects:** `docs/specs/04-lease-protocol.md` §5.1, T-014 (P-12)

**Context:** `PLAN.md` §6.4 lists idempotency-by-`reservation_id` among the correctness
properties of the lease protocol, alongside the safety argument for `Σ spend ≤ total`. The
model check contradicted the implied grouping: with replay enabled and idempotency disabled,
400 interleavings produced **zero** violations of `committed + leased ≤ total`.

The reason is that a replayed commit does `committed += a; leased -= a`, which conserves
`committed + leased` exactly. The pool cannot notice.

**Decision:** Treat idempotency as an **accounting** guarantee and test it as one. P-12 asserts
that `committed`, `lease.settled`, and `outstanding` equal their single-delivery values after
duplicate delivery — not that the safety invariant survives.

**Consequences:** A P-12 written against the safety invariant, which is the natural thing to
write given how §6.4 groups these properties, would pass while the books were threefold wrong.
Measured on one real spend of 30 delivered three times: `committed` reaches 90, `outstanding`
falls to 10. The mandate looks exhausted early, the PEP loses budget it never used, and the
audit ledger records spend that did not happen. For a system whose pitch is chain of custody
that is not a lesser failure than overspend, only a different one.

Related: the clamp to `lease.outstanding` (spec 04 G2) is what prevents a *missing* idempotency
guard from becoming a safety bug — once `outstanding` reaches zero, an unclamped replay drives
`leased` negative on the next delivery. Measured. The two guards are not redundant; they cover
adjacent failures.

---

## ADR-011 — A `TimeWindow`'s two sides are separate comparability slots

**Date:** 2026-08-14
**Status:** accepted
**Affects:** `docs/specs/03-attenuation.md` §3, T-009, T-011

**Context:** Spec 03 §3 defines `TimeWindow` narrowing as interval containment:
`[a₁,b₁] ⊑ [a₂,b₂] ⟺ a₁ ≥ a₂ ∧ b₁ ≤ b₂`. Implemented literally, with an absent bound read as
unbounded, the INV-9 property test failed on a case that is not only safe but is *the most
common thing a holder wants to do*: a child adding only `not_after` to shorten its life. With
`not_before` read as −∞, the child looks wider on the lower side and the mint check refuses it.

The reading is wrong because a `TimeWindow` compiles to one Datalog clause per bound. A child
supplying only `not_after` emits only that clause and claims nothing about the lower bound — and
the ancestor's lower-bound clause still applies, because every clause in every block must pass.

The obvious repair, treating an absent bound as "inherited" inside `narrows()`, breaks the
algebra: an upper-only and a lower-only window would then be mutually narrowing without being
equal, so `narrows()` would no longer be antisymmetric and T-009 explicitly requires that it is.

**Decision:** Introduce `atoms()`. A two-sided `TimeWindow` decomposes into a lower-bound atom
and an upper-bound atom, and `comparability_slot()` distinguishes `lower`, `upper`, and `both`.
`narrows()` keeps strict set containment within a slot and stays a partial order;
`check_narrowing()` compares atom by atom, so a one-sided narrowing is compared only against
ancestors constraining that same side.

**Consequences:** `TimeWindow` is the only kind that decomposes, which is a wrinkle worth
remembering when a tenth caveat kind is added — any caveat compiling to more than one clause
needs the same treatment, or it will produce the same false refusal. The property-test
generators had to change too: a same-slot group must fix the *side* as well as the kind, or
transitivity draws are mostly incomparable and pass vacuously.

Found by a property test rather than by review, which is the argument for writing them against
real tokens: nothing in the spec text looked wrong.

---

## ADR-012 — Thread propagation carries the identity, not a copied `Context`

**Date:** 2026-08-14
**Status:** accepted
**Affects:** `agentiam_sdk.context`, T-011

**Context:** `contextvars` do not cross the thread-pool boundary, and T-011's acceptance
criteria require that boundary be handled explicitly rather than discovered. The idiomatic fix
is `contextvars.copy_context()`: snapshot the caller's context, bind it to the callable, and run
the callable with `Context.run` inside the worker.

Measured before adopting it: **entering one `Context` object from two threads at once raises
`RuntimeError: cannot enter context ... is already entered`.** Sequential reuse is fine;
concurrent reuse is not. A bound callable submitted to a pool twice — which is the ordinary way
to use a pool — therefore crashes under exactly the concurrency the helper exists to serve. The
failure is timing-dependent, so it would have passed a casual test and failed under load.

**Decision:** `bind_identity()` captures the `AgentIdentity` value at bind time and re-installs
it inside a fresh scope on each invocation. No `Context` object is shared, so there is nothing to
enter twice. `run_in_executor()` is a thin wrapper over it.

**Consequences:** Only the AgentIAM identity propagates, not arbitrary context variables. That is
the correct scope for this package — an SDK that silently transplanted a caller's whole context
into worker threads would be doing something surprising — but it is a real difference from
`asyncio.to_thread`, which does copy everything and needs nothing from this module.

Three interpreter behaviours are now pinned by tests rather than trusted: that
`loop.run_in_executor` does not propagate, that `asyncio.to_thread` does, and that the rejected
`copy_context()` design really does raise. The last one exists so the guard is demonstrated to be
load-bearing; a guard never seen to fire is not a guard.

---

## ADR-013 — `role` stays free text, with a character class rather than an enum

**Date:** 2026-08-14
**Status:** accepted
**Affects:** `agentiam_core.models`, `agentiam_core.attenuation`, `docs/specs/01-token-format.md`
§10 Q4, `docs/specs/02-caveat-language.md` §10 Q3, `docs/threat-model.md` TM-24, T-011

**Context:** Both specs left the same question open for T-011: should `role` be a closed enum so
the console can render it safely? The motivation was rendering, and probing the rendering path
turned up the actual hazard, which an enum would only have hidden.

`quote_string()` escapes correctly — a crafted `role` cannot forge a fact inside a signed token,
and biscuit's block scoping (assumption A1) means an injected block fact could not widen
authority even if one existed. But `block_source()` renders the string back **unescaped**.
Measured: a role of `x"); admin(true); //` renders as block text that re-parses into a genuine
second `admin(true)` fact. The same path exists in the authority block via `principal_id`, which
the issuance service will populate from Keycloak claims.

Every planned consumer of block source is a display or re-parsing path: the console's caveat
chain (T-045), the audit explorer (T-048), and the Datalog-to-caveat parser both need
(`STATUS.md` §3, gap 2). Escaping correctly in each of them is three chances to get it wrong.

**Decision:** `role` is not an enum. A closed set would make adding a role a protocol change,
and roles are domain vocabulary rather than protocol. Instead `models.validate_label` bans, in
the three fields that become Datalog string facts, the characters that actually cause harm:
quote and backslash (they break the round trip), C0/C1 controls (they break the line structure),
and bidi marks, embeddings, overrides and isolates (they reorder rendered text without changing
a byte, which spoofs a role name in the console). Length is capped at 128. Everything else is
permitted.

**Consequences:** A Bengali role name renders as itself, which an ASCII allow-list would have
prevented — worth stating for a Bangladesh submission. The console still must escape for HTML;
this closes the Datalog layer, not the browser's.

The check lives in `agentiam-core` rather than the SDK because core is what mints. The PEP and
the issuance service inherit it without knowing it exists, and `tests/security/` gains its first
occupant — the directory T-051 will grow into.

**Cost:** two extra validations on the mint path, both regex searches over strings under 128
characters. Immaterial against NFR-1.

---

## ADR-014 — `budgets` ships alone; `mandate_id` carries no foreign key yet

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `docs/PLAN.md` §7, `docs/specs/04-lease-protocol.md` §2.1, T-012, T-013, T-014

**Context:** T-012's ticket text is "Budget schema + migrations," but `PLAN.md` §7 lists
`budgets`, `leases`, and `reservations` together in one data-model block, and the acceptance
criteria for T-012 name only the `budgets` invariant `CHECK`. Two questions needed a decision
before writing the migration, neither answerable from the schema block alone.

**Decision 1 — scope of this migration.** Only `budgets` lands in T-012. `docs/ROADMAP.md`'s
Milestone 3 table describes T-012's Build column as "Budget schema — SQLAlchemy models +
Alembic migration" (singular), and spec 04 §16's test-mapping table assigns every `leases`- and
`reservations`-shaped test (P-10, P-11, P-12, P-20, the concurrent-acquire test, the
late-commit-rejection test) to T-013 and T-014 — the tickets that implement the operations that
give those tables meaning. Shipping empty tables now would mean guessing at columns a later
ticket might need to change, for no test this ticket can write.

**Decision 2 — `mandate_id` has no `FOREIGN KEY`.** T-005 built `Mandate` as a pure Pydantic
model (`agentiam-core` has zero I/O, `ENGINEERING-RULES.md` rule 3); no `mandates`,
`tasks`, or `principals` SQL table exists anywhere in the repository, and no ticket in `PLAN.md`
§9 yet owns creating them — mandate persistence is narrated in `PLAN.md` line 284 ("the
issuance service ... creates the mandate in the ledger") but is not itself a numbered ticket.
Building a minimal `mandates` table to satisfy the FK would mean inventing a schema for a table
this ticket does not otherwise need, ahead of the ticket that actually owns it, and risking a
second migration to reshape it later. `budgets.mandate_id` is `UUID NOT NULL`, indexed for
lookup by the `UNIQUE(mandate_id, dimension)` constraint (Postgres can use a composite index's
leading column), but unconstrained by a `REFERENCES` clause.

**Consequences:** A budget row can be created against a `mandate_id` that was never issued;
nothing in the schema catches it (`docs/STATUS.md` §3, gap 7). This is a real gap, not a
theoretical one, and it is closed by whichever ticket first persists mandates — at that point
the FK should be added in a follow-up migration, not deferred again. Until then, the pool
invariant itself (`committed + leased <= total`, this ticket's actual acceptance bar) does not
depend on the FK existing: it is a property of one row, not a join.

`leases` and `reservations` will each need their own `CHECK` constraints when T-013 and T-014
add them (spec 04 §5, guards G2/G3), and by the same reasoning, each should be added by the
ticket that implements the operations that would otherwise leave the guard untested.

---

## ADR-015 — `ACQUIRE` does not apply the `max_fraction` clamp

**Date:** 2026-08-15
**Status:** accepted; superseded in part by ADR-087 — `ACQUIRE` now caps what a login draws per window, not what one grant is
**Affects:** `docs/specs/04-lease-protocol.md` §4.1, §12, T-013, T-015

**Context:** Spec 04 §4.1's pseudocode computes `grant := min(requested, available,
max_fraction * available)`. `PLAN.md` §6.4's version of `ACQUIRE` has no such term:
`grant = min(requested, available)`. Implementing the clamp literally was tried first, since
spec 04 supersedes the plan on protocol detail (`ENGINEERING-RULES.md` rule 2) — but it does
not survive contact with this ticket's own acceptance test.

**Measured.** With `max_fraction = 0.25` (spec 04 §12's default) and 50 concurrent callers each
requesting `1` against a `total` of `10`: the clamp only binds once `available < 4`, and past
that point each grant is `0.25 * available` — so `available` shrinks by a factor of `0.75` per
acquire and *never reaches zero* in any bounded number of calls; it only hits exactly `0.0000`
once `NUMERIC(20,4)` rounding forces it there, around the 40th call in this scenario. Every one
of the 50 callers gets a nonzero grant. `PLAN.md` §9's stated acceptance bar for T-013 —
"exactly 10 succeed, 40 get `Insufficient`" — is unreachable with the clamp applied to an
explicit caller-supplied `requested` amount, for any `total`/`requested` large enough to make
the concurrency test meaningful. This is not a rounding-corner case; it is the clamp's ordinary
behavior on the exact scenario the ticket specifies.

**Decision:** `ACQUIRE` computes `grant = min(requested, available)` — `PLAN.md` §6.4's
form, not spec 04 §4.1's. The `max_fraction` term belongs to **adaptive lease sizing** (spec 04
§12, "Lease sizing policy"): `lease = clamp(EWMA(spend_rate) × target_horizon, min_lease,
max_fraction × available)` is the formula that decides how large a lease *the ledger itself
should compute and request*, not a second cap layered on top of whatever amount a caller
explicitly asked for. Spec 04 §12 itself states "Current: fixed size. Adaptive sizing is
deferred (T-015...)" — so no caller in the system today derives its `requested` value from that
formula, and `max_fraction` has nothing to apply to yet. Spec 04 §4.1 folding the clamp directly
into `ACQUIRE`'s pseudocode conflates the two concerns; §12's own text is the correction.

**Consequences:** `max_fraction`'s actual job — bounding how much a single PEP can strand on
crash — is unenforced until T-015 computes lease sizes adaptively and applies the clamp there,
where it behaves as intended (bounding a *computed* size, not repeatedly shrinking a *fixed*
one). This is consistent with T-015 already being deferred (ROADMAP.md, `PLAN.md` §21) and
stated as a known gap rather than silently absent: the stranded-budget limitation in spec 04 §14
is currently bounded only by `ttl`, not additionally by `max_fraction`, until T-015 lands. Per
rule 9 ("never weaken a test to make it pass — fix the code or fix the spec, and if the spec,
write the ADR"): the code was fixed to match `PLAN.md`'s simpler formula rather than the test
being loosened, because the simpler formula is what T-013's acceptance criteria were written
against and the math above shows the two are incompatible as literally specified.

---

## ADR-016 — `RESERVE`/`COMMIT` live in `agentiam-pep`, not `agentiam-controlplane`

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `docs/specs/04-lease-protocol.md` §4.2, §4.3, T-014, T-018, T-021

**Context:** T-013's `db/ledger.py` holds `ACQUIRE`/`RELEASE`/`REAP` — all three are ledger-side,
take an `AsyncSession`, and run inside `SELECT ... FOR UPDATE`. Spec 04 §4.2/§4.3 describe
`RESERVE` and `COMMIT` as PEP-side: "no network, no ledger mutation, no lock," touching only a
`LocalLease.remaining_local` the PEP holds in memory (spec 04 §2.3). `CONTEXT.md`'s hand-off from
T-013 left where they belong as this ticket's call.

**Decision:** They land in a new `agentiam_pep.lease` module — `LocalLease`, `Reservation`,
`CommitOutcome` dataclasses plus pure `reserve()`/`commit()` functions, with `agentiam_pep.errors`
mirroring the `ReservationInsufficientError` pattern already used by `LeaseUnavailableError` and
`LeaseNotActiveError`. Not `agentiam_controlplane.db.ledger` alongside the three DB operations
(wrong: they touch no database, and putting them in `db/` beside `AsyncSession`-taking functions
invites a future edit to reach for a session that shouldn't exist), and not `agentiam_core` either
(that package is the *correctness core* — token format, caveats, attenuation — not runtime
protocol state; `LocalLease` is mutable, per-PEP, per-process state, which is a different kind of
thing than the immutable value types `agentiam_core` holds). `agentiam-pep` already depends only
on `agentiam-core`, so this adds no new dependency, and it gives T-018/T-021 (which build the real
PEP gateway and wire a lease pool into it) a working starting point rather than a second
from-scratch design.

**Consequences:** `agentiam_pep` gains real source ahead of T-018, which its own module docstring
says is "Implemented from T-018" — narrowly true of the decision *pipeline*, not of every module
the package will ever hold. The `reservations` table (`PLAN.md` §7) is written only by
`LEDGER_COMMIT`, never by `RESERVE`: `reservations.id` is the PEP-generated idempotency key (spec
04 §10), but no row exists for it until the ledger actually applies a commit, so a `Reservation`
that is never committed leaves no trace in Postgres — consistent with "no ledger mutation" at
`RESERVE` time, and cheap, since an uncommitted reservation was never spend that happened.

`reconciliation_anomalies` is a new table with no entry in `PLAN.md` §7's data-model block —
spec 04 §11's late-commit rule (found by model-checking `PLAN.md` §6.4's original pseudocode, not
present in it) requires the rejection to be recorded, and nothing else in the schema does that.
It carries `lease_id`, `reservation_id`, `reported_amount`, and `lease_state` (the three fields
spec 04 §4.4's pseudocode names plus the reservation id for audit trace), with no uniqueness on
`reservation_id` — a late commit retried by a reconnecting PEP produces one anomaly row per
attempt, since spec 04 §11 states no dedup requirement for anomalies (unlike `reservations`,
where dedup is the entire point).

**Escalation, in `commit()`.** Spec 04 §4.3's pseudocode reads "`RESERVE(lease, delta) or
escalate — must be covered before committing`," which could be read as blocking the commit
outright. It does not: the tool call the reservation was covering has already executed by the
time `COMMIT` runs, so the spend is real regardless of local headroom. `commit()` always returns
a `CommitOutcome` carrying the full, unclamped `actual` for the caller to enqueue as
`LEDGER_COMMIT` — clamping to what the ledger will actually accept is `ledger_commit()`'s G2, not
this function's job (spec 04 §6: "a PEP cannot break this"). `escalated=True` on the outcome is
the signal a caller acts on; it never suppresses the enqueue.

---

## ADR-017 — `LEDGER_COMMIT` checks idempotency after locking the lease, not before

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `docs/specs/04-lease-protocol.md` §4.4, §10, T-014 (G4/P-12)

**Context:** Spec 04 §4.4's pseudocode writes `LEDGER_COMMIT` in this order: check whether
`reservation_id` is already settled, *then* `SELECT lease FOR UPDATE`. Implemented literally,
this is a TOCTOU race — the dedup check runs against an unlocked read, so two concurrent commits
carrying the same `reservation_id` (a retried batch send racing itself, the exact scenario G4
exists for) can both observe "not yet settled" before either takes the lease's row lock, and both
then proceed to apply.

**Measured.** Ten concurrent `ledger_commit()` calls, same `lease_id` and `reservation_id`, run
against the literal spec order: the race reproduced on all three runs attempted (`asyncio.gather`
over 10 tasks against a `NullPool` engine, same shape as T-013's 50-concurrent-acquire test). The
failure is not a silent double-apply — the `reservations.id` primary key catches the second
`INSERT` — but it surfaces as an **unhandled
`asyncpg.exceptions.UniqueViolationError: duplicate key value violates unique constraint
"reservations_pkey"`** propagating out of `ledger_commit()`, rather than the clean `False`
(idempotent no-op) the caller should be able to rely on. A batched-commit worker calling this in
a retry loop would crash instead of degrading gracefully.

**Decision:** `ledger_commit()` acquires `SELECT lease FOR UPDATE` first, and checks
`reservations` for the `reservation_id` second, both inside the lock's scope. The postcondition —
a duplicate `reservation_id` applies nothing and returns `False` — is unchanged; only the order of
two independent reads changed, so this is not a deviation from the protocol spec 04 describes,
only from the literal statement order of its pseudocode. Reordering closes the race because every
concurrent `LEDGER_COMMIT` against the same lease now serializes on the row lock before either one
re-reads `reservations`, so the second caller's dedup check runs *after* the first caller's
`INSERT` has committed and become visible.

**Consequences:** None to the external contract — `ledger_commit()`'s return type and raised
exception are exactly as documented regardless of this ordering. The risk this ADR guards against
is a future edit "fixing" the code to match spec 04 §4.4's literal statement order, silently
reintroducing the crash. Verified guard-proof style (`docs/JOURNAL.md`'s recurring lesson): the
literal order was restored, `test_concurrent_duplicate_ledger_commits_apply_exactly_once` was
rerun and failed with the exact error above on repeated attempts, then the lock-first order was
restored and the full `test_ledger_commit.py` suite rerun green.

---

## ADR-018 — The invariant checker asserts three invariants, and one of them is already a `CHECK`

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_controlplane.db.invariants`, `scripts/run_invariant_checker.py`, T-016,
T-047, T-052

**Context:** `PLAN.md` §9 names two invariants for T-016: `committed + leased <= total` and
`Σ committed = Σ settled reservations`. The first is already a database `CHECK` constraint
(T-012, ADR-014). Re-asserting in application code something the schema enforces is normally
waste, so the question was whether the checker is doing anything the database is not.

**Measured**, before writing it:

| Injection | Result |
|---|---|
| `UPDATE budgets SET committed = total + 1` | **Refused** — `IntegrityError` from `ck_budgets_invariant` |
| `UPDATE budgets SET committed = committed + 10` | **Accepted.** `Σ reservations` still 40, `committed` now 50 |

The `CHECK` compares three columns of one row. It cannot see a sum over `reservations` and
`leases`, so the books invariants have no schema backing at all — and the second `UPDATE` is
what a double-applied commit, a partially-rolled-back transaction, or a hand-repaired row
actually looks like. That is precisely the drift ADR-010 predicts when it says idempotency
protects the books rather than the pool: nothing was protecting the books.

**Decision:** the checker asserts **four** things, not two.

1. `committed + leased <= total` — the pool invariant. Redundant with the `CHECK` in normal
   operation, and kept anyway: a `CHECK` can be dropped by a half-applied migration, and a
   replica or a restored dump may not carry it. Cheap, and the one that matters most if it ever
   does fire.
2. `committed == Σ reservations.amount` over that budget's leases — the plan's second invariant.
3. `leased == Σ (granted - settled)` over that budget's **active** leases. Not in `PLAN.md`,
   derived from the write paths in `db/ledger.py`: `ACQUIRE` adds, `LEDGER_COMMIT` moves, and
   `_retire` returns exactly `outstanding` when a lease leaves `active`. It is the invariant a
   missed decrement in `_retire` breaks — the ADR-009 / TM-21 failure shape — and the schema
   cannot see it either.
4. `committed >= 0 AND leased >= 0`, reported separately from the pool violation. A negative
   `leased` is the specific TM-21 signature that model-checking produced in T-004, and calling
   it by its own name saves whoever reads the alert a step.

**Everything is read in one SQL statement.** Not a style preference. The quantities are compared
against each other, so they must share a snapshot; read in three statements, an `ACQUIRE`
landing between two of them reports a violation that never existed. A checker that cries wolf
gets muted, and a muted checker and a broken one fail identically. The integration suite sweeps
25 times against four concurrent workers to keep that honest.

**Consequences:** the checker never writes and never locks, so it is safe against a live ledger
— which is what T-052 runs it as, and what Beat 4 puts on screen. Measured at 3–5 ms for a
sweep over 500 budgets, against an acceptance bar of *detects within 1 s*, so the default 1 s
interval has roughly 200× headroom and could be tightened for the demo without concern.

`PLAN.md` §8's `GET /v1/budgets/{mandate_id}/invariant` is **not** built here — no FastAPI app
exists yet. It should reuse `check_invariants` when the control-plane API lands rather than
growing a second implementation of the same three sums.

**One bug found by running it, not by testing it.** The loop catches errors so a chaos run can
continue through CH-1 (Postgres down) — and caught only `SQLAlchemyError`, which is wrong: a
refused connection surfaces as a bare `ConnectionRefusedError` because the failure happens below
the dialect and SQLAlchemy never wraps it. The script crashed on the exact condition its
docstring claimed it survived. The unit suite now points it at a dead port; removing `OSError`
from the except clause fails three tests.

---

## ADR-019 — Proportional split adds an `allocated` column, not a second meaning for `leased`

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_controlplane.db.models`, `db.ledger.split_budget`, `db.invariants`,
`docs/specs/04-lease-protocol.md` §13, §15, T-017, INV-5

**Context:** spec 04 §13 says a proportional split gives each child "its own budget row." Two
things had to be settled before that could be built, and neither was answerable from the spec
text.

**Measured first.** A second row for the same `(mandate_id, dimension)` is refused —
`uq_budgets_mandate_dimension`, an ordinary `UniqueViolationError`. So the feature is not
additive; it changes a constraint T-012 established.

**Decision 1 — the pool uniqueness becomes partial, not absent.** `uq_budgets_pool` is a unique
index on `(mandate_id, dimension) WHERE parent_budget_id IS NULL`. Allocation rows share their
parent's pair by design, so an unconditional constraint refuses the whole feature; dropping it
outright would also allow two pool rows for one mandate, which is the thing T-012 was protecting
against. A second constraint, `uq_budgets_allocation` on `(parent_budget_id, agent_id,
dimension)`, keeps one allocation per child — splitting twice for the same agent is a bug, not a
top-up.

`ck_budgets_split_shape` requires `parent_budget_id` and `agent_id` to be set together or not at
all. A row with a parent and no agent belongs to nobody; a row with an agent and no parent is a
pool wearing a name tag. Either would be skipped by the checker's per-kind queries rather than
reported, which is the worst outcome available.

**Decision 2 — `allocated` is its own column.** Budget promised to a child is spoken for, so it
has to enter the pool invariant:

    committed + leased + allocated <= total

The tempting alternative — increment `leased` when allocating, since the money is equally
unavailable either way — is wrong, and specifically wrong in a way that only shows up one ticket
later. T-016's checker asserts `leased == Σ outstanding of active leases`. Overloading `leased`
with allocations breaks that check on the first split, and the natural "fix" would be to weaken
the check, which is rule 9 in reverse. Two meanings, two columns.

**Consequences.** The checker gains a fourth invariant, `allocated == Σ child totals`, with the
same shape as the other two books invariants: no `CHECK` can express a sum over other rows, so
only the checker can see it drift.

`acquire()` gains `agent_id: str | None = None`. `None` means the pool row, which is spec 04
§13's default and keeps every T-013 and T-014 call site working unchanged. It is not optional
politeness: before T-017 the lookup was `scalar_one()` on `(mandate_id, dimension)`, and once a
split exists that raises `MultipleResultsFound`.

**The downgrade destroys data, and says so.** Below revision 0004 an allocation row cannot be
represented, so its leases, settled reservations and anomalies go with it. Merging children back
into their parent is not a safer alternative — it would have to invent an answer for a child's
already-`committed` spend. The deletes run in foreign-key order because the obvious single
`DELETE FROM budgets` fails on `leases_budget_id_fkey` as soon as a split has been spent
against; measured, as a teardown error the first time the tests ran.

**A spec correction, not a deviation.** §13 and §15 both recorded the three-sibling outcome as
"granted 100 / 50 / 0". Measured, a probe returned `50 / 100 / 0`: which caller gets the full
amount depends on which transaction takes the row lock first. Stated as a sequence it reads like
a guarantee, and a test written from it would assert the scheduler and flake. The spec now states
what is actually guaranteed — the grants sum to exactly what the pool had — and the tests assert
that.

---

## ADR-020 — The PEP does not handle HTTP trailers, because this stack cannot

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_pep.app`, `PLAN.md` §9 T-018, T-041

**Context:** T-018's acceptance criteria read *"transparent proxying of GET/POST/streaming;
**header and trailer handling**; upstream timeout and retry policy; `httpx` connection pooling;
`/healthz` `/readyz` `/metrics`."* Four of the five were built. The trailer half was measured
first, and it cannot be built on the chosen stack.

**Measured**, against httpx 0.28.1, Starlette 1.6.0 and uvicorn 0.52.3:

| Layer | Trailer support |
|---|---|
| `httpx.Response` | No attribute exposes them — `[a for a in dir(response) if "trail" in a.lower()]` is empty |
| `starlette.responses` | No trailer-related name exists in the module |
| `uvicorn` httptools implementation | The source never mentions trailers |

So the PEP cannot *read* trailers from an upstream response, and could not *emit* them to a
client if it had them. This is not a gap in our code that more work would close; it is absent
from every layer between the socket and the handler.

**Decision:** T-018 ships without trailer handling, and says so rather than quietly satisfying
four fifths of a criterion. Concretely:

* The `Trailer` **header** is treated as hop-by-hop and dropped, which is what RFC 9110 §7.6.1
  requires of a header describing this connection's framing. Announcing trailers the PEP will
  not forward would be worse than saying nothing.
* Actual trailer *fields* are neither read nor emitted.

**Consequences:** an upstream that sends trailers loses them across the hop. In practice this
costs nothing for the demo and very little in general — trailers are rare over HTTP/1.1, and the
usual carrier is gRPC, which is HTTP/2 and out of scope for the HTTP PEP (`PLAN.md` §1.4).

The one place it could matter is T-041's MCP streamable-HTTP gateway, which is **deferred**
(`PLAN.md` §21, ROADMAP Part 1). If MCP is picked up and turns out to need trailers, the change
is not to this module but to the ASGI server underneath it — h11/httptools would have to grow
support first. Recorded here so that ticket starts from the measurement rather than repeating
it.

**Cost:** one acceptance criterion consciously unmet, in a submission judged partly on honesty
about limitations. Stating it in `STATUS.md` §3 alongside the other known gaps is cheaper than a
reviewer finding the silence.

---

## ADR-021 — Datalog execution limits are set explicitly, because the default is 1 ms of wall clock

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_core.tokens`, `tests/property/test_attenuation.py`, TM-25, NFR-1, gap 13

**Context:** `STATUS.md` gap 13 recorded `test_inv1_attenuation_never_widens` as intermittently
flaky — roughly one full-suite run in ten — reporting `FlakyStrategyDefinition` and, once,
`child authorized what the parent did not`. INV-1 is the central security property, so the
question *is INV-1 actually violated?* had to be answered before the flake could be dismissed.

**It is not violated.** Two independent brute-force campaigns found zero violations across
roughly 15,000 request contexts: one with hand-rolled generators and `random`, one driving this
project's own hypothesis strategies while *collecting* violations rather than asserting, so no
shrinking or replay could distort the result.

The cause is a library default, and it is a product bug rather than a test bug. **Measured**
against `biscuit-python` 0.4.0:

```
AuthorizerBuilder("allow if true;").limits()
  max_facts      = 1000
  max_iterations = 100
  max_time       = 0:00:00.001000     ← one millisecond
```

`max_time` is **wall clock, not work.** A query that normally takes microseconds raises
`AuthorizationError: Reached Datalog execution limits` whenever the process loses the CPU for
long enough — which is what a full test suite arranges. `_safe_authorizes` caught that and read
it as *denied*, so parent and child disagreed for a reason having nothing to do with authority.

**How rare, and how it was caught.** Instrumenting the HEAD test to log every exception it
swallowed as a denial: **2 of 42,014** (~0.005%) were execution-limit errors, both raised inside
`verify()`. That rate is why three earlier `make check` failures were each dismissed as
unreproducible, and why 30 runs of `test_attenuation.py` *alone* produce 0 failures — the file on
its own does not generate enough CPU contention.

**The causal chain, proven by fault injection rather than inferred.** Injecting one
`AuthorizationError("Reached Datalog execution limits")` at a chosen authorize call, sweeping the
injection point across twenty calls:

| Injection lands on | Result |
|---|---|
| a child check (even indices) | passes — a spurious denial of the child asserts nothing |
| **a parent check (odd indices)** | **10 of 10 produce the false `child authorized what the parent did not`**; 9 of those 10 additionally report `FlakyStrategyDefinition` |

So: timeout on the parent check → `False` → the assertion fires → hypothesis shrinks and replays
→ the timeout does not recur → the loop no longer exits early → the interactive draw count
differs → `FlakyStrategyDefinition`. Both observed symptoms, from one cause.

Note what that means for the printed counterexample: it was spurious. `child authorized what the
parent did not` named a real disagreement between two authorizations, but the disagreement was
scheduling, not authority.

**Decision:** every authorizer this project builds sets its limits explicitly.

| Limit | Default | Ours | Why |
|---|---|---|---|
| `max_time` | 1 ms | **250 ms** | Generous against work measured in microseconds; still bounded, so TM-14 keeps a ceiling |
| `max_facts` | 1,000 | **10,000** | A depth-8 chain with several caveats per block sits well inside; the default leaves little headroom for chains spec 01 §9 permits |
| `max_iterations` | 100 | **1,000** | Raised proportionally, same reasoning |

`AuthorizerLimits` has no constructor in `biscuit-python`; the builder's own object is fetched,
mutated and set back. That is the supported route, not a workaround. Neither `limits()` nor
`set_limits()` appears in the type stubs, so both carry an ignore — and `test_tokens.py` pins the
defaults and proves the constant is load-bearing by driving `max_time` to zero, so a stub or API
change fails a test rather than silently leaving the limits unset.

Two changes to the property harness go with it, and the second matters more than the first:

* It applies the same limits, and **re-raises** an execution-limit error instead of swallowing it.
  A timeout can never again be read as a denial.
* INV-1's mandate, caveats and probes are drawn as **one composite value** rather than
  interactively through `st.data()` inside a loop that the assertion can exit early. This is what
  makes the failure *legible*: injecting the same fault into the fixed harness now reports
  `biscuit_auth.AuthorizationError: Reached Datalog execution limits` with a traceback to the
  line, instead of `FlakyStrategyDefinition: is your data generation depending on external
  state?`. The root cause is the limit; this is why the bug survived three tickets undiagnosed.

**Consequences:** the ceiling is 250× looser, so a pathological token can occupy a worker for a
quarter second instead of a millisecond. That is the trade and it is the right way round — a
bounded resource cost against denying legitimate requests for want of scheduling. Token size is
already capped at 8,192 base64 characters and depth at 8, which bounds what the engine can be
handed.

**Why this is a product bug and not only a test bug.** `_authorizer()` runs on every `verify()`,
which is the PEP's hot path, and both observed timeouts were inside `verify()`. One millisecond
is also the same order as NFR-1's *entire* decision budget (`PLAN.md` §17): a hot-path library
whose internal timeout equals the system's latency target will fire under exactly the load that
target exists to describe. Measured on a depth-8 chain, a full `authorize()` costs 290 µs quiet
and 478 µs under 24-way CPU contention — against a 1 ms cap, that is under 2× headroom before
any adversarial input.

**Residual, recorded rather than fixed here** — ~~an exceeded limit still surfaces as a raw
`biscuit_auth.AuthorizationError` out of `verify()`, not as a typed error with a reason code~~.
**Closed in T-020**: `verify()` now raises `VerificationLimitError`, a `TokenError` carrying
`VERIFICATION_LIMIT_EXCEEDED`, so a caller catching `TokenError` still gets a reason code
instead of an unexplained 500. Spec 09 §2 step 2 and §7 list it.

**Cost:** this supersedes a written claim. T-019's commit message and journal entry attributed
the flake to `attenuate()` drawing fresh entropy per call and so breaking hypothesis replay. The
ephemeral-key fact is true (spec 01 §4) but the inference was **false**, and measuring it said so:
200 re-mints of identical inputs produced identical token sizes and identical authorization
results. The mint is deterministic in every way the test observes. Superseded in `JOURNAL.md`
T-019 and `STATUS.md` §3; the commit message stands as written, because history is not rewritten
to look better than it was.

---

## ADR-022 — Shape-coverage audits draw from the kind they audit, not from the union

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `tests/property/test_strategies.py`, gap 13

**Context:** `test_strategies.py` audits the generators rather than the code — the roadmap's note
on T-009 is *check the property-test strategies, not just that the tests pass; a weak strategy
passes vacuously.* Each test asserts that some shape spec 03 §6 requires is actually reachable.

Chasing gap 13 turned up a **second, unrelated** intermittent failure in the same directory, and
it was the one that reproduced most readily. `test_zero_ceilings_occur` drew 400 caveats from the
nine-kind union and asserted at least one was a `BudgetCeiling` with value 0. About a ninth of
the union's draws are ceilings and `money()` is `decimals(0, 1000, places=4)`, so whether a zero
appeared was luck the test had no control over.

**Measured**, 60 campaigns of exactly the sampling the test performs:

| Shape | Missed, union of 400 | Missed, kind sampled directly (300) |
|---|---|---|
| **zero ceiling** | **3 / 60** | 0 / 60 |
| empty scope set | 0 / 60 | 0 / 60 |
| depth limit 0 | 0 / 60 | 0 / 60 |
| depth limit ≥ 6 | 0 / 60 | 0 / 60 |
| two-sided time window | 0 / 60 | 0 / 60 |

A 400-draw union sample holds 23–49 ceilings (mean 36); one shape in five is thin enough for that
to matter. Confirmed end to end: at HEAD, `tests/property/test_strategies.py` failed **2 of 30**
runs, both on `test_zero_ceilings_occur` and nothing else.

That ~5% is also, in hindsight, the "residual" rate previously attributed to INV-1 while chasing
gap 13. Two intermittent failures in one directory read as one intermittent failure.

The file's own docstring already names this hazard — `test_every_arg_operator_is_generated` says
*"sampling the union instead would leave only about a ninth of the draws here, and an operator
could be missed by chance rather than by a real gap — which would make this audit flaky, and a
flaky audit gets deleted."* That test was guarded. The shape tests were not.

**Decision:** every coverage assertion about a *specific kind* samples that kind directly, via
`strategies.caveats_of_kind()` — which already existed for exactly this, documented as *"drawn
directly rather than filtered out of the union."* The union is still sampled, but only by
`test_every_caveat_kind_is_generated`, whose subject genuinely is the union.

Rejected alternatives:

* **`derandomize=True`.** Freezes the dice, so the test becomes deterministic — but deterministic
  on one lucky seed. A strategy producing the shape 1% of the time would then pass forever, which
  is the opposite of what an audit is for.
* **Raise the draw count.** Pushes the rate down without bounding it, and buys a probability
  rather than a guarantee at a cost paid on every run.

**Consequences:** the audit now fails when the strategy actually narrows, and not otherwise. The
file runs in 3.8 s.

**Cost:** a coverage audit is still a sampling argument, not a proof; `caveats_of_kind` makes the
sample dense, not exhaustive. Worth stating, because the value of these tests is precisely that
they are believed.

---

## ADR-023 — Extraction buffers the body, so T-018's constant-memory claim becomes conditional

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_pep.extractor`, `agentiam_pep.app`, spec 10 §6, T-018, T-053

**Context:** T-018's module docstring states: *"bodies stream in both directions. Nothing is
buffered, so a large upload or a slow event stream costs the PEP a constant amount of memory."*
That was true and is the reason the proxy reads with `aiter_raw()`.

T-020 must read JSON arguments out of the request body to evaluate `ArgPredicate` caveats. Those
two things cannot both be unconditionally true.

**Measured**, against Starlette 1.6.0:

| Order | Result |
|---|---|
| `json()` then `stream()` | Works. The body is replayed from Starlette's cache, byte-identical |
| `stream()` then `json()` | `RuntimeError: Stream consumed` |

So extraction is possible, it must happen **before** forwarding, and it holds the whole body in
memory while it does.

**Decision:** the guarantee becomes conditional, and is stated that way rather than quietly
weakened.

* A route with **no** `body.` source streams exactly as before. Constant memory, unchanged.
* A route **with** a `body.` source reads at most `max_extract_body_bytes` (default 1 MiB). A
  larger body on such a route is denied with `MALFORMED_REQUEST` rather than buffered.

The cap is not optional. An unbounded read on a path an attacker chooses is TM-14 — control-plane
denial of service — reintroduced at the gateway, and the gateway is the more exposed of the two.

**Alternatives rejected:**

* **Stream and extract incrementally.** A JSON field can appear at the end of the document, so a
  streaming parser still cannot answer "what is `body.amount`" without reading to the end. It
  buys nothing but complexity.
* **Extract from a copy while forwarding concurrently.** The decision must precede the forward —
  that is what a policy enforcement point *is*. Forwarding while deciding would mean the upstream
  has already seen a request that turns out to be denied.
* **Refuse `body.` sources entirely.** `ArgPredicate` over a payment amount is the demo's central
  beat and the reason the caveat language has arguments at all.

**Consequences:** worst-case extraction memory is `max_connections × max_extract_body_bytes` —
100 × 1 MiB with the defaults. Recorded in spec 10 §9 and flagged for T-053's load profile,
because a concurrency bound is not the same thing as a per-request bound and the two are easy to
conflate.

T-018's docstring is amended rather than left standing. A claim that was true when written and
is now conditional is worse than one that was never made: a reader who checks the docstring and
not this ADR gets the wrong answer.

---

## ADR-024 — An argument's type is declared in the mapping, never inferred from its text

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_pep.extractor`, spec 10 §4, spec 02 §4.6

**Context:** `02-caveat-language.md` §4.6 requires numeric `arg` facts to be scaled by 10⁴ so that
one Datalog comparison rule covers every numeric term. The extractor therefore has to decide,
for each extracted value, whether it is a quantity.

The obvious rule is to try parsing it as a number and fall back to string. It is wrong, and the
counterexample is ordinary rather than adversarial: an `account_id` of `"0012"` parses as a
number, extracts as `12`, and a caveat comparing it as a string stops matching the value the
upstream will act on. The failure is silent and it fails **open**.

The same ambiguity exists in the other direction. A JSON body can legitimately carry an amount as
`25.5` or as `"25.5"` depending on the client's language, so reading the JSON type is not a
reliable signal either. And path, query and header values are *always* text on the wire — there
is nothing there to infer from at all.

**Decision:** a source expression may carry a `:number` suffix — `query.limit:number`,
`body.amount:number` — which declares the value is a quantity and must be scaled. Without it the
value is a string.

A `:number` source whose value will not parse as a finite decimal is a **denial**, not a fallback
to string. A caveat that expects to compare a quantity must not silently start comparing text;
that is the same failure as the inference rule, arriving later.

Three further refusals follow from the same reasoning, all measured:

| Input | Why refused |
|---|---|
| More than 4 decimal places | `Decimal("0.00005") * 10**4` is `0.5`. Rounding would enforce a number the caller did not request, in whichever direction the rounding mode chose. Four places is the domain everywhere else (money is `NUMERIC(20,4)`) |
| `NaN`, `±Infinity` | Every comparison against `NaN` is false, so a `reject if` predicate over it never fires and the caveat silently passes |
| A JSON boolean through `:number` | A boolean is not a quantity, and Python's `bool` is an `int` subclass — so without an explicit guard `true` would scale to `10000` |

**Consequences:** the mapping is more verbose, and a policy author who forgets `:number` gets a
caveat that compares text.

That is safe, but only because of a property of biscuit that had to be checked rather than
assumed. `ArgPredicate` compiles to `reject if arg(p, $x), <negated>` precisely so it is vacuous
when the argument is absent — so if a numeric comparison against a *string* term merely failed to
match, the reject would never fire and a mistyped argument would fail **open**. **Measured**,
against a `reject if arg("payment.amount", $x), $x > 50000000` token:

| Term supplied | Result |
|---|---|
| `100` (numeric, under) | allow |
| `50000001` (numeric, over) | **deny** |
| `"100"` (string, under) | **deny** |
| `"50000001"` (string, over) | **deny** |
| argument absent | allow |

Both string rows deny, so the type mismatch is not silently ignored. Forgetting the annotation
costs a false *denial*; the inference rule this ADR rejects would have cost a false
*authorization*. That asymmetry is the whole argument, and it rests on a library behaviour now
pinned by `test_caveats.py::TestArgTermTyping` — which also pins the vacuity of an absent
argument, since spec 10 §2 declines to deny on that basis.

It also means the mapping carries semantics, not just plumbing, which is a second reason
`mapping_version` belongs in the decision record (spec 10 §8).

---

## ADR-025 — The lease pool tops up by replacement, off the hot path, one flight at a time

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_pep.pool`, spec 04 §4.1/§4.2/§12, T-021, T-023

**Context:** spec 04 says a top-up *is* an `ACQUIRE` against the same `(mandate, dimension)` —
"there is no separate operation" (§4.1) — and that `RESERVE` triggers one asynchronously when it
runs short (§4.2). It does not say what the PEP does with the lease it already holds, how many
top-ups may be in flight, or what happens when there is nothing to schedule onto. Three
decisions, and each has a wrong answer that looks reasonable.

**Decision 1 — a top-up replaces the held lease; it does not accumulate.**

The old lease is `RELEASE`d as soon as the new grant lands, returning its unspent remainder to
the pool in the same breath.

The alternative — hold both and sum the remainders — wastes nothing in principle and is worse in
practice. Two leases mean two `expires_at` values to expire early against, two `RELEASE`s to keep
straight at shutdown, and a `remaining_local` that no longer corresponds to any single ledger
row. Spec 04 §2.3 is explicit that the PEP's view is one number per lease; making it a sum across
leases is where `leased` starts to drift, which §2's note already identifies as this protocol's
characteristic failure.

Replacement costs the unspent remainder of the old lease for the moment between the new grant and
the old release — bounded by `lease_size` and by `max_fraction`, and returned rather than lost.

**Decision 2 — top-ups are single-flight per dimension.**

A burst of requests below the low-water mark must produce **one** `ACQUIRE`, not one per request.

Ten concurrent acquires would each take a slice of the pool, and a PEP that cannot spend them
before they expire has stranded most of the budget for the full TTL — spec 04 §14 limitation 1,
which `max_fraction` exists to bound and which this would drive straight to that bound for no
reason. Measured with the guard removed: six requests crossing the mark produced six extra
`ACQUIRE` calls.

**Decision 3 — `reserve()` schedules a top-up but never requires an event loop.**

**Measured:** `asyncio.get_running_loop()` raises `RuntimeError` when called from synchronous
code outside a coroutine — including from a worker thread. `reserve()` is deliberately
synchronous (spec 04 §4.2: "no network, no ledger mutation, no lock"), so it can be called from
either place.

Where there is no loop, the top-up is simply not scheduled and the reserve still succeeds. The
alternative — raising, or blocking to make one — would put a scheduling dependency in the one
code path whose entire purpose is to have no dependencies. A pool that refuses to spend budget it
demonstrably holds, because it could not arrange to fetch more, has the failure exactly backwards.

The cost: a PEP driven purely from worker threads never tops up, and runs its lease down until a
call arrives from the event loop. Acceptable because the PEP is an ASGI application — the hot
path *is* the loop — and stated so that a future thread-pool caller does not discover it.

**Consequences and what was verified.** Each guard was removed in turn and the suite re-run, per
the standing rule that a guard never seen to fire is not a guard. The first pass found **four of
five tests passing vacuously** — the single-flight test never had two concurrent crossings, the
shutdown-drains-top-ups test released its gate before closing, and nothing constructed an unsafe
configuration at all. All five now go red when their guard is removed.

One guard was deleted rather than tested: `_acquire` skipped releasing an old lease that was not
`active`, which is unreachable today because nothing in the pool moves a lease out of `active`
except `aclose()`, and `aclose()` stops top-ups first. A comment marks where T-038's revocation
gossip will make it reachable again.

**Also settled here:** spec 04 §17 Q2, whether heartbeat-based early reclaim is worth it. It is
not — a heartbeat replaces a bound derived from the ledger's own `expires_at` with one derived
from message arrival, which has no bounded lateness, so a live-but-delayed PEP gets its lease
reclaimed underneath it. That is TM-22 through a new channel. Reasoning and resumption trigger
are in spec 04 §17.1.

---

## ADR-026 — A full audit buffer denies the request; `BLOCK` is not offered

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_pep.emitter`, `PLAN.md` §9 T-022, spec 09 step 10, NFR-1, NFR-5

**Context:** `PLAN.md` T-022 requires the back-pressure policy to be *"defined and tested (when
the buffer is full: block, drop, or deny — default is deny, because losing audit records is a
compliance failure, and this choice must be recorded in `DECISIONS.md`)"*. The plan names three
candidates and the default; this records what was actually built and why one candidate is gone.

**Decision: `DENY` (default) and `DROP` (opt-in). `BLOCK` is not implemented.**

**Why deny is the default.** A decision record is the answer to *who authorized this payment?*
The system's entire pitch is chain of custody, and NFR-6 makes the audit ledger tamper-evident —
which is worth nothing if records can go missing under load. So when the buffer is full the
request is refused with `CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED`: a system that cannot record what
it authorized should not authorize.

This is the one place where step 10, which runs *after* the decision, can change the outcome. It
is deliberate and it is the direction that fails closed.

**Why `BLOCK` is not offered.** Blocking means the hot path waits for the audit sink to drain.
`emit()` is synchronous and runs inside the ASGI event loop, so "blocking" there does not stall
one request — it stalls the loop, and with it every other in-flight request, `/healthz`, and the
lease pool's top-up tasks. A slow audit sink would become a total outage.

`DENY` fails the same requests, per-request, with a reason code, while the process keeps serving
health checks and draining the buffer that caused the problem. It is strictly better on every
axis that matters, so `BLOCK` is absent rather than present-and-discouraged: an option that is
never the right choice is a trap in a config file.

If a future deployment genuinely wants to wait, the honest shape is an *asynchronous* emit on a
path that is already awaiting — not a synchronous block on the loop. That is a different API and
would need its own entry here.

**Why `DROP` exists at all.** Some deployments would rather serve than record — a read-only
reporting PEP, say, where the decisions are low-value and availability is the whole point. It is
opt-in, never the default, and **counted**: `emitter.dropped` increments on every discard,
because a dropped audit record that nothing counts is indistinguishable from one that was never
made.

**Consequences.** A saturated audit sink takes the PEP's availability with it. That is the
intended reading and it deserves stating plainly: the buffer's capacity (1,024 records by
default) and the drain cadence (§ spec 04 17.2's 64-record / 500 ms window) are what stand
between a slow ledger and a refusing gateway. Both are configurable, and T-053's load profile
should measure how much headroom the defaults actually give.

**Writing this entry is what found the bug it now describes.** The first implementation counted
a failed batch and *discarded* it, so a broken sink degraded to silently losing records — losing
exactly what the deny policy refuses requests to protect. The argument above would have been one
the code did not honour.

A failed batch is now **retried**, paced by the drain interval, and stays at the head of the
queue while it is. So a persistently broken sink fills the buffer and `DENY` starts refusing
requests: a broken audit path stops authorization the same way a saturated one does. `max_retries`
(3) then bounds a *poison* batch — one the sink will never accept — after which the records are
dropped and counted in `lost_records`, because one bad record must not wedge the pipeline forever.

A second bug fell out of the same test: `flush()` retried in a tight loop, spending the entire
`max_retries` budget in microseconds against a sink that had had no time to recover. That is not
a retry. `flush()` now gives each batch one attempt and leaves the pacing to the drain loop.

**Measured, and recorded because it is a hot-path cost.** With `opentelemetry-api` installed and
no SDK, `start_as_current_span` plus one attribute costs **5.58 µs** — the tracer is a
`ProxyTracer` and the span a `NonRecordingSpan`, but context attach/detach is real work. Against
`decide()`'s measured ~5.2 µs that roughly doubles the decision; against NFR-1's 1 ms budget it
is 0.56%. The budget is the framing that matters, so tracing is on by default, and
`EmitterSettings.tracing=False` exists so T-053 can measure both. `emit()` plus a span
benchmarks at 6.3 µs mean.

**Also measured:** with no SDK a span's `trace_id` is all zeroes and its context reports
`is_valid=False`. `current_trace_id()` returns `None` there rather than handing back a
correlation handle that correlates every decision to every other one — `DecisionRecord.trace_id`
must come from the request (a `traceparent` header, or one the PEP generates), not from the span.

---

## ADR-027 — T-024 runs before T-023, so enforcement never turns on around a stub

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `PLAN.md` §9 M4/M5 ordering, `STATUS.md` gap 11, T-023, T-024

**Context:** T-023 is the end-to-end thin slice and the point where `/readyz` stops reporting
`enforcing: false`. `decide()` takes five inputs. After T-022, four were real — extraction,
verification, caveats, budget — and the fifth, `PolicyEngine`, had no implementation until
T-024 brought Cedar.

Three ways to reach a working slice were on the table:

1. Ship an allow-all `PolicyEngine` and have `/readyz` report *which* steps are live rather
   than a boolean.
2. Build T-024 first, so all five inputs are real when the slice lands.
3. A `PolicyEngine` that denies everything until configured.

An empty revocation set is honest — nothing can revoke until T-038, so nothing is revoked. An
allow-all policy engine is a different thing: it reports that policy was evaluated when no
policy exists, and it is the exact shape of complaint `STATUS.md` gap 11 was opened to record
(*"a component named policy enforcement point that looks like protection and is not"*).

**Decision:** T-024 moves ahead of T-023. Its only dependency is T-019, which was already
done, so nothing blocked it — the ordering in `PLAN.md` §9 reflects milestone grouping (policy
is M5) rather than a dependency.

This costs nothing but a ticket's delay to the first demoable state, and the project has no
deadline pressure. It buys a slice with no stub in it, no `/readyz` contract change made under
pressure, and no ADR excusing a fail-open default in a security component.

ADR-002 already established that sequencing may change while scope does not; this is that.

**Consequences.** M4's exit gate lands one ticket later. `STATUS.md` gap 11 has now moved four
times (T-019 → T-020 → T-021 → T-023), which is three times too many — the difference is that
the earlier moves were estimates written before reading `decide()`'s signature, and this one is
a decision with the code in front of it.

---

## ADR-028 — Cedar in the hot path: parsed once, decimals not scaled, and anything but Allow is a denial

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_pep.policy`, spec 05, NFR-1, T-025, T-029, T-053

**Context:** T-024 puts a general-purpose policy engine in a path with a 1 ms budget. Four
things about `cedarpy` had to be measured before spec 05 could commit to anything, and three of
them changed the design.

**1. The policy set is parsed once, at construction.** Measured, per authorize:

| Arrangement | Cost |
|---|---|
| Source string re-parsed every call | 167.7 µs |
| `PolicySet.from_str` once | **80.1 µs** |
| Policy set *and* entities pre-parsed | 61.7 µs |

The naive spelling costs 17% of NFR-1's entire budget for nothing. The third row is not
reachable: `PLAN.md` §6.5 puts `depth`, `task_id` and `role` on the principal entity and those
change per request. Moving them into `context` to win it back measured **78.5 µs against 83.0**
— under 5% — so the plan's entity model stands. Cedar treats entities as the durable graph and
context as the request; the idiomatic placement is also the specified one, and 5% is not a
reason to make `principal.depth` unavailable to a policy author who expects it.

**2. `Decision` has three members, and the third is a trap.** `Allow`, `Deny`, and
`NoDecision` — the last returned when the policy set fails to parse, with the errors in
`diagnostics.errors`. So:

```python
if response.decision == Decision.Deny:   # WRONG: NoDecision falls through as "not denied"
```

The engine writes `allowed = decision is Decision.Allow`, so an unrecognised outcome — including
a fourth member added by a future Cedar release — fails closed. A bundle that does not parse is
additionally rejected at **load**, which makes `NoDecision` unreachable in production rather
than merely handled. Verified by mutation: flipping the check to `!= Deny` turns two tests red.

**3. Money crosses into policy as a Cedar decimal, unscaled.** The token layer scales money by
10⁴ because biscuit's Datalog compares integers. Doing the same in Cedar would make the NL
compiler (T-029) emit `context.amount <= 1000000000` for *"no payments over ৳100,000"*, and make
a human reviewing a bundle do the arithmetic.

Measured: Cedar's `decimal` extension holds **exactly four decimal places** — `0.0001` is
accepted, `0.00001` is rejected — which is the same precision as `NUMERIC(20,4)` and
`BUDGET_SCALE`. Money therefore crosses into policy with no scale conversion at all, and a
policy reads:

```
context.amount.lessThanOrEqual(decimal("500000.0"))
```

The cost is method syntax rather than `<=`, because Cedar's comparison operators accept only
`long`, `datetime` and `duration` — measured, `<=` against a decimal is a type error. T-029's
templates must emit the method form.

A bare float in the request context is rejected outright as `NoDecision`, which is the correct
outcome for a system whose rule 6 says money never touches a float, and which the engine already
maps to a denial.

**4. Deny by default, confirmed rather than assumed.** An empty policy set returns `Deny` with
no reasons, and Cedar reports the deciding policy id in `diagnostics.reasons` — so
`PLAN.md` §3.2 principle 4 (*every deny names its cause*) is satisfiable. An engine that could
only answer allow/deny would have failed spec 05 §3.

**Consequences.** The decision costs about **85 µs** instead of ~5 µs, so NFR-1's headroom is
about 12×, not the 200× T-019 recorded. That entry has been corrected: it benchmarked four real
steps and one stub, which is not a benchmark of the pipeline. R-2 (*p99 over 2 ms by M8 triggers
a Rust port*) is **comfortable, not closed**, and T-053 should re-measure with a realistic
bundle — the one variable this ADR cannot bound is how large a policy set an operator writes.

`cedarpy` is a new direct dependency, deliberated per `ENGINEERING-RULES`: it is the official
Cedar engine via PyO3, `PLAN.md` §4 already names Cedar as the policy language, and cp312 wheels
exist for `win_amd64` and manylinux x86_64 so neither the dev host nor CI builds from source.

---

## ADR-029 — Bundle signing: PyCA `cryptography`, signed over canonical JSON, rollback caught by a serial

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_core.bundles`, `agentiam_pep.policy_cache`, spec 05 §5.1–§5.4, T-025

**Context:** T-025 requires a bundle's signature to be verified before use, an unsigned or
badly-signed bundle rejected, and — the interesting one — *an older signed bundle rejected
because bundle version must increase monotonically*. Three decisions, plus a new dependency.

**1. The dependency.** `ENGINEERING-RULES` rule 1 says never write your own crypto, so a
library is not optional; the only question is which. Nothing in the lockfile provided Ed25519:
`biscuit-python`'s `PrivateKey`/`PublicKey` expose only `to_bytes`/`from_pem`, with no detached
sign or verify.

**PyCA `cryptography`** — conventional, audited, Rust-backed, cp312 wheels for `win_amd64` and
manylinux x86_64 so neither the dev host nor CI builds from source. PyNaCl would have done as
well; `cryptography` has the broader install base and also gives PEM/DER handling consistent
with how biscuit keys are already serialized.

It goes in **`agentiam-core`**, which needs justifying because that package is I/O-free by
contract. Signing is pure computation — no clock, no network, no filesystem — and
`test_core_purity.py`'s forbidden list does not and should not include it. The alternative was
duplicating the bundle format in the control plane (which signs) and the PEP (which verifies),
and two definitions of *what is signed* is exactly how a signature ends up covering something
other than what is enforced.

**Rejected:** signing the bundle *as a biscuit*, which would have added no dependency at all —
a token carrying a `bundle_hash` fact, verified with the existing root-key machinery. It works,
and it conflates two mechanisms for one reader's convenience. A reviewer asking *why is your
policy bundle a token?* would be asking a fair question.

**2. What is signed: the canonical JSON, not the wire bytes.** `hashing.canonical_json` — the
same canonicalization the audit chain uses. Two encodings of one bundle must produce one
signature, or re-serializing in transit invalidates a perfectly good bundle and the first person
to hit it concludes the signing is broken.

Every field is covered except the signature itself, and there is a parametrized test per field.
`serial` in particular: leaving it out would let a rollback be presented under a valid signature,
which is the whole attack §5.2 defends against.

**Measured**, and it shaped the API: `Ed25519PublicKey.verify` **raises `InvalidSignature`**
rather than returning `False`. `verify_bundle` keeps that. A boolean invites `if verify(...)`
being written where `if not verify(...)` was meant, and the failure of that typo is *accepting
every bundle* — a silent, total loss of the property. Four tamper shapes were checked and all
four raise: flipped signature bit, altered payload, empty signature, wrong key.

**3. Rollback: a serial, not the version label.** `version` is a human label
(`"2026-08-15.3"`) and is what lands in `DecisionRecord.policy_version`. `serial` is a
monotonically increasing integer, and the cache refuses any bundle whose serial does not advance
— *even when the signature is perfectly valid*, which is the point. An attacker replaying an old
legitimately-signed bundle to restore a removed permission presents nothing a signature check
can object to.

Two fields for what looks like one concept, because string labels do not order: `"v10" < "v9"`
lexicographically, and a rollback defence that depends on how an operator names things is not a
defence. There is a test asserting that inequality, so the reason survives the next reader.

**Consequences, and the one place this system does not fail closed.** A rejected bundle leaves
the *previous* one serving (`PLAN.md` §11 EC-P01) rather than emptying the cache. That is
inconsistent with everything else here and deliberate: a forged bundle is evidence of an attack,
and discarding the last known good policy in response would let an attacker disable the policy
layer by sending garbage — a far cheaper attack than forging a signature. The attacker achieves
nothing, and the staleness clock keeps running underneath, so if the real bundle never arrives
the PEP fails closed on age anyway. Rejections are counted and exposed on `/readyz`, which is
what EC-P01's alert reads.

**Also settled:** spec 05 §9 Q2 — whether `stale` denies immediately or serves a grace window.
It denies immediately. A grace window is a second staleness limit with a friendlier name, and it
turns the failure mode into *policy silently out of date* rather than *policy refused*. The
operator's fix is identical either way, and `max_staleness` is already the knob; setting it to
600 s **is** the grace window, stated once instead of twice.

---

## ADR-030 — The operator activation gate blocks deployment of bundles that fail the 51-case corpus

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_pep.activation`, `agentiam_core.policy_testing`, T-026

**Context:** We need to ensure that a newly pushed policy bundle is not hot-reloaded into the cache if it breaks existing critical workflows (T-026). The decision is to enforce this constraint actively within the activation pipeline, executing a defined test corpus (51 cases derived from the demo workflows) against the new bundle *before* allowing it to replace the active cache. 

**Decision:** The activation gate fully executes the policy corpus in-memory using the `cedarpy` engine on the new bundle. If *any* test fails, the bundle is rejected with an HTTP 409 and is never hot-reloaded. 

**Rationale:** Failsafe deployments. An operator error in Cedar authoring shouldn't cause an outage. Catching errors in the activation gate avoids a scenario where a faulty bundle drops critical traffic.

---

## ADR-031 — The Control Plane hosts the Cedar Authoring UI and shares the corpus from `agentiam-core`

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_controlplane.console`, `agentiam_core.corpus`, T-027

**Context:** The operator needs an interface to edit Cedar policies, run tests against them, and see the exact diff of what will change before they activate the bundle (T-027). The corpus was initially located in `agentiam-pep` for the activation gate.

**Decision:** We moved the 51-case corpus from `agentiam-pep` to `agentiam_core.corpus` so that both the Control Plane (for authoring diffs/tests) and the PEP (for the activation gate) share a single source of truth for the tests. We built the Admin Console in `agentiam-controlplane` using FastAPI, Jinja2, HTMX, and Tailwind for a rich, dynamic authoring experience.

**Rationale:** Moving the corpus to `agentiam-core` prevents duplicating the test suite and risking divergence between what the author sees as "passing" and what the PEP enforces at activation. The stack choices (Jinja+HTMX) align with PLAN.md §4.3 to keep the deployment simple (no frontend build step) while enabling live updates.

---

## ADR-032 — The NL->Policy LLM client uses `httpx` to strictly guarantee no external API egress

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_controlplane.nl_compiler.ollama_client`, pyproject.toml, T-028

**Context:** T-028 requires a deterministic, local LLM client for the natural language compiler with a strict requirement: **never an external API**. 

**Decision:** We implemented `OllamaClient` wrapping `httpx.AsyncClient` with the base URL hardcoded to `http://127.0.0.1:11434`. We explicitly rejected using the official `ollama` Python package because raw `httpx` gives us absolute control to guarantee the client cannot be configured to hit a non-localhost egress. The client hardcodes `temperature=0` and `seed=42` for determinism, and utilizes the Ollama `format` parameter to constrain output generation to a JSON schema.

**Rationale:** Security and predictability. By hardcoding the URL and relying on an internal `httpx` client, we physically prevent external egress and satisfy the demo determinism requirements perfectly. It maps all HTTP errors to a generic `OllamaError` to easily trigger the T-031 fallback template logic without leaking connection details.

---

## ADR-033 — The NL->Policy Compiler auto-generates test cases via JSON Schema and evaluates off-path

**Date:** 2026-08-15
**Status:** accepted
**Affects:** `agentiam_controlplane.nl_compiler.compiler`, T-029

**Context:** The LLM needs to output both the Cedar source code and candidate test requests (T-029).

**Decision:** We use Pydantic models (`CompilerTestCase` and `CompilerOutput`) to define the structure and extract a JSON schema from it. We pass this schema to Ollama's `format` parameter. We also established a separate evaluation script (`evaluate_compiler.py`) with a curated 30-case dataset (`dataset.json`) to benchmark the success rate using the `cedarpy` engine.

**Rationale:** Pydantic is already in the dependency tree and handles JSON schema generation flawlessly. Using a structured output ensures the Control Plane can directly parse the candidate test cases and surface them to the user. The standalone evaluation script keeps the heavy GPU requirement out of the automated CI pipeline.

---

## ADR-034 — Dual-Gating for Generated Policies

**Date:** 2026-08-16
**Status:** accepted
**Affects:** `agentiam_controlplane.app`, T-030

**Context:** The NL->Cedar compiler generates Cedar policy and test cases based on an operator's plain English input. However, verifying the intent of natural language is inherently fuzzy.

**Decision:** We require **both** the auto-generated test suite AND the 51-case master corpus to pass before a generated policy can be activated in the Control Plane.

**Rationale:** The master corpus prevents regression of the global invariants (like NFR-1 limits and immutable rules). The auto-generated tests prove that the LLM's own internal logic about the specific prompt holds true. By gating deployment on *both*, we combine global invariant safety with localized intent safety.

---

## ADR-035 — Stateless Intent Binding for Drift Detection

**Date:** 2026-08-16
**Status:** accepted
**Affects:** `agentiam_pep`, `agentiam_sdk`

**Context:** Drift v0 requires scoring the semantic divergence between the English task intent and the requested action intent. However, the PEP operates without network lookups, so it only sees the cryptographic `intent_hash` embedded in the token's authority block.

**Decision:** The SDK will transmit the plain English task intent via the `AgentIAM-Task-Intent` HTTP header, alongside the `AgentIAM-Action-Intent`. The PEP will hash the task intent using `agentiam_core.hashing.hash_object` and assert it matches the token's `intent_hash`.

**Rationale:** This solves the stateless verification problem for drift. The PEP avoids querying the control plane for the original task string. If the hashes match, the PEP knows the provided English text is authentic and can use it in the Drift Oracle to query semantic embeddings.

---

## ADR-036 — Drift features f3, f4 and f6 are deferred; T-033 ships f1, f2 and f5

**Date:** 2026-08-16
**Status:** accepted
**Affects:** `agentiam_core.drift_features`, `agentiam_pep.drift`, T-033, spec 06 §5

**Context:** `PLAN.md` §6.6 defines six drift features feeding a calibrated logistic
regression. T-033's acceptance criterion asks for all six.

Two facts change what that criterion is worth. First, **T-034 (the labelled dataset) and
T-035 (the classifier) are both deferred**, so nothing consumes a feature vector this cycle
— the six features feed a model that will not exist for the submission. Second, three of
the six need state the PEP deliberately does not hold:

* **f3** scope-in-task-plan prior — needs per-task-type priors.
* **f4** step position / sequence anomaly — needs the request's position in a trace.
* **f6** historical frequency of `(task_type, scope)` — needs history.

Spec 06 §1.1 makes statelessness the load-bearing design choice, and ADR-035's whole
stateless intent binding rests on it. `PLAN.md` sketches a `drift_observations` table to
hold this history; it exists nowhere — no model, no migration, no writer.

**Decision:** T-033 delivers **f1, f2 and f5** — the three computable from the request
alone. f3, f4 and f6 are deferred, with T-034 as the resumption trigger, since the dataset
work is where per-task history first has to exist anyway.

**Cost, stated plainly:** the drift feature vector is half a vector. If T-034 is ever taken
up, the classifier starts from three features rather than six, and the three missing ones
are exactly the *temporal* signals — which is where the slow-drift evasion named in
`PLAN.md` §20 (A-27) would show up. Rule-based v0 already cannot see slow drift; this does
not make that worse, but it does not help either.

**Rejected alternative:** computing all six with f3/f4/f6 returning a neutral constant. That
satisfies "six features computed" literally while shipping three features that measure
nothing, and a recorded constant is indistinguishable in the dataset from a real
observation of zero. A missing feature is honest; a fabricated one is not.

---

## ADR-037 — The embedding client is per-process and warms itself, because cold start is 14 s

**Date:** 2026-08-16
**Status:** accepted
**Affects:** `agentiam_pep.drift.EmbeddingClient`, spec 06 §4.1-§4.2, T-033

**Context:** T-033 asks for the "embedding model cached at startup". That reads like an
optimisation. Measuring it showed it is not.

Against `nomic-embed-text` (768 dimensions) on the development machine:

| | measured |
|---|---|
| cold embedding call (model not resident) | **14,244 ms** |
| warm call, median / p95 (n=20) | 17.8 ms / 83.4 ms |
| `httpx.Client` construction alone, median / p95 (n=20) | **724.7 ms** / 1,603.5 ms |
| cache miss, client-per-call — T-032 as shipped | 747.9 ms |
| cache miss, shared client — T-033 | **83.3 ms** |

Two separate defects in T-032's shipped oracle fall out of this:

1. A cold call takes 7x the oracle's own 2 s timeout, so the **first** scored request after
   the model is evicted always times out and fails open. Drift was not slow on a cold PEP;
   it was absent. Ollama evicts an idle model after roughly five minutes, so this recurs in
   normal operation, not only at boot. `lru_cache` does not memoize exceptions, so every
   request in the cold window re-paid the full timeout.
2. Constructing an `httpx.Client` per cache miss cost a median 724 ms of **blocking work on
   the asyncio event loop**, inside `decide()` — 37% of the 2 s budget spent before a byte
   was sent, and at p95 approaching the timeout on its own.

**Decision:** `EmbeddingClient` holds one `httpx.Client` for the process, caches vectors by
text, and exposes `warm()` — which uses a separate 60 s timeout (the hot-path 2 s cannot
load a cold model) and sets Ollama's `keep_alive` so the model stays resident rather than
being re-warmed one request at a time.

**Rationale:** `warm()` returns a bool and never raises. Startup must not fail because an
advisory heuristic is unavailable (spec 06 §2.1), but the operator should be told, so the
outcome is logged and returned rather than swallowed.

Failures are deliberately **not** cached. The cold window is exactly when calls fail, and
remembering a failure would keep drift dead until the process restarted — converting a
transient outage into a permanent one.

**Note:** this does not fix the blocking-call-on-the-event-loop problem, only its magnitude
(748 ms → 83 ms per miss, and 0 ms on a hit). The sync client still blocks the loop inside an
`async` pipeline. Making the oracle async is its own change, on the ticket that wires
features into the decision record.

---

## ADR-038 — The compiler's timeout was below its own warm median

**Date:** 2026-08-16
**Status:** accepted
**Affects:** `agentiam_controlplane.nl_compiler.ollama_client`, T-028, STATUS gap 18

**Context:** `OllamaClient` shipped with a hardcoded 30 s timeout (ADR-032). The model it
names, `qwen2.5:7b-instruct-q4_0`, was not installed on the development machine, so until
now the number had never met a real generation.

Measured once it was, with the model resident in 5.32 GB of VRAM (`ollama ps` confirms GPU,
so this is not a CPU-fallback artefact):

| | measured |
|---|---|
| cold generation (model load + inference) | **216.3 s** |
| warm generation, n=5 — median | **45.2 s** |
| warm — min / max | 24.5 s / 233.7 s |

The 30 s budget was below the **warm median**. It failed every first call and most
subsequent ones, and reported each failure as `OllamaError("timed out")` — indistinguishable
from Ollama actually being down.

**Decision:** default timeout **300 s**, and `keep_alive: "30m"` on every request so the
model stays resident. `warm()` is added, mirroring ADR-037, and returns a bool rather than
raising — the console has plenty to do that does not involve the compiler.

**Rationale:** this is the operator-initiated authoring path, not a request path. NFR-1
governs `decide()`, not this. A timeout that actually covers the work is worth more than a
number that looks responsive and produces false failures. 300 s clears the worst warm case
observed (233.7 s) with margin, and the cold path (216.3 s) too.

**What this does not fix:** 45 s median is still poor for a live demo beat, and it is the
*floor* — not something a longer timeout improves. `DEMO.md` beat 5 is now honest about the
latency rather than silently failing at 30 s, but the underlying cost is the model's. T-031
(the template fallback, deferred) is the mitigation the plan already identified, and this
measurement strengthens the case for un-deferring it.

---

## ADR-039 — The activation gate is enforced server-side, and refusal is 409 not 422

**Date:** 2026-08-16
**Status:** accepted
**Affects:** `agentiam_controlplane.app`, T-030, ADR-030, ADR-034, STATUS gap 16

**Context:** ADR-034 decided that both the auto-generated tests and the 51-case master
corpus must pass before a generated policy is activated. ADR-030 fixed the refusal status
at 409. Neither was enforced: `POST /policy/activate` assigned `store.current_source` and
returned 200 unconditionally — no corpus, no auto-tests, not even a Cedar parse.
`can_activate` was computed and passed to the template, so the gate existed **only in the
UI**, and a direct POST installed anything, unparseable Cedar included.

The test that existed asserted the endpoint *accepted* a new policy, which documented the
missing gate as correct behaviour.

**Decision:** the endpoint parses the candidate and runs the full corpus before assigning.
On failure it returns **409** with the failing case names, and the previous policy keeps
serving (spec 05 §5.5).

It does **not** call `agentiam_pep.activation.activate_bundle`, though it mirrors it. That
function also verifies an Ed25519 signature and a monotonic serial, and the console has no
bundle signing — `DummyBundleStore` is still a stub. Those two gates arrive with real bundle
publication. The corpus gate is the one with something to check today, and it is the one
that was missing.

**Sub-decision — `source` defaults to `""` rather than being required.** An empty policy
denies everything and would take the demo down, so it must be *refused* (409), not rejected
as a malformed request (422). Measured: httpx drops an empty form value, so a required field
yields 422, while a browser sends `source=` and would reach the gate. Defaulting to `""`
makes both paths agree on 409, and the browser is the path that matters.

---

## ADR-040 — The compiler runs on hosted inference for now; local is the production target

**Date:** 2026-08-16
**Status:** accepted — **supersedes ADR-032's no-egress guarantee**
**Affects:** `agentiam_controlplane.nl_compiler.llm`, T-028, T-029, `DEMO.md` F-1, NFR-10

**Context:** ADR-032 hardcoded the compiler's base URL to `127.0.0.1` specifically so that
external egress was impossible. That was the right call for a system whose selling point is
control over what agents may do — and it is not what the measurements support today.

Against `qwen2.5:7b-instruct-q4_0`, resident in 5.32 GB of VRAM on a development GPU
(ADR-038): cold generation **216.3 s**, warm median **45.2 s**, worst warm **233.7 s**.
Demo beat 5 is budgeted **90 s end to end**. And that is the *favourable* case: the
deployment target is a cloud VM without a GPU, where a 7B model is markedly slower still.
Renting GPU inference is not affordable at prototype stage.

**Decision:** the compiler talks to a pluggable `LLMClient`. `GroqClient` (hosted) is the
default while AgentIAM is a prototype; `OllamaClient` (strictly local, unchanged) remains a
first-class backend. `AGENTIAM_LLM_BACKEND` selects, and with nothing set a present
`GROQ_API_KEY` means Groq while its absence falls back to local — so a machine with no key
still runs rather than failing at import.

**This is a real trade, and it should be stated rather than glossed:**

* **Egress.** The operator's policy text now leaves the machine for the compiler path only.
  Tokens, decisions, budgets, the ledger and the audit chain remain entirely local — the
  enforcement core never had, and still has no, network dependency. What is exported is one
  English sentence and the Cedar it compiles to.
* **`DEMO.md` F-1** claimed "everything is local, zero external dependencies". That claim is
  now false for beat 5 and F-1 is rewritten around the local fallback instead — which is a
  *better* drill, since it exercises a real capability rather than asserting one.
* **Determinism.** ADR-032 claimed reproducibility from `temperature=0` and `seed=42`.
  Hosted inference makes that best-effort at most. The compiler does not depend on it: what
  makes a generated policy safe to activate is the corpus gate (ADR-039), not
  reproducibility. This is worth being precise about, because ADR-032 overstated it even
  locally — a fixed seed constrains sampling, not kernel-level nondeterminism.
* **NFR-10 / §14.4.** Unaffected. The IP claim is about authorship of this repository's
  code, and calling a third-party API no more transfers ownership than calling Postgres
  does. But the *narrative* is weaker — "runs on your hardware" is a stronger story than
  "our prompt against someone's API", which is part of why local remains the target.

**Rationale for the shape rather than a straight swap:** selection is configuration, so the
migration back is a config flip, not a rewrite. `tests/unit/test_llm_backend.py` pins that
property — the promise is checked rather than merely asserted. `OllamaError` now subclasses
`LLMError` so callers, including T-031's deferred template fallback, catch one type
regardless of which backend is live.

**The key never appears in code.** It is read from `GROQ_API_KEY`; `.gitignore` already
covers `.env` and `.env.*`; `.env.example` documents the variable with an empty value. A
missing key raises at construction rather than at first request, because failing when the
console starts is far easier to diagnose than failing the first time an operator writes a
policy on stage. HTTP errors deliberately do not echo the response body, since a provider
error can repeat the request content — the operator's policy text — into the console UI.

**Resumption trigger for the migration:** funded inference hardware, or a customer whose
data residency terms forbid the hop. Either flips `AGENTIAM_LLM_BACKEND` to `ollama`.

### Addendum — the free tier's real limits, measured

Read from the API rather than assumed, after two guessed pacing values both proved wrong:

| | |
|---|---|
| tokens per minute (`x-ratelimit-limit-tokens`) | 12,000 |
| **tokens per day** (from the 429 body) | **100,000** |
| requests per day | 1,000 |
| measured cost of one compile | **~1,811 tokens** |

So the free tier affords roughly **55 policy compiles per day**, and a single 30-case
evaluation run costs ~54,000 tokens — **more than half the daily budget**. Two runs
exhaust it.

Three consequences, all of which bear on the demo rather than just on tooling:

1. **The demo is comfortably inside the limit.** Beat 5 is one compile, and a judge
   experimenting might do five. That is a tenth of a day's budget.
2. **The evaluation is a rationed resource.** `--validate` runs the whole dataset against
   its reference policies with no model at all, so dataset iteration is free; only
   measuring the *compiler* costs quota.
3. **A rate-limited demo fails in a visible place.** `GroqClient` retries 429 with
   `Retry-After`, which covers a burst, but nothing recovers an exhausted daily quota.
   That is a concrete argument for un-deferring T-031's template fallback, or for the Dev
   Tier, before the submission demo.

**The quota is charged per organization, not per key — measured.** Three additional API
keys were tested against the exhausted budget. A trivial `max_tokens: 1` request on each
returned HTTP 200, which looks like fresh quota; a *real* 1,814-token compile on the same
key returned 429 naming `org_01jtxk8hy9exf9p5kkghgbgfna` — the same organization as the
original key. The 200s were headroom, not a new budget.

So issuing more keys from one account buys nothing, and issuing them from several accounts
would be multi-account circumvention of the free tier: against Groq's terms, detectable,
and worst if the detection lands the week of a submission demo. Iterating on the dataset
stays free either way, because `--validate` uses no model.

### Addendum 2 — a third backend, because the daily token cap is the wrong shape

`GeminiClient` is added and becomes the preferred hosted option. The reason is the *shape*
of the limit rather than its size:

| | Groq free | Gemini free (`gemini-2.0-flash`) |
|---|---|---|
| requests / day | 1,000 | 1,500 |
| **tokens / day** | **100,000** | no daily token cap |
| tokens / minute | 12,000 | 1,000,000 |

A 30-case evaluation costs ~54,000 tokens. Against Groq's free tier that is over half a
day's budget; against Gemini's it is 30 of 1,500 requests. The measurement stops being
rationed, which matters because an unmeasurable compiler is how STATUS gap 19 survived
undetected for four tickets.

**The privacy trade is different and must not be glossed.** Google's *unpaid* tier grants
them the right to use submitted content to improve their products, and the submitted
content here is the operator's policy text. That is acceptable for a prototype on exactly
the reasoning already accepted above, unacceptable for a customer deployment, and avoided
entirely by `AGENTIAM_LLM_BACKEND=ollama`. Both providers' paid tiers drop the clause.

Selection order with nothing configured: Gemini, then Groq, then local. The key travels in
the `x-goog-api-key` header rather than the query string, because a URL lands in proxy and
server logs in a way a header does not.

---

## ADR-041 — T-037's persistence half: a config-list root key and approver set, extended
## request bodies, and `max_depth = 1` on every elevation

**Date:** 2026-08-16
**Status:** accepted — both custody mechanisms are named stopgaps, not decisions to build on
**Affects:** `agentiam_core.escalation`, `agentiam_controlplane.{settings,escalations_api,
db.escalations,db.escalation_sink}`, `agentiam_pep.{pipeline,escalation_sink}`, `PLAN.md` §8

**Context:** the T-037 commit that shipped the pure workflow (`agentiam_core/escalation.py`)
deliberately stopped there: "the escalations table, the four HTTP endpoints in `PLAN.md`
932-936, and the console queue" were left for a second pass, because they need Postgres and
FastAPI rather than the rules the ticket's acceptance criteria are actually about. This ADR
covers that second pass, and the four places it had to choose something `PLAN.md` doesn't
fix.

**1. The root signing key.** Approving an escalation mints a fresh root-signed `Mandate`
(the T-037 commit's own reasoning: `attenuate()` cannot widen, so elevation cannot be an
attenuation of the agent's token). No issuance service exists yet to custody that key —
every `mint_root()` call anywhere in the repo before this ticket was test-only. Threat model
A3 names the target ("vault in dev"); until an issuance service exists, `agentiam_controlplane
.settings.ControlPlaneSettings.from_env()` reads a hex-encoded Ed25519 private key from
`AGENTIAM_CONTROLPLANE_ROOT_PRIVATE_KEY`, mirroring `agentiam_pep.config`'s
`AGENTIAM_PEP_*` pattern rather than inventing a second one. Stated as a stopgap in the
module docstring; resumption trigger is the issuance service `PLAN.md` §8 assumes but never
schedules as its own ticket.

**2. Who may approve.** `approve()`/`deny()` need an authorized-approver set, and T-043
(Keycloak OIDC) is not built — there is no session identity to check against. Until it
lands, `AGENTIAM_CONTROLPLANE_APPROVERS` is a fixed comma-separated config list, and the
caller names which approver is acting in the request body (`ApproveRequest.approver`,
`DenyRequest.approver`) rather than it coming from a session. Same shape the already-shipped
`tests/unit/test_escalation.py` uses (`APPROVERS = frozenset({...})`), just sourced from the
environment instead of a test literal.

**3. `POST /v1/escalations`'s body is bigger than `PLAN.md` §8 shows.** The plan's sketch —
`{decision_id, requested_scope, requested_amount, reason}` — is what a UI form would submit,
not what `Mandate` needs to exist (spec 01 §4: `task_id`, `principal_id`, `intent_hash`, none
of which the plan's four fields carry, and which the escalating decision's own context is the
only source of). The endpoint accepts all of them; `agentiam_pep.pipeline.Pipeline.authorize()`
supplies them automatically from the `RequestContext` when an `ESCALATE` outcome fires and an
`EscalationSink` is configured, so a human caller hitting the endpoint directly is the only
path that has to supply them by hand. `POST .../approve` similarly gained `narrowed_scopes`
(plural — `PLAN.md` writes `narrowed_scope`, singular, but a request can name more than one
scope) and both resolution endpoints gained `approver` per point 2.

**4. Every elevated token gets `max_depth = 1`.** `PLAN.md` never fixes this number.
`ElevationGrant` carries what was approved (scopes, amount, validity window) but not a
delegation depth, and the pure `agentiam_core.escalation` module has no opinion on one — the
choice belongs to whoever mints, so it lives in
`ControlPlaneSettings.elevation_max_depth` (default `1`) rather than in core. The grant is
for the escalating agent's direct, one-time use on the task that triggered it, not a new root
of a delegation chain; `1` forbids that token from minting any children at all, which is the
narrowest reading consistent with "elevation is not an attenuation" and costs nothing the
approval didn't already grant.

**Locking, not the pure check alone, proves EC-A10 under real concurrency.** The already-
shipped `agentiam_core.escalation` module's docstring says a persisted implementation needs
an `UPDATE ... WHERE state = 'pending'`; `db/escalations.py` uses `SELECT ... FOR UPDATE`
before calling `approve()`/`deny()` instead — same effect, same pattern `db/ledger.py`
already established for the identical problem. `tests/integration/test_escalations.py` races
ten concurrent approvers against one escalation and asserts exactly one wins, the same shape
`test_ledger_commit.py` uses for `LEDGER_COMMIT`'s G4.

**A failed escalation write fails the request closed.** `Pipeline.authorize()` treats a sink
exception the way `ADR-026` treats a full audit buffer: a system that cannot record *that a
human was asked* must not tell the agent one was asked, so it denies with
`CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED` rather than returning an `ESCALATE` response with no
id to follow up on.

**Not done here, and left to the tickets that already own them:** the rich approve/deny
screen with inline narrowing is T-050's acceptance criterion, not this one's — the console
page added here (`GET /escalations`) is a read-only queue with two prompt-and-fetch buttons,
enough to satisfy T-037's own "pending queue in the console" line without pre-building T-050.
A sweeper that persists `EXPIRED` onto a stale `pending` row is not built either;
`state_at()` already makes "TTL expiry auto-denies" true for every reader without one
(`db/escalations.list_by_state` excludes an unswept-expired row from a `pending` query for
the same reason), and the schema's `CHECK` already allows the `expired` state so adding a
sweeper later needs no migration.

---

## ADR-042 — `redis` (redis-py, async client) is added as a real dependency for T-038

**Date:** 2026-08-17
**Status:** accepted
**Affects:** `agentiam-controlplane`, `agentiam-pep`, T-038, `docker-compose.yml`

**Context:** Redis has been running in `docker-compose.yml` since T-001 ("Cache/leases/gossip
| Redis 7 ... Also pub/sub for revocation gossip", `PLAN.md` §7), but no package in this
workspace has ever imported a Redis client — `import redis` fails against the venv as of this
ticket. Spec 07 §5 requires it for two things: the control plane publishing revocations to
`agentiam:revocations` on write, and every PEP subscribing to that channel for the fast path
(spec 07 §5.1). Rule 7 requires this entry before the import lands.

**Decision:** `redis>=5.0` (the official `redis-py` package; `redis.asyncio` has shipped
pub/sub and connection pooling natively since 4.2, so no separate `aioredis` package is
needed — that project merged into `redis-py` upstream). Added to both
`agentiam-controlplane` (publish + the `GET /v1/revocations` pull endpoint's server side
needs no Redis client at all, only Postgres — but the *revoke* write path does) and
`agentiam-pep` (subscribe). Not added to `agentiam-core`: the purity rule (rule 3) forbids
any I/O import there, and `RevocationOracle.is_revoked()` (spec 07 §3.2) stays a synchronous
in-memory lookup regardless of what feeds it — `agentiam_core` never imports `redis`.

**Why this doesn't weaken NFR-1 or the core-purity guarantee:** the hot path
(`decide()`) never touches Redis. Only a background consumer inside the PEP process
(spec 07 §4.3) does, updating the same in-memory `set[str]` `InMemoryRevocationSet` already
used — `decide()`'s call to `is_revoked()` is unchanged, still zero I/O, still on the
`agentiam_core` side of the purity boundary the CI check enforces.

**Alternative considered:** polling Postgres directly from every PEP instead of Redis
pub/sub, and dropping the push path entirely. Rejected: spec 07 §5.2 already establishes pull
as the correctness backstop and push as the latency optimization that makes NFR-4 (< 2 s p99)
realistic — pull alone, at a `pull_interval` of a few seconds, could not hit that bar. Redis
is already provisioned infrastructure (T-001), so this is wiring a client to a service that
exists, not standing up a new one.

---

## ADR-043 — T-038 implementation choices spec 07 left open

**Date:** 2026-08-17
**Status:** accepted
**Affects:** `agentiam_controlplane.{revocations_api,db.models,db.revocations}`,
`agentiam_pep.revocation`, T-038

**Context:** spec 07 fixed the mechanism and the safety argument; a few concrete choices were
left to whichever ticket implements it (its own §12 says so for two of these). Recorded here
rather than silently decided in code.

**1. `POST /v1/revocations` reuses `ControlPlaneSettings.approvers` for authorization.**
Neither `PLAN.md` §8 nor spec 07 specifies who may revoke. Rather than invent a third
stopgap alongside the root-key-in-env-var and approver-config-list ones ADR-041 already
named for escalation approve/deny, the revoke endpoint checks `revoked_by` against the same
`approvers` set. One config list, one meaning ("identities this deployment trusts to make
irreversible-in-effect authority decisions"), covering both escalation resolution and
revocation — not two things to keep in sync by hand.

**2. `revocations.seq` is a database `IDENTITY` column, separate from the UUID `id` primary
key.** Spec 07 §3.1 specifies the split but not the mechanism. `sqlalchemy.Identity()` (a
`GENERATED ... AS IDENTITY` column in Postgres) was chosen over a manually-assigned counter
(the way `audit_records.seq` is assigned under an explicit row lock, spec 08 §4) because
`revocations` has no equivalent single-row lock to assign it under — `block_id UNIQUE` is
already the entire concurrency-correctness mechanism (§9), and `seq` only has to be
*monotonic and unique*, not *contiguous*, for the pull cursor to work. A database identity
column gives that for free without adding a second lock.

**3. The staleness boundary in `RedisRevocationSet.is_revoked()` is inclusive**
(`age >= staleness_limit_s` raises, not `>`). Spec 07 §5.3 doesn't fix the boundary; made
consistent with `agentiam_core.escalation.Escalation.is_expired()`'s existing convention
(`now >= self.expires_at`) rather than introduce a second, opposite convention for what is
conceptually the same kind of question — "has this deadline passed."

**4. The revocation channel name (`agentiam:revocations`) is a literal string duplicated in
both `agentiam_controlplane.db.revocation_publisher.CHANNEL` and
`agentiam_pep.revocation.CHANNEL`, not imported from one package into the other.** The two
packages are separate deployables (control plane and PEP run as different processes, T-018's
own framing) that have never imported from each other; the pattern already established by
route configs and reason codes is that they agree via `PLAN.md`/the specs, not via a shared
runtime import. Introducing a cross-package import for one string constant would be a new,
narrower coupling than the rest of the codebase has, for a value that changes approximately
never.

---

## ADR-044 — `fastbloom-rs` for T-039's counting Bloom filter, chosen by measurement, not by name

**Date:** 2026-08-17
**Status:** accepted
**Affects:** `agentiam-pep` (`revocation.py`, `pyproject.toml`), root `pyproject.toml` (mypy
override), T-039

**Context:** `PLAN.md` line 1157 requires "a counting Bloom filter plus exact set" in front
of `RedisRevocationSet`'s exact set, sized for EC-R10 (10,000 revocations), for O(1)
negative answers (spec 07 §3.2). Rule 7 requires a written justification before a new
dependency lands, the same as ADR-042 for `redis`.

**The obvious first choice failed on measurement, not on features.** `pyprobables` is the
conventional pure-Python counting Bloom filter (MIT, well-documented `CountingBloomFilter`
API). Probed against 10,000 128-hex-char ids (the real shape of a biscuit revocation id,
spec 07 §3.1) at `false_positive_rate=0.01`: **~92 µs per `check()` call, ~920 ms for 10,000
lookups** — a plain Python `set.__contains__` over the same 10,000 ids took **~0.76 ms**
for the same count, roughly **900–1,200x faster than the Bloom filter meant to sit in front
of it**. A "performance layer" that is three orders of magnitude slower than the thing it
guards is a net loss, not a win — it would make every `is_revoked()` call slower than
skipping the Bloom filter entirely, directly contradicting spec 07 §3.2's stated purpose
("O(1) negative answers at scale"). This is exactly the class of claim `CLAUDE.md`'s
working notes ask to be checked against the running system before being written down, so it
was probed rather than assumed from the package's popularity.

**Decision:** `fastbloom-rs>=0.5` (Apache-2.0, Rust-backed via PyO3-style bindings, ships
`cp37-abi3` wheels for `win_amd64` and `manylinux2014_x86_64` — the same wheel-availability
bar this workspace already applies to `cedarpy`/`cryptography`, so neither the dev host nor
CI builds from source). Its `CountingBloomFilter` (`FilterBuilder(...)
.build_counting_bloom_filter()`) measured **~0.25 µs per lookup at the same 10,000-id
sizing — ~370x faster than `pyprobables`, and close to the plain-`set` baseline** — while
still being a real counting Bloom filter with `add_str`/`contains_str`/`remove_str`
(verified: `remove_str` on an added id makes `contains_str` false again), so it satisfies
`PLAN.md`'s literal wording, not just its intent, and keeps `remove` available for whenever
spec 07 §8's pruning job lands (not this ticket — nothing calls `remove_str` yet, since
nothing un-revokes an id per spec 07 §9).

**Also benchmarked and rejected:** `rbloom` (Rust-backed, ~0.10 µs/op, fastest of all
four, but a plain Bloom filter with no counting/removal — would have needed its own
deviation-from-`PLAN.md` justification for the "counting" word) and `bloom-filter2`
(pure Python, ~52 µs/op — same order-of-magnitude problem as `pyprobables`, just less bad).

**Placement (mirrors the handoff note's own recommendation):** the filter lives *inside*
`RedisRevocationSet`, not as a separate class — `is_revoked()` checks `_bloom` first; a
negative returns immediately without touching `_revoked` at all; a positive falls through
to the existing `_revoked` membership check, which stays authoritative. `_bloom` is kept in
lockstep with `_revoked`, updated in both `_pull_once` and `_handle_push`. `bloom_capacity`
defaults to 10,000 (EC-R10) and `bloom_false_positive_rate` to 0.01, both constructor
parameters — exceeding `bloom_capacity` degrades the false-positive rate (more lookups pay
the `_revoked` fallthrough) but never correctness, since every Bloom positive is still
checked against `_revoked`.

**mypy:** `fastbloom-rs` ships no stub package and no `py.typed` marker, so
`[[tool.mypy.overrides]] module = ["fastbloom_rs.*"]` with `ignore_missing_imports = true`
was added to the root `pyproject.toml`. `disallow_any_unimported` still flags the one place
the resulting `Any` would otherwise leak into a typed signature (`self._bloom`'s
annotation); silenced there with an explanatory `# type: ignore[no-any-unimported]` rather
than by relaxing the strict-mypy config the ADR-042/043 dependencies already meet.

**Consequences:** one more compiled (Rust) dependency in `agentiam-pep`, alongside
`cedarpy` and `cryptography` — same wheel-availability guarantee, same trust model (audited,
named crate). The 10,000-id property test (`tests/unit/test_pep_revocation.py
::TestBloomFilterZeroFalseDenials`) and the NFR-4 measurement
(`tests/integration/test_revocation_nfr4.py`, real Redis + real Postgres, 3
`RedisRevocationSet` instances, 60 real propagation samples) both exercise this choice
directly rather than trusting the vendor's own benchmarks.

---

## ADR-045 — T-040's tree shape and measurement scope, where `PLAN.md` left both open

**Date:** 2026-08-17
**Status:** accepted
**Affects:** `tests/integration/test_subtree_revocation.py`, T-040

**Context:** `PLAN.md` line 1160 names the acceptance criterion ("revoke root → a depth-4
tree of 12 agents all fail within 2 s; a sibling subtree is unaffected") but not the tree's
shape, how many oracle instances measure it, or which layer proves "fail" — none of that is
in spec 07 either (§11's EC-R02/EC-R03 rows name the two scenarios, not their shape). Three
choices were made rather than left implicit.

**1. Shape: three independent depth-4 chains of 4 agents each, not one branching tree.**
`agt-a1→a2→a3→a4`, `agt-b1→…→b4`, `agt-c1→…→c4`, all under one root mandate — 12 agents,
each subtree reaching exactly depth 4. This satisfies "depth-4 tree of 12 agents" (`12 = 3
× 4`) while making the sibling-isolation test unambiguous: subtree B and C share **no**
block id with subtree A below the root, so "unaffected" has only one meaning to verify. A
single branching tree (e.g. a binary tree to depth 4, 15 nodes trimmed to 12) would still
demonstrate ancestor-walk correctness but makes picking a clean sibling pair — one whose
*only* shared id is the root's — a matter of choosing the right two branches rather than
true by construction.

**2. One `RedisRevocationSet` oracle, not T-039's three.** T-039's NFR-4 test already
proved propagation holds across 3 independent PEP instances against synthetic block ids;
repeating that with three oracles here would re-prove push/pull convergence, not extend it.
This module's job is different — proving a *real* `attenuate()`-built chain's
`revocation_ids` tuple has the ancestor ordering `decide()` depends on (spec 07 §2), and
that sibling subtrees really do share no id — so one oracle is enough to carry that proof,
and the multi-instance claim stays where it was measured.

**3. Proof runs at `agentiam_core.decide()`, not through the full PEP HTTP stack.** T-040's
own dependencies are T-039 (the cache) and T-011 (the SDK's `attenuate()`) — not T-018/T-023
(the gateway/pipeline). `test_thin_slice.py` already proves a token reaching `decide()`
through the full stack works end-to-end; wiring 12 agents through Cedar policy and the
lease pool here would mostly test policy authoring for 12 scopes, not revocation
propagation. `decide()` is called directly with a real `RedisRevocationSet` and a real
chain, and `policy`/`budget` are stubbed to always allow — so a deny can only come from
revocation, and the test proves exactly the mechanism the ticket names.

**Consequences:** measured propagation on this run was **11–79 µs** for both the root
revoke (12/12 agents) and the mid-tree revoke (4/4 in the revoked subtree) — push-path,
loopback-only, same caveat T-039's NFR-4 number carries: this is not a network-separated
deployment figure, and should be re-measured in a less friendly environment before the
evidence pack cites it as final (T-053, per the standing note in `CLAUDE.md`).

---

## ADR-046 — T-043's Keycloak OIDC integration: library choice, session wiring, and four
## things the running system disagreed with the plan on

**Date:** 2026-08-16
**Status:** accepted
**Affects:** `agentiam_controlplane.{auth,settings,app,escalations_api}`, `docker-compose.yml`,
`deploy/keycloak/realm-export.json`, `PLAN.md` §8, ADR-041 point 2

**Context:** `PLAN.md` line 1174 fixes T-043's accept criterion as "human login; task
approval requires a valid session; `principal_id` from the OIDC `sub` flows into the
mandate and appears in the custody chain." No spec file governs OIDC (all ten named specs
are about the token/policy/revocation/audit core, not console auth), and no "task approval"
workflow distinct from *escalation* approval exists anywhere in the codebase — grepped,
confirmed absent. ADR-041 point 2 already named the target this ticket closes: `POST
/v1/escalations/.../approve` and `.../deny` trusted a request-body `approver` field because
"no session identity exists yet (T-043)." This ADR is that closure.

**1. Library: `authlib`, not a hand-rolled authorization-code flow.** Rule 1 forbids writing
crypto; verifying an ID token's signature against a JWKS, and getting state/nonce/PKCE
right, is exactly that kind of code. `authlib.integrations.starlette_client.OAuth` does
discovery (`{issuer}/.well-known/openid-configuration`), the redirect, the code exchange,
and JWKS-based ID-token verification. `authlib` ships no `py.typed` marker; `types-authlib`
is added as a mypy-only dev dependency rather than blanket `ignore_missing_imports`, the
same choice already made for `fastbloom-rs` (ADR-044) for a different reason (no stubs
exist at all there; here they exist but one method — `OAuth.create_client` — is untyped,
documented with a `# type: ignore[no-untyped-call]` rather than suppressed module-wide.

**2. Session mechanism is a separate concern from login, and is wired unconditionally.**
`ControlPlaneSettings` gained `session_secret_key` (signs the cookie) as a *required* field
— `SessionMiddleware` is installed whenever `session_factory` + `escalation_settings` are
both supplied, exactly the same condition that already mounts the escalation router. A new
`OIDCSettings` (`issuer`, `client_id`, `client_secret`) is independently optional and only
controls whether `/auth/login`, `/auth/callback`, `/auth/logout` are mounted. The effect:
`POST .../approve` and `.../deny` demand a real session **unconditionally** as of this
ticket — there is no code path left that reads `approver` from the body — but a deployment
(or a test) can produce that session by any means that yields a validly-signed cookie,
without needing a running Keycloak. This is the same "wired means it does the thing,
unwired means it visibly doesn't" shape ADR-041 used for the approver list itself, applied
one layer up.

**3. No `principals` table.** `PLAN.md` §7 sketches `principals(id PK, oidc_sub UNIQUE,
display_name, email, created_at)`, but nothing before this ticket built it — spec 07 §2.1
already noted `agents`/`mandates` don't exist as tables either, only as pure Pydantic
models, for the same reason: nothing in the ticket sequence reads from them. `principal_id`
is derived as `kc:<sub>` directly from the verified ID token at login time and stored only
in the session — matching how every other `principal_id` in the codebase is already a
caller-supplied string (spec 01 line 73, `tests/fixtures/tokens.py`'s `"kc:9f2c1e40-..."`).
Confirmed against `PLAN.md` §6 and §8 before writing any code (per the handoff note this
ticket started from): §8's sketch of `POST /v1/tasks/{id}/approve` is a *different*,
never-built endpoint (no `/v1/tasks` routes exist anywhere in the codebase, grepped) — it
does not contradict treating "task approval" as escalation approval, it just confirms the
plan's `tasks` schema was aspirational in the same way `agents`/`mandates` was.

**4. Revocation's `revoked_by` stopgap is deliberately untouched.** `revocations_api.py`
also reuses `settings.approvers` (ADR-041) with the caller naming who revoked in the
request body — the same shape T-043 just replaced for escalations. It stays as-is: T-043's
accept criterion is "task approval requires a valid session," and grepping the codebase
found exactly one human-approval surface that title could mean (escalation approve/deny).
Widening the ticket to also gate revocation was not asked for and is not implied by
anything in `PLAN.md` §6 or §8; a future ticket can point at this paragraph.

**Four things found by running Keycloak rather than assuming its behaviour (the habit
`CLAUDE.md` names):**

- The testcontainers Keycloak module (`testcontainers.community.keycloak`) was already
  present in the venv but **not usable** — `from keycloak import KeycloakAdmin` raised
  `ModuleNotFoundError` because `python-keycloak` was never installed. Fixed by adding the
  `testcontainers[keycloak]` extra rather than `python-keycloak` directly, so the version
  testcontainers itself is tested against is the one installed.
- Keycloak 26 marks its own login-flow cookies (`AUTH_SESSION_ID`, `KC_RESTART`) `Secure;
  SameSite=None` **unconditionally** — setting the realm's `sslRequired: none` (needed
  anyway, dev has no TLS terminator) does not change this, measured directly. A real
  browser on `http://localhost` still sends them back — the W3C Secure Contexts spec treats
  loopback as trustworthy, and every major browser implements that exception — so the
  console's actual login flow is unaffected. A bare `httpx` client does not implement that
  exception, which only matters for `tests/integration/test_oidc_login.py`'s test harness
  (worked around there by threading the two cookies through by hand — see that module's
  docstring — not by changing anything `auth.py` does).
- `KeycloakAdmin.create_user` does not honor a caller-supplied `id` — Keycloak always
  server-generates one, confirmed by probing. Only a realm-*import* JSON pins a user's
  `sub` to a known value. `deploy/keycloak/realm-export.json` is therefore how the demo's
  two approvers (`manager`, `cfo`) get deterministic ids that `AGENTIAM_CONTROLPLANE
  _APPROVERS` can name in advance, rather than something built through the Admin API.
- `httpx.ASGITransport` implements `AsyncBaseTransport`, not `BaseTransport` — it cannot be
  mounted into a sync `httpx.Client`, only `httpx.AsyncClient`. `test_oidc_login.py` drives
  one client across both the in-process app and real Keycloak (via `mounts`), so every
  request in that module is awaited, including the ones that hit the real container.

**Consequences:** `ApproveRequest`/`DenyRequest` no longer accept an `approver` field —
this is a breaking change to T-037's API contract, not an addition; every caller
(`tests/integration/test_escalations_api.py`, the console's JS) was updated in the same
commit. `docker-compose.yml` gains a `keycloak` service (`start-dev --import-realm`,
healthcheck against its management port), matching ROADMAP §5e's "export the realm to JSON
as soon as it works." `tests/integration/test_oidc_login.py` is the one place a real
Keycloak container is required for a test to pass; every other escalation test fabricates a
session cookie signed with the same secret the app would use, which is enough to prove the
escalation contract without paying for a container per test.

## ADR-047 — T-049's observability wiring: metrics straight to Prometheus, traces through the collector, and where the decision span actually opens

**Date:** 2026-08-18
**Status:** accepted
**Affects:** `agentiam_pep.{emitter,pipeline,app,config,tracing}`, `agentiam_controlplane.{metrics_api,db.decision_metrics,app}`, both packages' `pyproject.toml`, `docker-compose.observability.yml`, `deploy/{otel,prometheus,tempo,grafana}/`, `PLAN.md` §1197

**Context:** `PLAN.md` line 1197 (T-049, already reduced in scope) requires two Grafana
dashboards — Decisions (rate, outcome mix, reason codes) and Budgets (per-mandate spend,
lease utilization) — committed as JSON, plus traces visible in Tempo with decision spans
linked to upstream calls. `PLAN.md` §4.2 already settles the shape at the architecture
level: "OpenTelemetry Python SDK → OTEL Collector → Tempo (traces), Prometheus (metrics),
Loki (logs), Grafana (dashboards). All OSS, all in `docker-compose.observability.yml`." Three
things that sentence leaves open were resolved here.

**1. Metrics go straight from each app to Prometheus; only traces cross the collector.**
`agentiam_pep.app` has exposed a `prometheus_client` `/metrics` since T-018. Rather than
build a second, OTLP-metrics path through the collector for the control plane to match, T-049
adds `agentiam_controlplane.metrics_api` in the same idiom — a fresh `CollectorRegistry` per
scrape, Prometheus polling `/metrics` directly. The collector's job here is traces only. This
is a narrower reading of §4.2's diagram than "everything flows through the collector," and
the reason is concrete: nothing in this codebase uses the OTEL *metrics* SDK, `decisions_api`
and `budgets_api` already compute exactly the numbers a dashboard needs
(`db/decisions.py`, `db/budget_dashboard.py`), and routing already-Prometheus-shaped data
through OTLP-then-back-to-Prometheus would be a translation with no reader on either end who
needed it in a different shape. `Loki` (logs) is not stood up at all — no ticket names a log
pipeline, T-049's own accept criterion never mentions logs, and standing up log shipping with
nothing yet emitting structured logs to ship would be infrastructure for a demo beat that
does not exist. Resumption trigger, if wanted later: a ticket that actually needs to search
logs across services, which none of T-045…T-050 do (`PLAN.md` §21 pattern).

**2. Money crosses from `Decimal` to `float` at exactly one place: `metrics_api.metrics()`.**
Rule 4 ("money is `Decimal`, never `float`, not once") governs the ledger and every
computation over it; `db/budget_dashboard.py`'s `build_dashboard()` is untouched and still
returns `Decimal`. `prometheus_client.Gauge.set()` only accepts `float`, and a Grafana gauge
is a display a human reads, never a value fed back into a decision — the invariant checker
and the ledger never read `/metrics`. The conversion is the exposition boundary, the same
kind of boundary NFR-5/TM-13 already draw around `arg_digest` (real values stop at the
control plane; only a hash crosses further). No new caveat or budget-arithmetic code touches
`float` anywhere.

**3. The decision span opens in `agentiam_pep.app.proxy()`, not inside
`Pipeline.authorize()`, and this is the fix for a real gap, not a stylistic choice.**
Checked against the running system before writing anything: `DecisionEmitter.decision_span`
has existed since T-022, is unit-tested in isolation, and is **never called from production
code** — grepped the whole tree. That means `authorize()`'s first line,
`current_trace_id()`, has never had a real span to read outside its own test file; every
`DecisionRecord.trace_id` in every environment that has ever run this code falls back to
`str(decision_id)`. T-049 closes that by having `Pipeline.request_span()` open the span
*before* `authorize()` runs (a new public method, delegating to
`emitter.decision_span()` with the scope filled in after `authorize()` returns, since scope
is not known until extraction has run inside it) and keeping it open across the upstream
`httpx` call, wrapped in its own child span via the new `Pipeline.child_span()`. This is
also the literal fix for T-049's "decision spans linked to upstream calls": before this
ticket there was no ambient span for an upstream call to nest inside even if one had been
opened. `decision_span`'s signature gained a default (`scope: str = ""`) to support opening
before scope is known; existing callers and existing tests
(`test_pep_emitter.py::TestTracing`) are unaffected — confirmed by running them, not assumed.

**4. `configure_tracing` is separate from `decision_span`/`request_span`/`child_span`, and
guards against a real footgun.** `agentiam_pep.tracing.configure_tracing` installs a real
`opentelemetry-sdk` `TracerProvider` + OTLP/HTTP exporter, but only when
`AGENTIAM_PEP_OTEL_EXPORTER_ENDPOINT` is set — unset in every unit test, every benchmark, and
every deployment that has not opted in, so `emitter.py`'s measured 5.58 µs "no SDK attached"
figure stays exactly what it was measured to be. It also checks
`isinstance(trace.get_tracer_provider(), TracerProvider)` before calling
`set_tracer_provider` again: OTEL's API only honours the *first* call in a process and
otherwise just warns, and `create_app()` runs once per test that builds an app — dozens of
times in one `pytest` process. Without the guard, every app built after the first in a
tracing-enabled test run would log that warning. `tests/unit/test_pep_tracing.py` resets
`opentelemetry.trace`'s two module-level globals (`_TRACER_PROVIDER`,
`_TRACER_PROVIDER_SET_ONCE`) around every test in that file rather than letting a real
provider leak into the shared test process — `opentelemetry-python`'s own test suite resets
the same two globals the same way, so this is the supported pattern, not a private hack.

**Consequences:** Two new dependencies each, both floor-pinned to match what is already
installed: `agentiam-pep` gains `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http`;
`agentiam-controlplane` gains `prometheus-client` (same version floor PEP already pins).
`docker-compose.observability.yml` is deliberately separate from `docker-compose.yml` —
neither `agentiam-controlplane` nor `agentiam-pep` runs as a container yet (no service exists
for either in the main compose file), so Prometheus's scrape targets in
`deploy/prometheus/prometheus.yml` point at `host.docker.internal:8000`/`:8010` — placeholder
ports, since no ticket has fixed a dev-run port for either app; noted in that file rather than
presented as an established convention, and expected to be settled for good by T-057's demo
script. No Testcontainers image exists for "the whole observability stack," so nothing here
is exercised by an integration test the way Postgres/Keycloak are — `tests/unit/
test_observability_config.py` checks that every config file parses and says what the accept
criterion requires; bringing the stack up with `docker compose -f
docker-compose.observability.yml up -d --wait` and confirming traces actually land in Tempo
remains a manual check, same footing as T-057's eventual demo rehearsal.

---

## ADR-048 — T-051's red-team suite: which attacks, and why two files

**Date:** 2026-08-18
**Status:** accepted
**Affects:** `tests/security/test_redteam_suite.py`, `tests/integration/test_redteam_suite.py`,
`PLAN.md` §12, `ROADMAP.md` line 288, `threat-model.md` §6

**Context:** `PLAN.md` §12 catalogues 33 attacks; T-051's own line (`PLAN.md` line 1207-1208)
reduces this to "15–20 attacks" and names five category ranges. `ROADMAP.md` line 288 states
the same reduction more precisely: `A-01…A-09, A-10…A-13, A-17…A-18, A-23…A-26, A-28…A-30`
**plus** `TM-19…TM-22` from `threat-model.md` §6. Counted literally, that is 22 attacks, not
15–20 — the prose figure and the explicit range disagree.

**Decision 1 — the explicit range is authoritative, not the rough count.** Consistent with
this project's own standing habit (`CLAUDE.md`: "check the claim against the running
system"), a specific, named list is more trustworthy than an approximate summary written
alongside it. This also means **A-06 is in scope** (it falls inside `A-01…A-09`), even
though a prior session's handoff notes (`.claude/current_work.md`, since superseded)
asserted it was excluded — that assertion did not survive checking `ROADMAP.md`'s literal
text. A-06 is tested and reported as **accepted risk** (bearer replay succeeds by design,
`TM-01`), not as a failure to mitigate; PLAN.md §12 itself documents it as such.
`TM-19`/`TM-20` are the two coverage gaps `threat-model.md` §6 names as still needing a
test (`TM-21`, `TM-22`'s reaper half, and `TM-24` are already closed by existing tests, so
"plus TM-19…TM-22" adds only two genuinely new tests, not four).

**Decision 2 — two files, split by whether a real Postgres/Redis is needed, not one.**
`tests/security/` has no `conftest.py`; its two existing files (`test_datalog_labels.py`,
`test_parameter_pollution.py`, both T-011/T-020) are unit-level only. `tests/integration/
conftest.py`'s fixtures (`postgres_url`, `migrated_engine`, `redis_url`, `session`) are
scoped to their own directory by pytest's conftest discovery rules and are not reachable
from `tests/security/` without duplicating them. Rather than invent a second fixture file
or reach across directories, `A-17` (20-sibling swarm), `A-18` (reserve-then-abandon TTL
reclaim), `A-29` (revocation pull backstop) and `A-30` (audit tamper detection) — the four
named attacks that need a real database or Redis — live in `tests/integration/
test_redteam_suite.py`, marked `[pytest.mark.integration, pytest.mark.security]` so
`.\make.ps1 test-integration` picks them up and `.\make.ps1 check` does not. Every other
named attack, plus `TM-19`/`TM-20`, is unit-level and lives in `tests/security/
test_redteam_suite.py`.

**A finding worth recording alongside this, not a decision:** three tests were written
wrong on the first pass, all from the same mistaken assumption — that `VerifiedToken.scopes`
reflects a chain's *effective*, attenuation-narrowed authority. It does not; `verify()`
reads `scopes` only from the authority block's own `scope(...)` facts (spec 09 §4), so it
is identical for a root token and every one of its narrowed descendants. A truncation probe
(A-02/A-03's test) and two `decide()`-level scenarios (A-11, A-12) all asserted against
`.scopes` directly and were wrong until corrected to pass the caveats explicitly to
`decide()` (as a real PEP does, reading them back from block content) or to fold them via
`effective_bound()`. Caught by running the suite rather than by review — `.\make.ps1 check`
would not have caught it, since the tests were internally consistent, just asserting the
wrong thing. Worth remembering before writing another test that reasons about a chain's
narrowed authority from a bare `VerifiedToken`.

**Consequences:** 32 unit tests (`tests/security/test_redteam_suite.py`) plus 4 integration
tests (`tests/integration/test_redteam_suite.py`), 36 total, covering 22 named attacks (one
class, `TestA02And03StructuralTampering`, covers two related attacks together, and one
class, `TestA13DepthLimitBypassViaReMinting`, covers A-13's mint-then-verify shape in one
test after an earlier wrong split was corrected) plus `TM-19` and `TM-20`. The remaining 11
attacks in `PLAN.md` §12's full 33 (`A-14…A-16`, `A-19…A-22`, `A-27`, `A-31…A-33`) are
out of T-051's named scope and stay deferred per `PLAN.md` §21 — most already have design-level
coverage in `threat-model.md` even where no dedicated red-team test exists (`A-14`/`A-15` via
`tests/unit/test_escalation.py`, `A-27` explicitly accepted risk per `TM-11`).

---

## ADR-049 — Settlement reaches the ledger: a queue, unbounded retries, and settle-before-release

**Date:** 2026-08-18
**Status:** accepted
**Affects:** `agentiam_pep.settlement` (new), `agentiam_pep.pool`, `agentiam_pep.pipeline`,
`agentiam_controlplane.db.settlement_sink` (new), spec 04 §4.3/§4.4, T-014, T-021, T-052

**Context:** T-052's CH-10 asked where the money went and got an answer nobody expected.
`Pipeline.settle()` called `LeasePool.commit()` — which is `agentiam_pep.lease.commit`,
pure and in-memory — and discarded the `CommitOutcome` it returned. That object's own
docstring says it is *"for the caller to enqueue as `LEDGER_COMMIT`"*. Grepping the whole
tree for `ledger_commit` found the function, its unit tests, its race tests, and **no
production caller at all**, from T-014 until now.

So `budgets.committed` never moved. `RELEASE` returns `granted - settled` and
`leases.settled` is written only by `LEDGER_COMMIT`, so a PEP that spent most of its lease
handed the **whole grant** back on shutdown and the same budget became spendable twice.
Measured in CH-10 before the fix: 992 requests spent 4,960 and the ledger recorded
`committed = 0`; a single instance spending 300 of a 500 lease returned all 500 to the pool.

**The invariant checker could not see any of it**, and that is the part worth keeping.
It compares `committed` against the sum of settled reservations (0 == 0) and `leased`
against the outstanding total of active leases — both held, because the books were
internally consistent. They were consistent about a number that had stopped describing
reality. A checker over one system's own records is structurally unable to catch that
class of failure, which is exactly why chaos scenarios exist alongside it.

**Decision:**

1. **A queue, not an await.** `settle()` runs on the request path and `LEDGER_COMMIT` is a
   locking database round trip; awaiting it there would put the ledger back in the
   tool-call critical path, which is the one thing `pool.py` exists to prevent.
   `SettlementQueue.enqueue()` is synchronous, appends to a bounded deque and returns.

2. **Retries are unbounded**, unlike `DecisionEmitter`'s. `LEDGER_COMMIT` is idempotent on
   `reservation_id` (G4, spec 04 §10), so a replay applies nothing and a retry can never
   double-count. There is therefore no reason to give up while the ledger might return.
   The sink resolves the only permanent failure — a lease that is no longer active — itself,
   by recording a reconciliation anomaly and reporting *declined* rather than raising.
   This is deliberately the opposite of the emitter's `max_retries` behaviour, which cannot
   tell a poison batch from an unreachable sink (see `STATUS.md` gap 20).

3. **`enqueue()` never raises**, where `emit()` denies. `emit()` runs before the request is
   forwarded, so refusing is meaningful; `settle()` runs after the tool call has already
   happened, so there is nothing left to refuse and raising would turn a bookkeeping
   backlog into a 500 for work that succeeded. A dropped settlement is counted and logged
   at `error`.

4. **Settle before every release — `LeasePool._release`, via a `before_release` hook.**
   This was found *after* the queue shipped, by re-running CH-10: a top-up replaces the held
   lease and `RELEASE`s the old one, and every settlement still queued against that lease
   was then rejected under spec 04 §11 (G3, TM-21). **6,678 of 6,992 settlements declined**,
   `committed` at 3,330 against 51,660 spent — the same double-spend arriving by a
   completely different route. The hook is awaited on both release paths, top-up and
   shutdown, because both retire a lease that may still owe the ledger something.

5. **`aclose()` drains rather than flushes once.** A flush moves at most `batch_max`; under
   load CH-10 measured thousands pending when traffic stopped. Closing on one batch would
   discard the rest, immediately before the `RELEASE` that the drain exists to precede.

**Cost, stated:** settlement throughput is now a real limit. Every `LEDGER_COMMIT` takes
`FOR UPDATE` on the same pool row, so instances sharing a mandate serialize against each
other, and because a release drains first, a backlog larger than a lease's worth of spending
stalls the top-up behind it — CH-10 at `concurrency=4, pace=5 ms` refused 7,053 of 21,006
requests, all `LEASE_UNAVAILABLE`, failing closed correctly the whole time. Batching several
reservations into one transaction is the fix and belongs with T-053, where the number can be
measured rather than guessed. CH-10 runs at a paced load so that it measures restarts.

**Consequences:** `budgets.committed` tracks real spend, `RELEASE` returns only the unspent
remainder, and the `committed == Σ settled reservations` invariant is a claim about
something for the first time. Seven integration tests in
`tests/integration/test_settlement.py`, one new e2e assertion in the thin slice, and CH-10's
two scenarios cover it. The e2e slice and `tests/chaos/pepstack.py` — the project's two
reference assemblies — both wire it; there is no other composition root yet.

---

## ADR-050 — T-052's chaos suite: an in-process fault proxy instead of toxiproxy, and a pinned container port

**Date:** 2026-08-18
**Status:** accepted
**Affects:** `tests/chaos/`, `scripts/generate_chaos_results.py`, `PLAN.md` §13.2, T-052

**Context:** `PLAN.md` §13.2 names toxiproxy for CH-4 and says nothing about how a stopped
Postgres is meant to come back for CH-1. Both gaps had to be closed before any scenario
could be written, and both were closed by probing rather than by choosing.

**Decision 1 — an in-process `asyncio` fault proxy, not toxiproxy.** The community
`testcontainers` modules were enumerated at the pinned version and there is no toxiproxy
module, so it would mean a bare `DockerContainer` plus an HTTP control client — a new
dependency against Rule 7 — and one more container behaving differently on Windows and
Linux CI. Sixty lines this repo owns give a cut that lands on a known byte boundary.

*Cost:* it severs a TCP path, not a network. It cannot drop, reorder or corrupt individual
packets, so CH-6 (packet loss) could not be built on it. CH-6 is deferred and CH-4 does not
need it.

Two things about it were learned by measurement, not design. **The black hole must freeze
established connections rather than close them**: the first draft closed them, SQLAlchemy's
pool handed back its dropped connection, asyncpg raised in 1 ms, and
`connections_blackholed` was **0** — the mode was inert and the test would have passed
without exercising a partition. And **`heal()` must drop the connections accepted during
the black hole**, because they were never joined to an upstream; without that a top-up
started during CH-4's partition never returned, `LeasePool`'s single-flight flag stayed set,
and the PEP could not top up again after the network came back.

**Decision 2 — the container's host port is pinned.** Measured: `testcontainers` publishes
on a random host port and a `stop()`/`start()` pair reassigns it — one probe went `:54423`
→ `:54429`. CH-1 asserts that recovery is clean, so against a moving port the PEP's DSN is
dead forever and the recovery half of the scenario asserts nothing. `with_bind_ports` pins
it; a second probe confirmed the same URL reconnects two attempts after the restart.

**Decision 3 — the sidecar records three outcomes, not two.** A sweep either held, found
violations, or could not run at all. CH-1 stops Postgres, so for thirty seconds the checker
cannot read the rows it is checking; folding "unreachable" into "holds" would report a green
run for a database that was not there. `unavailable` is counted and reported separately, and
every scenario ends with a sweep taken after recovery.

**A trap worth recording, found in CH-4's teardown.** `asyncio.wait_for` does not bound an
operation blocked on a partitioned socket. It cancels the coroutine, the cancellation lands
inside SQLAlchemy's greenlet bridge while asyncpg is blocked, and the driver's own cleanup —
rollback, then close — needs that same dead socket. A five-second bound around
`LeasePool.aclose()` was still stuck five minutes later. Bounding such a step means starting
it as a task and `asyncio.wait`ing without cancelling; healing the fault is what releases it.
For the same reason `AsyncEngine.dispose(close=False)` is used in chaos teardown, and
`FaultProxy.aclose()` drops connections *before* closing the server, since Python 3.12's
`Server.wait_closed()` waits for every live handler.

**Consequences:** five scenarios (CH-1, CH-3, CH-4, CH-8, CH-10) under `tests/chaos/`,
marked `chaos` only so they stay out of `make test` and `make test-integration` and run
nightly as `PLAN.md` §13 intends. Each emits a JSON result under `docs/benchmarks/chaos/`,
and `scripts/generate_chaos_results.py` regenerates `docs/benchmarks/chaos-results.md` from
those with a `--check` mode for CI, so the committed table cannot drift from the runs. The
seven deferred scenarios are listed in that table as *not run* rather than omitted.

---

## ADR-051 — The audit emitter retries an outage forever, and only the sink may call a failure permanent

**Date:** 2026-08-18
**Status:** accepted
**Affects:** `agentiam_pep.emitter`, `agentiam_controlplane.db.audit_sink`,
`agentiam_core.errors`, T-022, ADR-026, T-052 (`STATUS.md` gap 20)

**Context:** ADR-026 says a system that cannot record what it authorized must not authorize,
and implements it as deny-on-full back-pressure. That argument holds only if a failing sink
actually drives the buffer to capacity.

It did not. `_write_batch_locked` gave a batch `max_retries` attempts and then **discarded
it**, a path written for a *poison* batch — one record the sink will never accept. A stopped
database is indistinguishable from a poison batch at that layer, so T-052's CH-1 measured
records being dropped roughly every `(max_retries + 1) x flush_interval_s` throughout a
thirty-second outage. The queue never filled, back-pressure never engaged, and the PEP kept
authorizing requests it could no longer record — the precise outcome ADR-026 exists to
prevent, produced by the mechanism meant to serve it.

**Decision:**

1. **Transient failures retry without limit.** `capacity` is what bounds them: the buffer
   fills, `DENY` refuses new requests, and the chain ADR-026 describes actually runs. This
   is the same reasoning ADR-049 applies to settlement, arrived at from the opposite
   direction — there the retry was already unbounded and the question was whether it was
   safe; here it was bounded and the question was what that cost.

2. **Only `SinkRejectedRecord` drops a batch**, on its first occurrence, counted in
   `lost_records` and logged at `error`. Retrying forever would otherwise let one bad row
   fill the buffer and deny every request: fail-closed, but a total outage caused by a
   single record.

3. **The sink classifies, because only the sink can.** `LedgerAuditSink` maps
   `DataError` / `IntegrityError` / `ProgrammingError` — the statement is wrong for this
   content, and will be wrong forever — onto `SinkRejectedRecord`, and lets everything else
   propagate unchanged, `OperationalError` and `InterfaceError` above all. The emitter sees
   an exception and nothing else; it has no basis for the judgement.

4. **`SinkRejectedRecord` lives in `agentiam-core`.** Both sides must name it, and neither
   `agentiam-pep` nor `agentiam-controlplane` imports the other — the sinks are structural
   `Protocol`s precisely to keep that true. Core is the only place both already depend on,
   and an exception class carries no I/O, so the purity rule is untouched.

5. **`EmitterSettings.max_retries` is removed, not defaulted.** It now bounds nothing;
   keeping it would invite someone to set it and expect it to matter.

**Cost, stated:** a sink that fails transiently forever now ends in total denial rather than
in silent loss. That is the correct direction for an audit path in a system whose whole
claim is provable authorization — but it is a real availability change, and an operator
whose database is down long enough will see the PEP refuse everything rather than serve
unrecorded traffic. `capacity` is the dial.

**Consequences:** CH-1's audit scenario now asserts the strong property — every record
written during a thirty-second outage reaches the chain afterwards — where it previously
asserted only that loss was *counted*. Two new integration tests pin the sink's
classification in both directions, and the emitter's unit tests were rewritten around the
new contract. `STATUS.md` gap 20 closes.

---

## ADR-052 — T-053's load harness: `py-spy`, three tiers, and reporting a range instead of a number

**Date:** 2026-08-18
**Status:** accepted
**Affects:** `scripts/run_load_test.py`, `scripts/serve_pep.py`, `scripts/serve_tools.py`,
`tests/perf/driver.py`, `scripts/generate_benchmark_results.py`, NFR-1, NFR-2, T-053

**Context:** T-053 asks for Locust profiles at 100 and 500 RPS, NFR-1 and NFR-2 reported
separately, a per-step latency breakdown, and a committed flame graph. Four decisions were
forced along the way, each by a measurement rather than a preference.

**Decision 1 — a purpose-built driver rather than Locust.** `PLAN.md` names Locust, and the
requirement underneath it is `PLAN.md` §13.1: *"coordinated-omission-aware load generation"*.
Locust measures from request start by default, which is precisely the thing §13.1 forbids,
so using it would have meant configuring around its default anyway. `tests/perf/driver.py`
is ~150 lines, records latency from the **scheduled** send time, and reports three series —
`service_ms`, `scheduled_ms` and `generator_lag_ms` — so a reader can see whether a run
measured the server or the harness. Cost: no Locust web UI and no distributed mode, neither
of which T-053 needs. This is a deviation from the plan and is the reason for this ADR.

**Decision 2 — `py-spy` as a new dev dependency (Rule 7).** A flame graph needs a sampling
profiler, and `cProfile` cannot attach to a running server. `py-spy` samples an existing
process without modifying it, so the profile is taken from the *same* server under the
*same* load rather than from a special profiling build. Two things had to be learned first,
neither documented anywhere obvious:

* `py-spy record -- <command>` fails on this host with *"Failed to find python version from
  target process"*. Attaching to an already-running interpreter by PID works — 222 samples,
  0 errors in a probe — so the server is started first and sampled second, which is also the
  only ordering that profiles it under load rather than during startup.
* `python -m py_spy` does not exist. The wheel ships a Rust binary and no importable module,
  so the profiler is located in the interpreter's `Scripts`/`bin` directory.
* `--subprocesses` is required. The virtualenv's `python.exe` is a launcher, so `Popen.pid`
  is the shim rather than the interpreter, and py-spy reports the same "failed to find
  python version" error against it.

**Decision 3 — three tiers, measured at every rate.** "Proxy overhead" as a single
subtraction conflates two unrelated costs: the second TCP hop a proxy necessarily adds, and
the authorization work AgentIAM does. So every rate is measured three times — the stub
upstream alone, the same request through the PEP with **no pipeline attached** (T-018
transport mode, which the codebase already supported), and through the enforcing PEP.
(2)−(1) is the hop; (3)−(2) is enforcement, and only the second is about this project.

The first draft measured the tiers once at the top rate and the profiles at their own rates,
which produced *negative* overheads: the baseline was saturated and the profile was not.

**Decision 4 — report a range, not a figure.** §13.1 asks for at least three runs with the
variance reported. Doing so is what turned the headline result from a claim into a caveat:
at 100 RPS the enforcement p99 ranged **1.75 ms to 74.7 ms across three runs**, straddling
NFR-2's 8 ms budget by a factor of ten in each direction. One run would have supported
either conclusion. `performance.md` therefore quotes the range and says plainly that the
p99 cannot be established on this host.

**Cost, stated:** **NFR-2 is not demonstrated.** The 500 RPS profile cannot be offered here
at all — at that rate the stub upstream *alone*, with no PEP in the path, achieved 138 RPS
at a p50 of 335 ms — and the 100 RPS p99 is too noisy to assert. The generator, three
uvicorn processes and Postgres share one Windows machine. Establishing NFR-2 needs the
generator off-box, which is an infrastructure task rather than a code one.

What *is* established: the per-step breakdown (PB-2), NFR-1 against the real Cedar engine,
and enforcement p50 of about 2 ms at 100 RPS. Those are reported as measured and the rest
is reported as not yet measured, which is what `PLAN.md` T-053 asks for — *"Report the
numbers you actually get. A truthful 6 ms with a breakdown beats a claimed 1 ms that a
judge can poke a hole in."*

---

## ADR-053 — Settlements batch per lease, and the single-item path becomes a batch of one

**Date:** 2026-08-18
**Status:** accepted
**Affects:** `agentiam_controlplane.db.ledger`, `agentiam_controlplane.db.settlement_sink`,
`agentiam_pep.settlement`, spec 04 §4.4, T-014, T-052, T-053; closes the item ADR-049 parked

**Context:** ADR-049 wired settlement to `LEDGER_COMMIT` and stated its cost plainly: every
commit takes `FOR UPDATE` on the lease row and then on the **shared** budget row, so one
settlement per transaction serialises every PEP leasing from that mandate against every
other. T-052's CH-10 measured the consequence at `concurrency=4, pace=5 ms`: **7,053 of
21,006 requests refused (33.6%)**, all `LEASE_UNAVAILABLE`. The mechanism is indirect —
`LeasePool._release` drains the settlement queue before retiring a lease (ADR-049 point 4),
so a backlog larger than a lease's worth of spending stalls the top-up waiting behind it,
and the PEP fails closed while it waits. ADR-049 deferred the fix to T-053, where the
number could be measured rather than guessed.

**Decision:**

1. **`ledger_commit_batch` settles several reservations against one lease in one
   transaction.** One pair of lock acquisitions for the batch instead of one per item. It
   does not shorten the lock in absolute terms; it removes the per-transaction overhead and
   the N round trips between them.

2. **Every guard keeps its per-item meaning.** G4 dedups each `reservation_id` individually,
   G2 clamps each amount, G3 refuses the whole batch if the lease has left `active` and
   records one reconciliation anomaly per item, so a batch loses none of the divergence
   detail a sequence of single commits would have written.

3. **The clamp is cumulative.** `outstanding` shrinks as items apply within the batch, so
   each is clamped against what its predecessors left rather than against the value read at
   the top. Clamping every item against the opening figure would let a batch drive `leased`
   negative — precisely what G2 exists to prevent — and no single-item test could catch it.
   `test_a_batch_clamps_cumulatively_and_cannot_overdraw_the_lease` covers it.

4. **`ledger_commit` is now a batch of one.** Not a convenience wrapper for its own sake:
   it makes `ledger_commit_batch` the only implementation, so the eight existing race,
   idempotency and TM-21 tests written against the single-item function are also tests of
   the batched one. They passed unchanged, which is the evidence that the semantics did not
   move.

5. **The queue batches the longest *consecutive* run sharing a lease**, never a scan-and-
   group. Grouping would reorder settlements, and order within a lease is what makes the
   cumulative clamp meaningful. In practice a PEP holds one lease per dimension, so the run
   is usually the whole queue — and when a top-up has just swapped the lease, the boundary
   falls exactly there.

6. **`SettlementSink.commit` now takes a sequence and returns one verdict per item.** The
   control plane still imports nothing from the PEP: the batch element type is declared as
   a local structural `Protocol` in `settlement_sink.py`, matching how `RecordSink` and
   `EscalationSink` already keep the two packages apart.

**A defect this introduced and the existing suite caught immediately:** the first version
deduped only against `reservation_id`s already in the database, not against repeats *within*
the batch. A replayed id then reached the primary key, the insert raised, and the whole
transaction rolled back — so a batch containing one accidental duplicate silently applied
**nothing**. `test_a_replayed_settlement_applies_once` went red on the first run, because
enqueueing the same outcome three times now lands them in one batch rather than three
transactions. Fixed by adding each id to the seen set before its insert.

**Measured, at the same load that produced the problem:** refusals fell from 7,053 of
21,006 (33.6%) to **22 of 1,083 (2.0%)**, a 17x reduction in rate. At CH-10's committed
paced load the settlement backlog when traffic stopped fell from 442 to 10. The residual
refusals are the *other* cause CH-10 documented — a 500-unit lease leaves 25 payments of
headroom below the low-water mark, and four workers can spend that before a top-up's
`ACQUIRE` lands. That is fixed-lease-sizing lag and belongs to T-015 (deferred), not here.

**Cost, stated:** a batch is all-or-nothing against transport failure — if the ledger
becomes unreachable mid-batch the whole batch is retried, not the unapplied remainder. That
is safe because G4 makes a replay apply only what had not already applied, and it is
cheaper than tracking per-item state across retries. A very large `batch_max` would also
hold the shared budget row's lock for longer in one go; the default of 64 is unchanged from
when settlements were applied one at a time, and nothing has measured a better value.

---

## ADR-054 — T-054's log secret-scanner runs at two layers, and hashed digests replace natural-language statements

**Date:** 2026-08-18
**Status:** accepted
**Affects:** `tests/security/test_secret_scanning.py` (new), `packages/agentiam-
controlplane/src/agentiam_controlplane/nl_compiler/compiler.py`, `pyproject.toml`
`[tool.bandit]`, `.gitleaks.toml`, `.trivyignore`, `.github/workflows/ci.yml`,
`Makefile`, `scripts/generate_sbom.py`, `docs/evidence/security-scan.md`, `docs/
evidence/sbom.json`; closes T-054.

**Context:** `PLAN.md` line 1216 fixes T-054's acceptance criteria in one sentence —
bandit, pip-audit, trivy, gitleaks clean or waived in CI, an SBOM, and *"secret-
scanning test asserts no token, key, or PII in any log line at any log level."*
Wiring the scanners is mechanical. The test is not: no single obvious mechanism
covers every log line at every level, and the wrong mechanism reports "scanned"
when nothing was actually looked at.

Three shapes were on the table before writing:

1. **Runtime capture only.** Attach a global logging handler, run the whole test
   suite, and assert nothing matches the forbidden regexes. Would catch content but
   only for log sites some test happens to drive — a code path the suite does not
   exercise is invisible.
2. **Static AST scan only.** Enumerate every `logger.<level>(...)` call site and
   refuse forbidden variable names. Would catch shape but not content: a `%s` on a
   safely-named `msg` variable that happens to be an exception's `.args[0]`
   containing a URL with credentials would pass.
3. **Grep the source tree.** Cheapest and worst — matches on strings the code never
   actually formats, no way to prove reachability.

**Decision 1 — both §1 and §2, deliberately.** `tests/security/test_secret_scanning.
py` does an AST walk over every `.py` under `packages/` and refuses positional
arguments whose variable names are in `FORBIDDEN_ARG_NAMES` (tokens, keys, session
secrets, API keys, `nl_statement`, `prompt`, `body_bytes`, extractor `args`,
tool-call `arguments`, ...). It also runs a directed `caplog` capture over the log
sites the AST scan already accepts, and regex-scans the emitted records at every
level for content — PEM headers, biscuit-shaped base64url (`{300,}` chars), 64-hex-
char key material, e-mail addresses, JWT-shaped strings, Gemini `AIza...` and Groq
`gsk_...` API-key shapes. Each layer is proven load-bearing by a detector self-test
that plants a known-bad site and asserts the scanner fires, and by a companion
that plants a known-safe site and asserts it does not — the same pattern
`test_core_purity.py` uses for the I/O-free rule. `.env.example` gets its own
deterministic guard (`test_env_example_carries_only_placeholders`) so a real
value written to the tracked file fails before pre-commit rather than at review.

**Decision 2 — bandit waivers are the ruff-`S`-rule twins, no new logical class.**
`pyproject.toml` `[tool.bandit]` skips B101 (asserts under `-O`), B105 and B106
(hardcoded-password heuristics on the `ReasonCode` enum and the test-container
Postgres password). Every skip corresponds to an existing `# noqa: S101/S105/S106`
in the codebase, and the config header names each one — dropping either waiver is a
coordinated change, not a silent one. Inline `# nosec Bxxx` covers the four B603
subprocess calls, B310 `urlopen` on a fixed URL, and one B404 subprocess import in
`scripts/run_load_test.py` — every one has the same shape as its ruff twin: fixed
argv, no shell, no caller-controlled scheme. `docs/evidence/security-scan.md`
enumerates all eight `# nosec` sites with rationale; adding a ninth means adding a
line to that document.

**Decision 3 — SBOM produced by `cyclonedx-py --output-reproducible`, not by
`pip-audit --format=cyclonedx-json`.** The first-cut pipeline used `pip-audit`
because it was already in the CI job for the vuln scan, but its serializer emits
random `bom-ref` values on every invocation. `docs/evidence/sbom.json` needs the
committed-file-plus-`--check` pattern the chaos and performance evidence already
use, and a serializer whose output varies run-to-run makes that pattern report
false positives forever. `cyclonedx-py environment --output-reproducible` is
deterministic by construction; `--sv 1.5` pins the schema; `sort_keys=True` on top
of that gives a diff meaningful under `jq`. Cost: 136 components including the dev
dependencies (bandit, pip-audit, cyclonedx-bom, testcontainers) that never ship to
production. Accepted because the SBOM describes *the environment tests run in*,
not a production image — production packaging is T-056, which will produce a
second SBOM against the image contents when it lands.

**The finding this ticket delivered by measurement:** on the AST scan's first
production run, `nl_compiler/compiler.py:174` came back positive:

```python
logger.info("Compiling NL statement to Cedar: %s", nl_statement)
```

The operator's own console types the `nl_statement`; the beat-5 policy prompt in
`docs/DEMO.md` explicitly names an individual (*"Only alice@example.com approves
>5000 BDT"*) — an INFO log at that shape leaks PII by design. `threat-model.md`
does not carry this as a threat, and `PLAN.md` §12's 33 adversarial attacks do not
either, because there is no attacker: the leak is between a legitimate user and
their own logs. Fixed in the same ticket, because the test that surfaced it is
also the test that must not silently pass:

```python
logger.info(
    "compiling NL statement (sha256[:16]=%s, length=%d)",
    _statement_digest(nl_statement),
    len(nl_statement),
)
```

Same shape as spec 10 §7's `arg_digest`, and for the same reason: a correlation
handle across the compile request, its evaluation, and the eventual audit record,
carrying nothing evidentiary about the input. `test_compile_nl_to_policy_does_not_
log_the_statement_verbatim` in `tests/unit/test_nl_compiler.py` pins the
behaviour; the AST scanner refuses any future edit that names `nl_statement` or
`prompt` as a positional log argument.

**Consequences:** every log site in `packages/` is either shape-clean by the AST
scanner or waived with a rationale in the file; nothing under `packages/` currently
requires a waiver. Adding one requires an `ALLOWLIST` entry with a file, line, and
rationale, so a code review sees the choice explicitly. The runtime layer's small
directed scenarios exercise the *kinds* of formatting that could carry secret
content the shape check cannot see (`%r` on an untrusted payload, `exc_info=True`
on a library exception), and additional scenarios are additive rather than
restructuring. Trivy and gitleaks run only in CI — both need binaries CI installs
from action steps rather than uv-installable Python packages, so `make security`
targets what is locally reproducible and the CI `security-scan` job is
authoritative on the full set.

---

## ADR-055 — T-055's evidence pack: HTML over PDF, folding over re-deriving, and
## two gaps found while building it that belong to earlier tickets

**Date:** 2026-08-19
**Status:** accepted
**Affects:** `scripts/generate_evidence_pack.py`, `Makefile`, `make.ps1`,
`.github/workflows/ci.yml`, `docs/benchmarks/performance.md`, `docs/STATUS.md`, T-055

**Context:** `PLAN.md` T-055 asks for "a single PDF/HTML bundle containing architecture
diagrams, benchmark tables, chaos results, red-team results, the drift model card, the
audit-chain verification transcript, and the coverage report." `STATUS.md`'s own scoped
description narrows this to "one command that folds `chaos-results.md`, `performance.md`,
`security-scan.md`, and the SBOM into a single submission artifact." Several decisions had
no single obviously-correct answer.

**1. HTML, not PDF.** `PLAN.md` names both, joined by "/", so either satisfies the letter.
Every PDF library available without a paid service pulls in something this project does not
otherwise need: `weasyprint` needs Cairo/Pango system packages (a real cross-platform
liability on exactly the two hosts, Linux and Windows, this project targets);
`reportlab`/`fpdf2` avoid the native toolchain but are still a new dependency requiring an
ADR under rule 7, for a document a browser can already print to PDF with no code at all.
`scripts/generate_evidence_pack.py` therefore needs nothing beyond the standard library and
its two sibling generator modules — no new entry in `pyproject.toml`.

**2. Folding, not re-deriving.** `chaos-results.md` and `performance.md` are `render()`ed
by importing `generate_chaos_results` / `generate_benchmark_results` directly and calling
their existing functions, rather than re-implementing table rendering a second time against
the same JSON. `security-scan.md` and `threat-model.md` are read and embedded verbatim
(escaped, inside `<pre>`). None of these four can drift from the document they summarize,
because they *are* that document, byte for byte, inside a `<pre>` tag.

The formal invariants table, the PB-1..PB-12 coverage table, and the A-01..A-33 red-team
table have no committed machine-readable source — they summarize prose spread across
`docs/specs/03-attenuation.md`, `PLAN.md` §13.1 and §12. These are hardcoded as literal
Python data, the same way `generate_chaos_results.SCENARIOS` already hardcodes `PLAN.md`
§13.2's twelve scenarios: a transcription, not a derivation, and
`tests/unit/test_generate_evidence_pack.py` checks specific values in it against
independently-known facts (e.g. that INV-5 cites `P-10`, that INV-4 cites no property test
at all since spec 03 §6's own table gives it none, that the three accepted-risk red-team
rows match `threat-model.md` §7's three accepted risks) rather than only checking the data
structure against itself.

**3. No fabrication where `PLAN.md` §14.1 asks for something not actually built.** The
drift model card (T-034/T-035 deferred), a `mutmut` report (`STATUS.md` gap 4, never run),
a live audit-tamper transcript (would need a real database this generator does not assume),
and OSS traction (pre-release, T-061 reduced) each get a section that says so plainly, with
a citation to what *is* measured or proven instead, rather than an empty table or an
invented number. Rule 9's spirit extended past tests: a missing measurement reported as
missing is honest; a missing measurement papered over is not.

**4. A thirteenth section beyond `PLAN.md` §14.1's twelve.** `security-scan.md` folds in
with its own numbered section (6, before the red-team table) even though §14.1's list has
no dedicated "security scanning" line — item 8 is "coverage + mutation-testing report,"
which is a different thing. `security-scan.md`'s own header states plainly that it exists
*because* the evidence pack has to carry it ("The submission's evidence pack (`PLAN.md`
§14) has to carry a security-scan result and an SBOM"), and `STATUS.md`'s narrower T-055
description names it explicitly. Omitting it to keep the section count at exactly twelve
would satisfy the letter of one document and contradict two others.

**5. `sys.path` bootstrap — a real bug, not a defensive guess.** This is the first script
under `scripts/` to import a sibling module (`generate_benchmark_results`,
`generate_chaos_results`) rather than only `agentiam_*` packages. `python
scripts/generate_evidence_pack.py`, run as a plain subprocess, failed with
`ModuleNotFoundError: No module named 'scripts'` on the first real invocation — pytest's own
`pythonpath = ["."]` config is what makes the same import work under the test suite, and
that config has no effect on a bare interpreter invocation. Fixed by inserting the repo root
into `sys.path` before the import, guarded so it is a no-op under pytest.
`TestRunsFromAnyWorkingDirectory` in the test file exercises this as a real subprocess from
an unrelated directory, per this project's standing rule that a guard never seen to fire is
not a guard — the bug was found once by hand and is now pinned so it cannot silently return.

**6. Byte-exact `--check`, because the file is compared across platforms.** `Path.write_text`
and `Path.read_text` translate line endings to the platform default unless told not to —
`write_text` since Python 3.10 accepts `newline="\n"`; `read_text` gained a `newline`
parameter only in Python 3.13, which this project (`>=3.12,<3.13`) does not have, so the
`--check` read goes through `Path.open(..., newline="")` instead. Without both fixes, a
committed file written on Windows (CRLF) would read back as LF under Python's universal-
newline default and compare *equal* to a freshly rendered one — `--check` would pass on a
file whose actual bytes are not what this script produces. Pinned by
`TestLineEndingsAreStableAcrossPlatforms`, which writes a deliberately CRLF copy of the
correct content and asserts `--check` rejects it.

**7. `make.ps1` gains `security`, `sbom` and `evidence` — the first two close a gap T-054
left, not one T-055 introduced.** `ADR-003` states the rule plainly: "the shim is a
convenience wrapper only... a target added to one and not the other is a real, if small,
drift risk." T-054 added `security:` and `sbom:` to the `Makefile` and never mirrored
either into `make.ps1` — confirmed by grep, not assumed. Given this ticket's explicit
brief (both platforms, zero scope for error) and that the fix is small and mechanical, all
three land here rather than leaving two of them as a known gap to trip over later. The one
platform-forced difference: the Makefile's `security` target redirects `uv export` to
`/tmp/agentiam-requirements.txt`, which does not exist on Windows — the shim uses
`$env:TEMP` instead, same file format, same downstream `pip-audit` call. Not verified by
executing PowerShell (none was available on the machine this ticket was built on, and
installing one meant adding a new package repository for a syntax check alone); written
to match every existing pattern already proven correct elsewhere in the same file, and
called out here rather than presented as verified when it was not.

**8. `docs/benchmarks/performance.md` was stale at HEAD, found while folding it, fixed
because the fix is safe and left otherwise alone.** `generate_benchmark_results.py --check`
reported the committed file did not match its own already-committed source
(`pb2-breakdown.json`) — confirmed via `git diff --stat HEAD`, which showed the working
tree already matched HEAD exactly, so this predates this ticket and was not introduced by
it. Root cause: `generate_benchmark_results.py` is referenced by no CI job, no Makefile
target, and no `make.ps1` target — grepped for it in all three, zero hits — so nothing
regenerates or checks it after `pb2-breakdown.json` changes, unlike `chaos-results.md`
(wired into `make chaos` and a nightly CI job). Re-running the existing, already-tested
generator against the already-committed JSON is safe and mechanical — it invokes no new
benchmark and touches no source of truth, only re-renders text from static files — so it is
fixed here rather than left stale while this ticket's own evidence pack embeds it.

**What is deliberately *not* fixed here: a CI `--check` gate for `performance.md`.**
Chaos's `--check` step works inside a job that regenerates the JSON in the same run;
`performance.md`'s PB-2 numbers are raw microsecond timings that vary run to run by design
(compare two real runs in this repository's own history: policy step median 143.1 µs vs
135.3 µs, a few seconds apart, same machine, same code) — a naive byte-exact `--check`
wired into CI would fail on ordinary timing noise, not on an actual regression, the first
time CI re-ran the benchmark and re-checked in the same job. Deciding the right shape for
that check — a tolerance band, a check against structure rather than values, or something
else — is a design question that belongs to whoever owns `performance.md`'s generation
(T-053), not a drive-by decision inside an evidence-pack ticket. Recorded as a new gap in
`docs/STATUS.md` §3 rather than silently left for the next person to rediscover.

**Consequences.** `docs/evidence/evidence-pack.html` (~90 KB, single file, no network
reference of any kind — checked by `TestRenderShape`) is generated and committed, verified
by `--check` in a new CI job (`evidence-pack`) that needs no live infrastructure since every
source it folds is already committed. `make evidence` / `.\make.ps1 evidence` regenerate it.
34 tests in `tests/unit/test_generate_evidence_pack.py`. Two pre-existing, unrelated gaps
were found and are tracked rather than silently absorbed: `make.ps1` previously missing
`security`/`sbom` (closed here), and `performance.md` having no CI drift-check at all
(left open, `STATUS.md` §3, because closing it correctly is a T-053-shaped decision this
ticket should not make unilaterally).

---

## ADR-056 — T-056 Part 1: the deployment composition roots, and three components that
## had never been assembled

**Date:** 2026-08-19
**Status:** accepted
**Affects:** `LICENSE` (new), `scripts/pep_service.py` (new),
`agentiam_controlplane.app` (`/healthz`, `/readyz`, `create_app_from_env`),
`agentiam_pep.app.create_app` (`lifespan` parameter), `docker-compose.yml`,
`docker-compose.observability.yml`, `tests/integration/test_oidc_login.py`, T-056

**Context:** T-056 asks for a one-command demo bring-up, k3s manifests, signed images, a
rollback procedure, and NFR-8 under 90 s. None of it is reachable without something to
deploy, and probing found there was nothing: no Dockerfile anywhere in the tree, and no
production composition root for either service.

**1. The PEP's composition root lives in `scripts/`, not in `agentiam_pep`.**

An assembled PEP needs the ledger, the audit sink and the settlement sink, all in
`agentiam_controlplane.db`. The obvious move — declare `agentiam-controlplane` as a
dependency of `agentiam-pep` — was rejected after checking what the package actually does:
every mention of `agentiam_controlplane` inside `packages/agentiam-pep/src/` is a
**docstring**, never an import, and the sinks are declared as structural `Protocol`s
precisely so the two remain independent deployables (ADR-043 pt 4, ADR-051 pt 4). Adding
the dependency would invert the architecture to save one file. A composition root is the
one component allowed to know about both, so it sits at the repository layer next to
`serve_pep.py`.

Measured, and the reason this mattered: `uv export --package agentiam-pep` resolves **zero**
sqlalchemy/asyncpg/alembic. A package-scoped container build would have failed at runtime
on the first import, not at build time.

**`serve_pep.py` is left exactly as it is.** It is T-053's load-test harness — ephemeral
root keypair per run, mints a mandate, seeds a budget, hardcoded policy, a pool sized so
500 RPS cannot exhaust it — and `docs/benchmarks/performance.md`'s published numbers depend
on it not moving. `pep_service.py` takes all of that from configuration and seeds nothing.
The duplication in the object graph is real and accepted; a future ticket may collapse them
once the deployment shape has stopped changing.

**2. Three components had never been assembled outside a test.** Each was found by grepping
for constructor calls rather than by reading, and each is now wired or explicitly refused:

* **`RedisRevocationSet`** (T-038/T-039) — both reference assemblies use
  `InMemoryRevocationSet()`, which never revokes anything. T-038's push/pull consumer and
  T-039's Bloom filter, measured for NFR-4, had never run in an assembled PEP. Now
  required: `AGENTIAM_PEP_REDIS_URL` and `AGENTIAM_PEP_CONTROL_PLANE_URL` are both
  mandatory, because an in-memory revocation set in a deployment is INV-10 enforced by
  nothing, and spec 07 §5.2 makes the pull path the *correctness* backstop rather than an
  optimisation.
* **`RuleBasedDriftOracle`** (T-032/T-036) — wired only by a chaos-test helper. Unlike
  revocation, **optional rather than required**: `decide()`'s own contract is that
  `drift=None` means *no assessment*, not a failure (spec 06 §2.1 — an oracle failure is
  advisory, never fatal). `AGENTIAM_PEP_OLLAMA_URL` wires a real oracle when set; unset is
  a legitimate, safe default rather than a silently missing feature, and `Service.drift_oracle`
  reports which is in effect. Startup warms the embedding model via `asyncio.to_thread`
  (ADR-012's primitive) rather than blocking the loop for up to 60 s (ADR-037 measured a
  cold embedding call at 14,244 ms), and a failed warm-up degrades to paying the cost on
  the first scored request rather than failing the process.
* **`PolicyCache`** (T-025) — had never met a `Pipeline`, and wiring it would have been
  *worse* than not. It exposes `.bound()` but no `.bundle`, which `Pipeline` reads when
  building a decision record, so it would have raised `AttributeError` on the first
  decision. More fundamentally its staleness clock needs something to publish a newer
  bundle, and no such service exists (ADR-039 — `DummyBundleStore` is still a stub), so
  against a file loaded once at boot the PEP would begin refusing every request after
  `max_staleness` (300 s). **Decision: load a signed bundle from disk, verify the signature
  directly, and use `CedarEngine`.** T-025's signature and tamper guarantees are preserved;
  hot reload and staleness are not, and `POLICY_BUNDLE_STALE` is therefore unreachable in a
  deployed configuration. Recorded as a gap rather than left for a reader of spec 09 §7 to
  find.

**3. The PEP is scoped to one mandate, and this is stated rather than hidden.** `LeasePool`
binds a `mandate_id` at construction and `Pipeline.reserve()` takes none, so one process
enforces budget for exactly one mandate. Verification, revocation, policy, drift and audit
are all mandate-agnostic; only the lease pool is bound. Building a multi-mandate pool would
change both `LeasePool` and `Pipeline` on the money hot path, touching ADR-049's
settle-before-release invariant — a ticket of its own, not a T-056 side quest.
`AGENTIAM_PEP_MANDATE_ID` is therefore required, and the limitation is a new `STATUS.md`
gap.

**4. The control plane gains health endpoints and an env factory; the module-level `app`
stays.** `app = create_app()` takes no arguments — no database, so no escalations, no
revocations, no session middleware, no login. A first grep suggested nothing imported it;
that was wrong, and re-checking found `tests/unit/test_controlplane_ui.py` drives it for
T-027's console. So it is console-only rather than dead, and removing it would have broken
eleven passing tests. `create_app_from_env()` is added alongside it as the deployment entry
point, and both are pinned by tests so a future reader cannot "fix" one by breaking the
other. `/healthz` and `/readyz` follow the PEP's rule — report what is verified, never dial
a dependency — because every database-backed route here already answers 503 rather than
failing to boot, and a probe that dialled Postgres would pull every replica at once,
including the console an operator would diagnose with.

**5. `create_app(lifespan=...)` rather than `@app.on_event`.** The latter is deprecated as
of FastAPI 0.141 (confirmed by triggering the warning; `serve_pep.py` still uses it). The
parameter defaults to `None`, so every existing test and benchmark is untouched. Shutdown
order is settlement → pool → emitter, which is not arbitrary: a lease retired while it
still owes the ledger is ADR-049's second double-spend route.

**Two cross-platform defects, found by running `docker compose up` on Fedora rather than on
Docker Desktop, and both silent:**

* **SELinux labels.** Six bind mounts across the two compose files carried no `z`/`Z`
  option. On an enforcing host the container gets `Permission denied`; Keycloak reports it
  as `ERROR: directory not found` and crash-loops, so `make up` never reached healthy at
  all. Measured both ways on the same mount. The label is a **no-op on Docker Desktop**,
  which is what makes `:ro,z` the portable spelling rather than a Linux-only workaround.
* **Keycloak's realm-import naming convention.** Keycloak 26's `DirImportProvider` imports
  only `<realm>-realm.json`. Given any other name it logs *"Import finished successfully"*
  and imports **nothing**. The compose file mounted the directory containing
  `realm-export.json`, and `testcontainers`' `with_realm_import_file` hardcodes the
  destination `realm.json` — so neither the demo stack nor T-043's three OIDC tests had a
  realm, and the tests had been failing on `404` for the discovery document. Measured:
  identical bytes at `realm.json` import nothing and 404; at `agentiam-realm.json` they log
  `Realm 'agentiam' imported` and answer 200. Compose now mounts the file to the correct
  name; the test uses `with_copy_into_container`, the one API that lets the destination be
  chosen. `tests/unit/test_compose_config.py` cross-checks the filename against the `realm`
  field inside the file, so a rename on either side fails a test rather than silently
  disabling login.

**Consequences.** `make up` reaches healthy on Fedora in **23 s** against NFR-8's 90 s
budget (three services; the full stack is Part 2's measurement). T-043's three OIDC tests
pass for the first time since the dependency versions moved. `LICENSE` closes `STATUS.md`
gap 3 — byte-identical to apache.org's canonical text, verified by sha256, rather than
retyped. A native PostgreSQL on `127.0.0.1:5432` shadows the compose one on this host
exactly as `CLAUDE.md` records for Windows; `POSTGRES_PORT` already parameterises it, and
the deployment documentation in Part 4 should say so.

### Addendum — Part 2: the image, the demo compose, and a correction to Part 1's own claim

**Date:** 2026-08-19

**Found on the way: Part 1's drift-oracle claim was wrong.** ADR-056's original text said
`RedisRevocationSet` and `RuleBasedDriftOracle` were "now required rather than defaulted"
together. That was true only of revocation. `RuleBasedDriftOracle` was not wired into
`build_service()` at all — the sentence described a finding, not a fix, and read as one
regardless. Corrected in the same file, the same session, before it could compound: drift
is **optional**, deliberately, because `decide()`'s own contract is that `drift=None` means
*no assessment*, not a failure (spec 06 §2.1) — the opposite posture from revocation, where
the fallback (`InMemoryRevocationSet`) is a silent security hole. `AGENTIAM_PEP_OLLAMA_URL`
now wires a real oracle when set; `Service.drift_oracle` reports which is in effect rather
than leaving it to be inferred; the model is warmed via `asyncio.to_thread` at startup
(ADR-012's primitive) rather than blocking the loop for up to 60 s (ADR-037 measured a cold
embedding call at 14,244 ms). The lesson restated rather than newly learned: a claim written
down and not re-checked is a claim, not a fact — this project's own standing habit, applied
to its own docstring this time.

**One image, three entrypoints, editable install — not `--no-editable`.** Measured before
building anything: `packages/agentiam-controlplane/alembic.ini`'s `script_location` is a
path relative to alembic's *working directory*, not to the ini file
(`alembic -c .../alembic.ini current` from an unrelated directory fails with
`Path doesn't exist: src/agentiam_controlplane/db/migrations`). A `--no-editable` install —
correct for most Python images — would not guarantee `src/` is physically present at
runtime, and the migration container needs exactly that. Keeping the default editable
workspace install means the container's file layout matches local dev exactly, so path
assumptions the test suite already proves hold here too. Health checks use
`urllib.request.urlopen` rather than `curl`/`wget`: `python:3.12-slim` ships neither
(measured), and `scripts/run_load_test.py` already sets the precedent for the stdlib
alternative.

**Credentials cross container boundaries as files, generated by a dedicated bootstrap
script — not invented by the compose file, and not baked into the image.**
`agentiam_controlplane.app.create_app_from_env()` and `pep_service.ServiceSettings.
from_env()` both refuse to start without a real root keypair and a real signed policy
bundle (per Part 1), and nothing in this repository publishes one (ADR-039). Neither can a
compose file conjure a signature. `scripts/bootstrap_demo_secrets.py` generates the whole
set once, idempotently, signing `agentiam_core.corpus.CORPUS_SOURCE` — the same
51-case-tested policy the activation gate already uses, reused rather than invented, so
what gets signed is provably not garbage — and reusing `scripts.serve_pep.ROUTES` for the
route table rather than a third copy. A `bootstrap` one-shot container writes into a named
Docker volume; `controlplane` and `pep` mount it read-only and read the values into
environment variables via a small shell wrapper at container start, since neither settings
class supports `_FILE`-suffixed indirection and adding it would be scope creep for a
demo-only concern. **Deliberately not demo content**: BD company names, BDT amounts, and an
actual task narrative are T-057's job (`ROADMAP.md` M6); this script stops at "the
containers can start and enforce something real."

**A fresh named Docker volume mounts as `root:root`, and a non-root container cannot write
to it.** Found by actually running `docker compose up` rather than by reading Docker's
docs: the `bootstrap` container (uid 1000, per Part 1's non-root user) got
`PermissionError` writing into the `demo-secrets` volume on first mount. Docker copies a
freshly-mounted named volume's initial content *and ownership* from whatever already
exists at that path inside the image — so the fix is `RUN mkdir -p /secrets && chown
agentiam:agentiam /secrets` before `USER agentiam`, not a runtime workaround. This is a
different mechanism from Part 1's SELinux findings (those were host *bind* mounts; a named
volume has no SELinux label to begin with — measured, `:z` is a no-op on one) but the same
class of defect: something that only breaks under a non-root container, which nothing in
this repository ran as before this ticket.

**Ollama is an opt-in Compose profile (`--profile llm`), not part of the default
bring-up.** `AGENTIAM_LLM_BACKEND` defaults to hosted inference (ADR-040), a model pull is
several GB, and NFR-8's 90 s budget is measured against the stack an operator actually
needs to run the enforcement demo — beat 5 (the compiler) works identically against the
hosted default without it. Bringing it up is an explicit, separate command, documented in
the compose file's own header, for demonstrating the local-inference fallback
(`DEMO.md` F-1).

**Consequences, measured live, twice.** `make demo-up` — the literal one-command interface
— brings up postgres, redis, keycloak, the two one-shot jobs, `tools`, `controlplane` and
`pep`, image build included, in **20 s** and **19 s** across two cold runs, against NFR-8's
90 s budget. Verified past "healthy" into actual behaviour: `controlplane`'s `/readyz`
reports `database`, `escalations` and `revocation_publisher` all `true`; `pep`'s `/readyz`
reports `enforcing: true`; and a request with no bearer token through the real proxy path
returns `401` — verify, revocation, policy and lease all exercised for real, inside the
built image, against real Postgres and Redis, for the first time in this project. The
`demo-stack` CI job repeats the same three checks on every push. The PEP's single-mandate
scope (gap 25) is unchanged by this ticket: `docker-compose.demo.yml` starts it against a
placeholder all-zero mandate id so the containers prove their wiring; T-057 is where a real
mandate gets minted through the control plane's own issuance path.

### Addendum — Part 3: k3s manifests, and a bug static validation cannot see

**Date:** 2026-08-19

**No live k3s in CI — a locked decision, not an oversight.** `deploy/k3s/` is validated on
every `make check` by `tests/unit/test_k3s_manifests.py` (every file parses, every env var
name matches `ServiceSettings.from_env()`/`ControlPlaneSettings.from_env()` — the real
classes, not retyped strings — every `secretKeyRef` key matches what
`bootstrap_demo_secrets.py` actually writes) plus a documented manual
`kubectl apply --dry-run=server` check. Standing up a real cluster in CI is real
infrastructure work with no existing pattern in this project to lean on (`test-integration`
spins Postgres via testcontainers; nothing here spins a control-plane node), and the
per-ticket budget does not cover building one from nothing. Recorded as a deliberate scope
line, not left implicit.

**The migration-readiness gate re-derives Part 1's own lesson, not a new one.**
`make_engine()` builds an async engine lazily, so `create_app_from_env()` boots and
`/readyz` reports `database: true` against a database with no schema at all — this is
exactly why Part 1's compose healthchecks exist. The k8s equivalent is an initContainer on
both `controlplane` and `pep` that polls `information_schema.tables` for the `budgets`
table directly via `asyncpg`, not the `migrate` Job's own `status.succeeded` field: reading
Job status needs a ServiceAccount with RBAC to `get`/`list` Jobs, a new permission surface
for a check that querying the actual precondition avoids entirely. `asyncpg` is already a
dependency of this image.

**`secretKeyRef` replaces `docker-compose.demo.yml`'s shell-wrapper — a genuine platform
difference, not a stylistic one.** Compose has no primitive that turns a mounted secret
*file's contents* into an environment variable, so Part 2 shipped
`command: sh -c "export VAR=$(cat /secrets/file) && <real command>"`. Kubernetes's
`secretKeyRef` does this natively: a Secret key's *value* is injected as an env var
directly, no shell indirection needed. The three values that are genuinely files on disk
in `pep_service.py` (`Path(...).read_text()` — the policy bundle, its signature, the route
table) are still mounted as a volume, since those are read as files by the code, not env
vars, in both deployment shapes.

**Keycloak and Ollama are deliberately absent from `deploy/k3s/`**, matching Part 2's
Compose posture but stated explicitly for k8s: `AGENTIAM_CONTROLPLANE_OIDC_*` unset means
`/readyz` reports `auth: false` (a legitimate T-043 configuration), and the LLM backend
defaults to hosted inference (ADR-040) so no local model pull is needed for the enforcement
path this manifest set demonstrates. Bringing either to Kubernetes — a real realm-import
and a several-GB model volume — is scoped out rather than half-built.

**Measured, not assumed: `kubectl apply --dry-run=client --validate=strict` does not do
real schema validation.** A deliberately broken field (`containers: "not-a-list"` on a Pod)
passed `--dry-run=client` clean on this kubectl/server version (v1.36.1) and was only
caught by `--dry-run=server`, which needs a reachable API server. `deploy/k3s/README.md`
documents both the finding and the reproduction command, so a reader does not mistake the
cheaper check for the real one.

**Found and fixed by the one live deployment this ticket actually ran, not by
inspection: every `agentiam:latest` container needs `imagePullPolicy: IfNotPresent` set
explicitly.** Kubernetes defaults `imagePullPolicy` to `Always` for any `:latest`-tagged
image regardless of whether it is already present on the node, so even a successful
`kind load docker-image agentiam:latest` still produced `ImagePullBackOff` on every
`agentiam:latest` container and initContainer (`controlplane`, `pep`, `tools`, `migrate`'s
two containers, plus both `wait-for-migration` initContainers — 7 sites) — there is no
registry configured for kubelet to pull `agentiam:latest` *from*, and `Always` does not
mean "prefer what's local." Adding `imagePullPolicy: IfNotPresent` to all seven fixed it
immediately, confirmed by the same cluster reaching `Running`/`Completed` on every pod on
the next apply. `tests/unit/test_k3s_manifests.py`'s
`TestImages::test_every_agentiam_latest_container_sets_imagepullpolicy_ifnotpresent` pins
it, following this file's own stated posture that a real gotcha found by running the
system belongs in a test, not only in prose.

**Two more findings while getting `postgres:16-alpine`/`redis:7-alpine` into this specific
kind node — both host-environment artifacts, not AgentIAM defects, and not the same
finding as the fix above.** `kind load docker-image` failed with
`ctr: content digest sha256:...: not found` for both images, reproduced even after a fresh
`docker pull --platform linux/amd64`; the proximate cause is `kind load`'s `--all-platforms`
default choking on this host's locally-cached multi-arch manifest lists being incomplete,
independent of anything in this repository. A first pull attempt also hit an IPv6 egress
timeout from inside the kind node's network namespace against Docker Hub, while the host
itself has working egress (confirmed against apache.org earlier in this project) — a
routing asymmetry specific to this kind installation. The working fix, used only to
complete this one manual verification and not part of the shipped manifests: pull directly
into the node's containerd, bypassing `kind load` entirely —
`docker exec <node> ctr --namespace=k8s.io images pull --platform linux/amd64
docker.io/library/postgres:16-alpine`. `deploy/k3s/README.md` documents this so a future
run on different infrastructure is not blocked chasing the same dead end.

**Consequences.** `kubectl apply -k deploy/k3s/` against a real `kind` cluster reached
every pod `Running`/`Completed` and stayed there: `migrate`'s Job completed and
`controlplane`'s `/readyz` reported `database: true` against the schema it had actually
created (not the lazy-engine false positive Part 1 designed around); a request through the
real PEP proxy path with no bearer token returned a genuine `401`
(`reason_code: MALFORMED_REQUEST`, `"token is absent or empty"`) — verify, policy and lease
all exercised for real inside the cluster, the first time this project's manifests have run
against a live orchestrator rather than only being parsed. All test resources (the
`agentiam` namespace and everything in it) were deleted afterward; the pre-existing `demo`
namespace and its own workload were left untouched — confirmed by listing namespaces
before and after. 26 new/changed unit tests (`test_k3s_manifests.py`, 25 tests, plus the
`imagePullPolicy` regression test added after the live finding).

### Addendum — Part 4: signed images, and a rollback safety claim that was not true

**Date:** 2026-08-19
**Affects:** `.github/workflows/release.yml` (new), `docs/deployment.md` (new),
`docs/STATUS.md` (gap 27, gap 21 corrected), T-056

**GHCR + cosign, keyless, tag-triggered only — the locked decision from this ticket's
planning, implemented as specified.** `release.yml` runs on `push: tags: v*` and nowhere
else; an ordinary push to `main` never publishes anything. Signing is keyless: the job's
short-lived GitHub OIDC token buys a Fulcio certificate, the signature lands in the public
Rekor log, and no private key exists anywhere in this repository or its secrets to leak,
rotate, or lose — the verifiable identity is the workflow's own OIDC subject
(`https://github.com/<owner>/agentiam/.github/workflows/release.yml@<ref>`), which is also
what `cosign verify`/`verify-attestation` check in the same job immediately after
publishing, so a broken keyless setup fails the release rather than shipping an
unverifiable signature. The attested SBOM predicate is the same `docs/evidence/sbom.json`
T-054 already produces — not a second one invented for this workflow.

**Every action version pin was checked against the real GitHub API before being written
down** (`docker/login-action@v4`, `docker/setup-buildx-action@v4`,
`docker/build-push-action@v7`, `sigstore/cosign-installer@v4.1.2` — the last has no
floating major tag, confirmed by listing the repository's actual tags, so it is pinned to
an exact point release rather than a guessed one), the same discipline that caught the
missing `v` prefix on `trivy-action` in T-055. **What was not possible to verify**: the
workflow has not run end to end, because that needs a real `vX.Y.Z` tag pushed to the real
repository — a visible, public, hard-to-reverse action this project's own working rules
hold back for explicit confirmation rather than take unilaterally while documenting a
different ticket. A local `cosign` CLI dry run was attempted as a fallback and could not
complete either — this sandbox's network egress could not reach GitHub's release-asset
host to install the binary. `docs/deployment.md` §1 states both limits plainly rather than
overclaim a measurement that was not made.

**Found while writing the rollback procedure, not while reading: the recovery story
gap 21 and CH-4's own docstring tell is only half true in the deployed system.** Both say
a `SIGKILL`ed PEP's stranded lease is safe because *"the lease expires and `REAP`
reclaims it."* Writing `docs/deployment.md`'s rollback section required actually tracing
where `REAP` runs in production, and grepping every non-test call site of
`agentiam_controlplane.db.ledger.reap` found **none** — not in `scripts/pep_service.py`,
not in `scripts/serve_pep.py`, not in either compose file, not in `deploy/k3s/`. Spec 04's
own pseudocode prescribes `REAP() # background, every TTL/4`; `tests/chaos/pepstack.py`'s
own docstring confirms CH-3/CH-4 observe reclamation only by injecting an advanced clock
and calling `reap()` directly, not by waiting on anything scheduled. Confirmed the
function itself is not the problem — a throwaway Postgres, a real migration, and the exact
snippet now in `docs/deployment.md` §2.3 reclaimed a real stranded lease cleanly — the gap
is purely that nothing calls it on a cadence. **Recorded as new gap 27, gap 21's own text
corrected to stop stating the old claim as settled**, and not fixed here: a scheduled
reaper is a money-hot-path addition needing its own design (which process runs it, how
concurrent instances avoid duplicate work), the same posture Part 1 took with gap 25
rather than patching the hot path inside a deployment-documentation ticket.
`docs/deployment.md` §2.3 gives the manual invocation as the honest interim step, and the
rollback checklist (§2.4) makes running it after any forced pod kill an explicit item
rather than an implicit assumption.

**Consequences.** T-056 is complete — one-command demo bring-up (Part 2), k3s manifests
live-verified against a real cluster (Part 3), signed images and a documented rollback
procedure (Part 4) — against `PLAN.md`'s stated T-056 acceptance criteria in full. The one
thing this ticket's own final pass could not close is new, not old: gap 27, found by the
same habit this project has applied to every other ticket, applied here to this project's
own prior claim about itself.

### Addendum — Part 5: two bugs a merged, "verified live" ticket still shipped with

**Date:** 2026-08-19
**Affects:** `scripts/generate_sbom.py` (ADR-054), `docker-compose.demo.yml`,
`.env.example`, `.github/workflows/ci.yml` (ADR-056)

**Context.** After Parts 1–4 landed, real CI (not this session's local Docker) ran
`security-scan` and `demo-stack` against the pushed HEAD and both failed. Neither had ever
actually run to completion in CI before this push — `demo-stack` because it was new in
Part 2 and Parts 1–3 were never individually pushed (they landed in the same push as Part
4), `security-scan` because it had been failing since **T-054's own commit**, three
tickets earlier, unnoticed. Both are real product bugs, not CI flakiness, and both were
root-caused by reproducing them locally rather than reading the failing step's name and
guessing.

**1. `docs/evidence/sbom.json`'s "reproducible" claim was reproducible only within one
venv, not across two.** `generate_sbom.py`'s own docstring says
`cyclonedx-py environment --output-reproducible` is "deterministic by construction," and
`json.dumps(..., sort_keys=True)` was assumed to finish the job. Locally,
`uv run python scripts/generate_sbom.py` always reported "up to date" — including a
freshly `uv lock --check`ed, frozen-synced venv — which is exactly why this shipped in
T-054 and stayed broken through two more tickets without anyone noticing: the check
passes trivially against the *same* long-lived local venv every time. **`sort_keys=True`
sorts each JSON object's own keys; it does nothing to the order of items inside a JSON
array**, and `cyclonedx-py environment` enumerates installed packages via
`importlib.metadata`, whose order follows site-packages filesystem layout — not
guaranteed identical between two independently-built venvs, which is exactly what CI
builds on every run (`enable-cache: true` caches downloads, not directory-listing order).
Confirmed directly rather than inferred: the committed `components` array was not
alphabetically sorted (`is sorted: False`, checked by hand), and neither `components` nor
`dependencies` carried any stable ordering key applied by the script itself. Fixed by
sorting both arrays explicitly — `components` by `bom-ref`, `dependencies` by `ref` —
before serialization. This is the same class of lesson `ADR-053`'s intra-batch dedup
finding and `ADR-017`'s TOCTOU finding both are: a "the two orderings agree" argument
that was never actually forced to run against two different orderings.

**2. `docker-compose.demo.yml`'s `pep` and `keycloak` services both defaulted to host
port 8080.** `PEP_PORT:-8080` was chosen without checking what `docker-compose.yml`'s own
`keycloak` service already claims — measured now: `KEYCLOAK_PORT:-8080`, same file
family, same default. CI's `demo-stack` job sets neither override, so it hit the raw
collision: `Bind for 0.0.0.0:8080 failed: port is already allocated`. **This shipped
un-caught by Part 2's own "verified live, twice" claim because every local verification
in this session used a non-default `PEP_PORT`** — set to work around a *different*,
pre-existing collision on this dev machine (port 8000 from an unrelated container,
documented in Part 2's own notes) — which incidentally also dodged the 8080 collision
without anyone testing the shipped defaults on their own. The general lesson, not only
this instance: **a workaround applied for one reason can silently mask an unrelated
default-configuration bug**, and "verified live" is only as strong as the configuration
actually exercised. Fixed: `PEP_PORT` now defaults to **8082** (a genuinely free host
port — `tools` never claims a host port at all, only an internal one at 8081, checked
before picking 8082 rather than assumed free); `.env.example` and `ci.yml`'s `demo-stack`
health-check step both updated to match. Re-verified live, for real, against the actual
shipped defaults this time (no `PEP_PORT` override): `make demo-up`-equivalent reaches
every service healthy in **19s**, `pep`'s `/readyz` reports `enforcing: true`, and an
unauthenticated proxy call returns a real `401` — the same three checks `demo-stack`
itself runs, now checked locally against the configuration CI actually uses.

**Consequences.** Both fixes are mechanical and narrow — an explicit sort key, a changed
default port — and neither touches anything on the money hot path or the enforcement
pipeline. The real lesson is procedural: **this session never once checked the CI run's
actual status after a push, for any of T-054, T-055, or T-056's four parts**, trusting
local verification instead. Local verification is necessary but was not sufficient here
in two different, unrelated ways in the same push. Checking `gh`/the Actions API after a
push — the same habit already applied to version-pin claims — belongs in the per-ticket
loop going forward, not only invoked after a failure is reported.

### Addendum — Part 6: Part 5's own SBOM fix was pushed, and CI still failed

**Date:** 2026-08-19

**Part 5's array-sort fix was real but incomplete — checked by pushing and confirming CI,
exactly as Part 5 itself concluded should happen, and the check caught it.** The
`demo-stack` port fix went green. `security-scan` did not:
`docs/evidence/sbom.json: OUT OF DATE` again, same message, after a fix that had already
been verified locally to produce a stable `components`/`dependencies` order. Rather than
guess at a second array-ordering theory, this was reproduced directly: a throwaway
`ubuntu:latest` container (`docker run -v $(pwd):/repo:ro,z`, matching CI's
`ubuntu-latest`), a fresh `uv python install 3.12` + `UV_FROZEN=1 uv sync`, and the exact
`scripts/generate_sbom.py` CI runs. It reproduced the failure immediately and gave a real
diff to read instead of a theory to test by pushing again.

**Two more findings, from that diff — neither is an ordering problem:**

1. **The SBOM embedded this machine's absolute checkout path.** Each of the five local
   workspace packages (editable installs) carries an `externalReferences` entry with
   `"comment": "PackageSource: Local"` and `"url": "file:///home/tawhidumar/codes/agentIAM/
   packages/agentiam-core"` — read straight from the editable install's own
   `direct_url.json`. That path is wherever *this particular checkout* happens to live on
   disk; it can never match CI's checkout path (`/home/runner/work/...` or similar) by
   construction, regardless of how careful the rest of the generation is. Not
   reproducible information and not useful evidence in a submitted SBOM. Fixed: strip any
   `externalReferences` entry whose `url` starts with `file://`, dropping the key
   entirely if the filtered list is empty (matching how the tool already omits the key
   for components that never had one).
2. **A `cdx:python:package:required-extra` property was present on five components in a
   fresh Ubuntu build and absent on this Fedora dev machine — reproducibly, in both
   directions, confirmed three separate ways.** Two independent fresh Ubuntu containers
   produced byte-identical SBOMs (`CacheControl`, `coverage`, `cyclonedx-python-lib`,
   `jsonschema`, `uvicorn` each correctly annotated with the extra that pulled them in —
   e.g. `uvicorn[standard]`, which `packages/agentiam-pep/pyproject.toml` and
   `packages/agentiam-controlplane/pyproject.toml` both genuinely declare). This
   machine's long-lived venv lacked all five properties — expected, a stale-venv theory
   fit the symptom — **but deleting and rebuilding `.venv` from scratch on this same
   machine still lacked them.** So it is not venv staleness; it tracks the host OS (or a
   Python patch version tied to it, 3.12.13 here vs. the container's 3.12.14), not fully
   root-caused beyond that. `cyclonedx_py._internal.environment.__finalize_dependencies`
   derives the property by walking every installed package's `Requirement` objects
   (parsed from `importlib.metadata`'s `dist.requires`) and tagging the target package
   with `req.extras` — and `importlib.metadata.distribution('agentiam-pep').requires`
   was directly checked and *does* return `'uvicorn[standard]>=0.32'` correctly on this
   machine too, so the divergence is downstream of that call, inside `cyclonedx-py`
   itself or a dependency of it, not in this repository's own metadata. Not fixed at the
   root cause — not worth the time against a submission deadline once the practical fix
   was in hand — but the practical fix is solid: **generate and commit this file only
   from a Linux x86_64 environment matching CI**, verified reproducible across two
   independent builds of exactly that environment, and documented as a hard requirement
   in the script's own docstring with the container recipe so a future regeneration
   doesn't rediscover this by guessing again.

**Verified clean, a third time, independently of the two builds that produced the
committed file**: a fresh fourth container, built from the final committed state, ran
`uv run python scripts/generate_sbom.py` (no `--write`, the exact CI invocation) and
reported `up to date`.

**The lesson from Part 5 — "confirm CI after a push" — held, and is worth restating
sharper for it: confirming CI means confirming the fix actually passes, not confirming
that a plausible-sounding fix was pushed.** The first attempt was a reasonable, verified,
locally-tested theory that turned out to explain only part of the symptom. The second
attempt did not trust local reasoning at all — it reproduced the *exact* failing
environment in a container and read a real diff. That is the more reliable order of
operations whenever "local" and "CI" can structurally diverge (a different OS, a
different venv history, a different checkout path), not only after a first fix attempt
has already failed once.

### Addendum — Part 7: `deploy/k3s/` had never actually been scanned by `trivy fs`

**Date:** 2026-08-19
**Affects:** every container in `deploy/k3s/` (ADR-056), `tests/unit/test_k3s_manifests.py`

**The `security-scan` job runs `bandit`, `pip-audit`, the SBOM `--check`, `gitleaks`, then
`trivy fs`, in that order, and a step failure stops the job by default.** The SBOM step
had been failing since T-054's own commit (Part 5/6 above), which means `trivy fs` —
added in that same commit, T-054 — had **never once reached the point of scanning
anything** in a real CI run before Part 6's fix let the job proceed past the SBOM step for
the first time. `deploy/k3s/` did not exist yet when T-054 shipped, so this is not "a
check regressed" — it is a check meeting manifests written under T-056 Part 3 for the
first time, immediately, and finding something real.

**`trivy fs`'s Kubernetes misconfiguration scanner (`ksv014`) flagged all 9 containers
across `deploy/k3s/` for not setting `securityContext.readOnlyRootFilesystem: true`.**
Reproduced locally rather than iterated against CI a third time: `docker run
ghcr.io/aquasecurity/trivy:0.53.0` — the exact version `aquasecurity/trivy-action@v0.24.0`
pins (`Dockerfile: FROM ghcr.io/aquasecurity/trivy:0.53.0`, checked rather than assumed,
since a newer local `trivy:latest` gave a different, larger finding count against a newer
checks bundle and was not representative of what CI actually runs). This is a legitimate
hardening recommendation, not a false positive, for a project whose whole premise is
authorization and money-safety — fixed by setting it on every container rather than
waiving it, the same posture the project already takes toward genuine findings (T-054's
`nl_compiler` log leak) over documented exceptions.

**Two containers needed real work, not just the flag.** `agentiam:latest`'s six
containers (Python apps, no local disk writes in this codebase's own code paths) took the
setting with no other change. `postgres:16-alpine` and `redis:7-alpine` did not start
under it without additional `emptyDir` mounts — confirmed by actually deploying to the
real `kind` cluster rather than assumed from general Kubernetes knowledge:
- **postgres** needs `/var/run/postgresql` (its unix socket and startup lockfile) and
  `/tmp` (sorts/temp files) writable independent of the already-mounted PVC at
  `/var/lib/postgresql/data`.
- **redis** needs `/tmp` writable independent of the already-mounted PVC at `/data`.

**Verified past "the pod is Running" into real reads and writes**, the same standard T-056
Part 3's original live verification set: `select count(*) from budgets` against the
now-read-only-root postgres, a real `SET`/`GET` against the now-read-only-root redis, and
the same `controlplane`/`pep` `/readyz`/`/healthz` and unauthenticated-proxy-401 checks as
before — all passing with the security hardening in place, not merely with it removed to
get something running. `trivy fs` re-run locally against the fixed manifests: clean, exit
0. `tests/unit/test_k3s_manifests.py` gained
`TestImages::test_every_container_sets_read_only_root_filesystem` so a future container
added without the setting fails a fast local test instead of only being caught by `trivy`
reaching that far in CI again.

**Consequence for the "confirm CI" habit two addenda above**: this is the third distinct,
real, previously-hidden defect this one push's CI failure surfaced (the SBOM ordering bug,
the SBOM checkout-path/OS-metadata bug, and now this) — none of them found by reading a
step's name, all of them found by either reproducing the exact CI environment or, here,
running the exact pinned tool version against the exact manifests. `security-scan` failing
silently for three tickets did not just hide one bug; it hid a whole scanning pass that had
never executed.


---

## ADR-057 — Reading a token's Datalog back: a recognizer, not a parser; and the parent's role is not the organization's

**Status:** accepted · **Closes:** `STATUS.md` §3 gap 2, TODO items 2 and 4 ·
**Implements:** spec 02 §11, spec 01 §6.1, spec 09 §4 and §8.1

### The context

Gap 2 said there was no way to turn a token's Datalog back into `Caveat` objects. Three
things were waiting on it: the console's effective bound for a token it did not mint, spec 09
§4's `failing_caveat`, and real agent identities in the identity tree. Enforcement was *not*
waiting on it — biscuit's own authorizer evaluates the token's checks natively, which is what
closed the enforcement half by a different route (TODO item 1).

Two prior findings shaped the whole design and are worth restating, because each one turned a
plausible implementation into a wrong one.

### 1. The input grammar is the renderer's, not the compiler's

The obvious implementation tests `parse(to_datalog(caveat)) == caveat`. That tests this module
against the wrong input. The text it actually receives comes from `Biscuit.block_source(i)`,
and measured against the installed `biscuit-python`, that method **normalizes**: whitespace
collapses to a fixed form, and facts are grouped ahead of checks regardless of the order the
block was built in.

That is good news — the grammar to recognize is small and canonical — but it is only known by
checking. Every round-trip test therefore mints, attenuates, verifies and reads back through a
real biscuit. Recorded as spec 02 §11.1, and as finding 17 in §11.2.

### 2. `block_source()` escapes nothing, so a string is not a leaf

TM-24 recorded this and T-011 mitigated it at the *write* side: `validate_label` refuses
quotes, backslashes, controls and bidi marks in `agent_id`, `role` and `principal_id`. Re-run
against the installed library while building this: a `role` of ``x"); admin(true); role("y``
renders as block text that re-parses into four facts, two of them named `role`.

Two further behaviours, measured here and new to the record: a `;` inside a string literal
survives rendering, and a `\n` in a literal renders as a **real newline**. So statements can
be split neither on `;` nor line by line. `_statements()` tracks quote state instead.

**The decisions that follow from it, and the one that matters most:**

- **Recognize, never parse-and-trust.** Every statement is matched against the closed set of
  shapes spec 02 §4 defines. Nothing is evaluated.
- **An unrecognized statement is reported, never dropped.** This is the load-bearing one. A
  caveat this build cannot read is a restriction the token *has* and the fold does not, so a
  bound computed without it is an **upper** bound. Dropping it silently would overstate
  authority — the one direction that matters for a display path — so `TokenAuthority.complete`
  carries it and a consumer must render it.
- **A repeated identity fact refuses the field.** Two `role()` facts is finding 14's exact
  signature and there is no sound way to choose between them, so `role` comes back `None` and
  the caller falls back to something it derived. Same for `agent`.
- **A label that would fail `validate_label` is refused on the way out too.** That is what
  extends the T-011 mitigation to a token this system did not mint.

**Injection cannot widen a bound**, and it is worth being able to say why rather than hoping:
the fold intersects and takes minima, so a statement smuggled inside a string can only add an
apparent restriction or land in the unrecognized list. Neither raises a ceiling. The damage a
crafted token can do is to its own holder.

### 3. The rejected alternative: sourcing Cedar's `principal.role` from the token

This is the decision this ADR exists for, and it looked like the obvious completion of TODO
item 4 — "give agents real identities" reads as *read `agent()` and `role()` off the block and
use them*. It is wrong for `role`, and the spec already said so in a sentence that is easy to
read past: spec 01 §6.1's table calls `role(name)` **"Human-readable role, for the console and
audit."**

The demo's own corpus bundle makes the consequence concrete:

```cedar
permit(principal, action == Action::"invoice:write", resource)
when { principal.role == "senior" };

forbid(principal, action, resource)
when { resource.sensitivity == "critical" && principal.role != "senior" };
```

A block's `role` is written by the **delegating parent**. Sourcing `principal.role` from it
lets any agent that can attenuate name its own child `"senior"`, which both grants
`invoice:write` and escapes a `forbid` on critical resources — `payment_api` among them. That
is exactly the `declared_depth` mistake ADR-005 exists to prevent, one field over, and against
a policy the demo actually ships.

**So the two claims are kept apart.** `AgentPrincipal.role` is what the *organization* says an
agent is: configuration, and the only thing Cedar sees. `AgentPrincipal.declared_role` is the
parent's claim, and reaches `DecisionRecord.role`, the console and the identity tree — the use
spec 01 §6.1 assigns it. A test reads the `Agent` entity at the FFI boundary and asserts its
attribute set exactly, so adding `declared_role` to it — the obvious tidy-up for someone who
sees two role fields and assumes one is redundant — fails a test rather than shipping.

**`agent_id` is parent-asserted in the same way and is used anyway**, because it is the only
place a sub-agent's identity exists; there is nothing else to read. What makes that safe is
that the name is a label on a node the chain already identifies cryptographically —
`token_chain_ids` is content-addressed, so a lying `agent_id` is still pinned to one specific
block. It reaches the Cedar entity uid, so a block that names it ambiguously falls back to the
depth-derived name rather than letting the crafted block choose.

### What this uncovered

**`failing_caveat` was blocked twice, and only one block was recorded.** Spec 09 §4 said the
missing parser was why the field was always `None`. Supplying the caveat list showed that the
pipeline also never carried the `CaveatRef` `decide()` returns onto the `DecisionRecord` at
all. Verified live afterwards: five caveat-caused denials in the demo scenario, each naming
its caveat kind and chain position; the two non-caveat denials correctly naming none. A
limitation that hides a second bug behind it is worth the note — no test could have found the
second one without first inventing the parser.

**The SSE tree diff collapsed siblings.** `build_tree_diff` keyed on
`(agent_id, block_ids[0])`, and `block_ids` is root-first — so the second half is the *root*
block, identical for every node in a task, and `agent_id` was carrying the key alone. With the
old `agt-depth-{N}` naming, three depth-1 siblings produced **one** diff entry: the stream
animated one sibling in and dropped two. The initial `snapshot` event sends the full list, so
the first paint was right and only later updates were wrong, which is how it survived last
session's live check of the page. Real names fix the symptom; the key now uses the *terminal*
block — the same key the console's d3 tree already uses, and for the same reason (block ids
are content-addressed, so uniqueness is structural).

### Verified live

Full demo stack, `down -v` → `build` → `up --wait`: healthy in 47 s (NFR-8 budget 90 s), then
the 13-call scenario, still reaching all four refusal layers.

`GET /v1/tree/{task}` before this returned six nodes of which three shared the name
`agt-depth-1`, every one with `role: "unknown"`. After:

| agent_id | role | depth |
|---|---|---|
| `agt-depth-0` | unknown | 0 |
| `agt-doc-reader` | reader | 1 |
| `agt-negotiator` | worker | 1 |
| `agt-payer` | payer | 1 |
| `agt-settlement` | payer | 2 |
| `agt-subcontractor` | payer | 3 |

`agt-depth-0` and its `unknown` role are **correct, not a shortfall**: a root token has no
attenuation block, so it declares no agent and no role. The fallback says "not stated" rather
than inventing a name, which is the whole reason those fields are optional.


---

## ADR-058 — A duplicate escalation is a 409, and is not absorbed the way a duplicate revoke is

**Status:** accepted · **Closes:** TODO item 16

`escalations.decision_id` is unique — one decision raises at most one escalation, which is
right — but a second `POST /v1/escalations` for the same decision surfaced the
`UniqueViolationError` as an unhandled **500** with a SQLAlchemy traceback in the log. Found
while verifying EC-A09 (TODO item 14): the second run of the check reused a decision id from
the first.

**409, because the repository already answers this shape that way.** `app._refuse_activation`
returns 409 for a policy activation that is well-formed and permitted but conflicts with
current state, citing ADR-030 and spec 05 §5.5; EC-A10's losing approver gets 409 for the same
reason. A duplicate escalation is the same case.

**The alternative, considered and rejected: absorb it, the way a repeat revoke is absorbed.**
Spec 07 §9 makes `POST /v1/revocations` idempotent on `block_id` — a second revoke returns the
existing row. That is correct *there* because a repeat revoke asks for a state the table
already holds, so returning the existing row answers the caller's question truthfully. It is
wrong here: a second escalation may name different scopes, a different amount and a different
reason, and returning the first one as though it answered this request would report a grant
nobody asked for. So it errors, and names the escalation that is in the way — both in the
message and as `existing_escalation_id` in the body, because reading it is the caller's next
action.

**Which constraint fired is inferred from what is in the table, not from the driver's
message.** After a failed insert, `create` looks the `decision_id` up: a row means
`uq_escalations_decision_id`, and anything else re-raises unchanged rather than being reported
as a duplicate it is not. String-matching a constraint name out of an asyncpg error wrapped by
SQLAlchemy's adapter would couple this to two layers' formatting, and the lookup costs nothing
on the path that succeeds.

**The other `POST` routes were checked while there**, as the item asked. `POST
/v1/revocations` is already idempotent by design (above). `POST /v1/audit/verify` and the two
`/policy/*` console routes create nothing. `POST .../approve` and `.../deny` are guarded by
`SELECT ... FOR UPDATE` and already map their conflict to 409. So this was the only one.

### ADR-057 addendum — what reading block source costs, and paying it once

The recognizer runs on the PEP's request path, so its cost is a design constraint rather than
a footnote. Measured after building it (CPython 3.12), and two things came out of measuring
rather than assuming.

**The FFI was not the expensive part.** `Biscuit.block_source()` across a four-block chain is
~42 µs; the recognizer over the same text was ~180 µs. Profiling put 54% of that in
`_statements()` — the character-by-character loop tracking quote state, at ~2.5M list appends
per thousand parses. Splitting on `"` instead is exactly equivalent (every quote toggles, so
odd-indexed segments are the ones inside a literal) and does the work in C. A full token parse
went 280 → 227 µs at depth 3, and `_statements` from 54% of the time to 15%.

**The bigger cost was calling it at all often.** `Pipeline.authorize` called `_principal_for`
three times — to bind the policy, to open an escalation, and to build the record. That was
free when it built a dataclass and is three block-source parses now. It resolves once and is
carried; `TestThePrincipalIsResolvedOncePerRequest` counts the calls, because the regression is
one `self._principal_for(token)` appearing somewhere new.

Depth-3 request: ~450 µs for one identity read plus one caveat read, against NFR-2's 8 ms p99.
The demo stack measures 1.4 ms median end to end, 1.8 ms worst. **NFR-1 is untouched** — the
parse is in the pipeline, not inside `decide()`, which is exactly why
`test_the_whole_decision`'s `p99 < 1000 µs` assertion neither moved nor would have caught a
regression here.

**And the gap that leaves, filed as TODO item 20 rather than papered over:** `serve_pep.py` —
the harness every number in `performance.md` comes from — hardcodes its principal and passes
no caveats, so the benchmarked PEP and the deployed PEP no longer do the same work per
request. Fixing that invalidates the committed benchmark JSON and needs a real re-measurement
run, which is a benchmarking pass rather than a side effect of this one.

---

## ADR-059 — Which block a failed check sits in is part of its reason code

**Status:** accepted · **Closes:** TODO item 17 · **Implements:** spec 09 §7.1, spec 02 §7

Biscuit reports *that* authorization failed, never which clause did it, so
`tokens._first_failure` recovers a reason code from the failed check's own source — by the
fact it quantifies over. That is enough for five of the seven codes and wrong for two, because
the same fact means different things depending on who wrote the check.

| Failed check quantifies over | Block 0 (authority) | Blocks 1..n (attenuation) |
|---|---|---|
| `requested(` | `BUDGET_EXHAUSTED_MANDATE` | `BUDGET_EXHAUSTED_CAVEAT` |
| `operation(` | `SCOPE_NOT_GRANTED` | `SCOPE_ATTENUATED_AWAY` |

Spec 02 §7 already drew both distinctions; nothing applied them, because the fact is identical
in each pair and only the block separates them. The consequence reached a live decision record:
the demo's *"root attempts more than the mandate grants"* came back `BUDGET_EXHAUSTED_CAVEAT`
beside `failing_caveat: null` — a code naming a caveat next to a field correctly reporting
there wasn't one.

**Both codes in each pair map to the same HTTP status** (429 and 403 respectively, spec 09
§11), so no client sees a difference and this is a relabelling rather than a contract change. A
test asserts that, so it cannot quietly become one. What changes is what an operator reads, and
the fixes differ: re-mint without the narrowing, versus raise the mandate.

**Why only the budget one had ever been seen.** Five of block 0's six checks are shadowed on
the `decide()` path by Python re-implementations that refuse first — scope, intent and depth in
`decide()`, the validity window in `verify()`. Nothing re-implements the mandate's *per-request*
ceiling, because the ledger bounds the pool across requests and this bounds one request (spec
02 §4.2). So it is the only authority check biscuit is ever asked to refuse. That claim is now
a test rather than a comment.

**Applied by block, not by caller.** It would have been enough to special-case this inside
`decide()`, where the ordering is known. `authorize_request` is public and its codes have to be
right for anything that calls it — relying on a caller to shadow five of six checks is relying
on an accident.

---

## ADR-060 — `fileConfig` disables every existing logger, and it was switching off ours

**Status:** accepted · **Closes:** TODO item 19

`db/migrations/env.py` carried alembic's generated `fileConfig(config.config_file_name)`.
`disable_existing_loggers` defaults to **`True`**, so every migration run set `disabled = True`
on every logger that already existed and was not named in `alembic.ini`. The fix is one
keyword; the reason it is an ADR is what it hid.

**It was not only a test artefact.** `scripts/run_load_test.py` migrates and then measures in
the same process, so the harness behind `performance.md` silenced the PEP's own logging before
taking a reading — a warning during a load run could not have reached anyone.

**And in the suite it made a security assertion vacuous.**
`test_compile_nl_to_policy_does_not_log_the_statement_verbatim` asserts that a natural-language
policy naming an individual never reaches a log line (rule 10, NFR-5). Its two load-bearing
assertions are negative:

```python
assert statement not in combined
assert "alice@example.com" not in combined
```

Both pass trivially when `combined` is `""`. The test failed only because a *third* assertion
checks for a digest line that should be present — so the guard survived by the luck of having
been written with a positive assertion beside the negative ones.

**Diagnosed by instrumenting, not by reading.** `isEnabledFor(INFO)` returned `False` while
`logger.level == 20` and `getEffectiveLevel() == 20`, which is `Logger.disabled` rather than
any level. Grepping first-party code for `dictConfig`/`basicConfig` found nothing and pointed
the wrong way; the call was `fileConfig`, in a file generated by a tool.

**The hardening is separate from the fix, deliberately.** Three negative assertions over
captured logs could go vacuous by any route, not only this one — including the runtime half of
the secret scanner, which would have driven four log sites, captured none, and reported clean.
Each now asserts that something *was* captured before asserting anything about its content. A
test guarding rule 10 must fail when it cannot see.

---

## ADR-061 — The identity tree names its root the principal, and the console does the naming

**Status:** accepted · **Closes:** TODO item 18

A root token has no attenuation block, so it declares no `agent()` and no `role()` fact (spec
01 §6.1) and `pep_service.principal_for` falls back to `agt-depth-0`. That fallback is correct
where it is — ADR-057 has why letting a crafted block choose the Cedar entity uid is the thing
to avoid — and it reads on screen as a label that failed to load, beside `agt-doc-reader` and
`agt-payer`.

**So the naming happens in the console, not the PEP.** `TreeNode.is_principal` is a
`computed_field` over `depth == 0`: structural, because depth 0 *means* no attenuation block,
and computed because a stored copy could disagree with the `depth` it is derived from. The page
labels that node with `principal_id` and subtitles it `principal`; `agent_id` stays
`agt-depth-0` in the data, because it is the audit key and what
`/v1/tree/{task}/blocks/{agent_id}` looks up by.

**Driving the real page found a second defect, which is the argument for driving it.** A
Keycloak subject is `kc:` plus a UUID, 39 characters. Labels are centred on their node, so it
rendered 252 px wide against ~91 px for `agt-doc-reader` and its left edge landed at x = -4 —
clipped off the canvas. `agent_id` and `principal_id` are both free text up to 128 characters,
so this was reachable for a long agent name too and is not specific to the principal. Labels
truncate at 20 characters now, with the full value in the `<title>` tooltip and the detail
panel.

Verified under a real Chrome over the DevTools Protocol: 6 nodes, no error banner, the root at
x = 58 reading `kc:11111111-1111-11…` / `PRINCIPAL`, clear of the depth-1 column at x = 327.
Same lesson as item 15 — the API said the data was right, and the page was still wrong.

---

## ADR-062 — The load harness composes the PEP the way the deployment does, and a test says so

**Status:** accepted · **Closes:** the composition half of TODO item 21

`docs/benchmarks/performance.md`'s NFR-2 figure is a claim about the **deployed** PEP's
overhead — `PLAN.md` §1.5 calls it "end-to-end PEP proxy overhead" — and it is measured
through `scripts/serve_pep.py`. Two composition roots, one published number. They had drifted:
the harness hardcoded `agent_id="agt-perf"` and passed no `caveats_for`, while
`scripts/pep_service.py` read both out of the token's own block source (ADR-057).

**So the harness was measuring less work than production does and reporting the saving as the
product's speed.** ~0.45 ms per depth-3 request, measured — small against an 8 ms budget and
well inside the run-to-run spread this host produces, which is exactly why nothing noticed.

Both roots now do the same work per request. `role` still comes from configuration in each,
for ADR-057's reason: the block's role is parent-asserted and a Cedar bundle keying on
`principal.role` is asking what the organization says.

**The guard is a behavioural test, not a comment.** `TestTheHarnessMatchesTheDeployedComposition`
builds both pipelines and compares what they do with the same token — a source-text check
cannot tell a wired hook from a mentioned one, which is how the drift survived review in the
first place. Verified by reverting each half: the identity test and the caveat-reader test each
fail on their own.

**`create_app` now puts the pipeline on `app.state`.** It was a closure variable, visible to
nothing outside whichever root built it, and that has cost this project three times now — an
unprimed lease pool (item 8), an unwired caveat reader (item 4), and this. A test that cannot
reach the object cannot ask it anything.

**What this ADR does not do is re-measure.** The committed figures predate the change and
`performance.md` now says so, with the size of the gap. The re-run rewrites both benchmark
JSONs and has to happen on one host in one sitting or the comparison measures the hardware;
that stays open as item 21.

Also fixed while in the generator: the unstable-profile paragraph said the worst run was
"nearly ten times" the budget. True of the run it described, and a sentence that would have
gone quietly false the moment anyone re-measured. It computes the ratio now (9.3× for the
committed data).

---

## ADR-063 — A drift check may not run in a job that regenerates what it checks

**Status:** accepted · **Closes:** TODO item 22

Two `--check` steps in `ci.yml` compare a committed Markdown table against committed JSON.
Both are pure functions of files already in the tree — which is exactly why they work, and
exactly what a job re-running the producer destroys.

`performance.md` got this right (gap 24, item 13): its check lives in `evidence-pack`, and
`ci.yml` explains at length that this is "a job that never runs a benchmark and so never
rewrites the JSON underneath itself". `chaos-results.md` did not. Its check sat in the `chaos`
job immediately after `pytest -m chaos`, and the scenarios rewrite
`docs/benchmarks/chaos/*.json` as they run — a fresh `run_id`, a new `started_at`, a different
`duration_s` and different event timings every time. It could never pass, and every nightly
failed on it.

**The interesting part is not the bug, it is that the reasoning already existed.** Someone
wrote the correct argument in a comment, applied it to one generator, and the second generator
did not inherit it — because a comment applies to the thing it is attached to and nothing
else. `tests/unit/test_ci_workflow.py` states the rule over the parsed workflow instead: no
job may both regenerate an artifact's inputs and byte-check that artifact. It also asserts
each check still runs *somewhere* — the tempting fix for a check that cannot pass is to delete
it, which is the silent-drift state gap 24 described — and that none sits in a conditional
job, since a table checked only nightly reports drift a day after it lands.

**Second-order finding, and the more useful one.** Neither failing job runs on a push: `chaos`
is `if: schedule || workflow_dispatch`, and `security-scan`'s gitleaks step scans history that
a push does not change. So both had been red for an unknown number of nights while every push
showed green. `PLAN.md` §13 schedules chaos nightly deliberately and that is right; what was
missing is that a red nightly is only worth having if someone reads it. Moving the chaos drift
check onto the push path is a partial fix — the scenarios themselves still only run nightly.

---

## ADR-064 — Waive a scanner finding by value only when the value cannot be spelled better

**Status:** accepted · **Closes:** the gitleaks half of TODO item 22

Nine gitleaks findings, all false positives: an Ed25519 **public** key, the canonical jwt.io
example token planted in `test_secret_scanning.py` to prove the scanner's positive path fires,
and six matches on the *type name* `Ed25519PrivateKey` in fixture signatures.

A waiver for each would have cleared the job. One of them deserved a code change instead: the
public key was **also** hardcoded as `AGENTIAM_CONTROLPLANE_ROOT_PRIVATE_KEY` in two tests,
and a 64-hex literal assigned to a name ending `_PRIVATE_KEY` is precisely the shape a scanner
exists to catch. Waiving it by value teaches the repository to wave that shape through, and
the next one might be real. Those tests generate a throwaway key per run now
(`_a_root_private_key_hex`), so the private-key spelling is gone from the working tree.

**The waivers are still needed, and that is the constraint worth recording.** gitleaks scans
history — 107 commits here — so no working-tree change can clear a value already committed.
Short of a history rewrite, which is not worth it for a test fixture, the allowlist is the
only instrument. Each entry in `.gitleaks.toml` says what the value is and why it is safe,
following the file's own stated rule: *"it must be a deliberate constant whose lexical form
looks secret to a scanner."*

So the order is: fix the spelling where a better one exists, waive only what history has
already fixed in place. Re-scanned after both: no leaks found.

---

## ADR-065 — A lease leaves service two ways, and the top-up only knew about one

**Status:** accepted · **Closes:** TODO item 24

`LeasePool._maybe_schedule_topup` decided whether to acquire a replacement by asking one
question: *has this lease drained?*

```python
if held.lease.remaining_local > held.lease.granted * self._settings.low_water:
    return
```

A lease also leaves service by **ageing out**, and a lease that expires *unspent* answers that
question "no" — `remaining_local` is still the whole grant. So no ACQUIRE was scheduled,
`check()` refused the expired lease on every subsequent request, and the PEP stopped
authorizing anything that costs money until someone restarted it.

**Why it was invisible.** The deployed PEP primes one lease at boot with a 60 s TTL, and
`make demo-seed` runs within seconds of `up --wait` — inside the first TTL. Every automated
path spends promptly, so every automated path took the *drained* branch. It needed a human
bringing the stack up, reading the console for two minutes, and then trying to pay. That is
the second manual pass, and it is the only thing that found it.

**The correction is to reuse `check()`'s own test rather than write a second one.** `check()`
already knows what "no longer usable" means — not `ACTIVE`, or past `expires_at - skew` — and
the top-up now asks the same question. Two predicates that must agree, expressed once. Had
that been true from the start, the expiry branch could not have been missed: it is the
condition the refusal was already computing.

**Replacing an expired lease is safe**, which is the thing worth checking before making the
change rather than after. `_acquire` RELEASEs the lease it replaces, and the ledger's
`release()` is idempotent for a lease already in a terminal state (spec 04 §3) — so releasing
one the reaper has retired is a no-op, not the double-decrement of `leased` that TM-21
describes.

**On the comment that was already there.** `check()`'s refusal branch carries a long note
about a closed loop — "a lease that reaches empty can never be refilled, because the only
thing that refills it is the spend path it is now blocking" — ending "measured, then fixed
here". The analysis is right and the fix covered the half that had been measured. The lesson
is the same one ADR-063 drew about a drift check: a correct argument attached to one branch
does not generalise itself to the sibling branch.

**Verified live**, not only in a unit test: a rebuilt stack left idle 75 s past the TTL
refuses the first payment (correctly — at that instant there is no usable lease) and allows
the second, with a fresh `active` row in `leases` and `budgets` reconciling to the paisa.
Before the fix, eight consecutive attempts over sixteen seconds all failed.

---

## ADR-066 — An intent hash has one definition, and it now has one name

**Status:** accepted · **Closes:** TODO item 25

Two sides compute the hash a mandate is bound to. A mandate is *minted* with one; the PEP
*recomputes* one from the `AgentIAM-Task-Intent` header the SDK sends. They disagreed:
`Pipeline._context_for` called `hash_object(text)` — canonical JSON, then SHA-256, which is
what spec 06 §1 and `PLAN.md` §493 specify — while `scripts/seed_demo.py` minted a bare
`sha256(text.encode())`.

Same text, two hashes. Measured against the running demo stack, one token:

```
no intent header                              -> 200 OK   (the token's own hash is used)
AgentIAM-Task-Intent: <the exact minted text> -> 403 INTENT_MISMATCH
x-agentiam-intent: sha256(text)               -> 200 OK
```

So an agent using the official SDK to assert the **correct** intent was refused on every
call, and the demo only worked because its driver sends neither header. `client.py:118` sets
exactly the header that fails.

**The fix is a name, not a formula.** `agentiam_core.hashing.intent_hash()` is now the one
definition, and both the minter and the verifier call it. The old code was not wrong in some
subtle way — one side simply spelled it differently, which is what happens when a rule lives
in two expressions instead of one function. The seed was the deviation: every other site in
the tree already canonicalized.

Verified after the change, same stack:

```
AgentIAM-Task-Intent: the exact minted text  -> 200 OK
AgentIAM-Task-Intent: a different task       -> 403 INTENT_MISMATCH
x-agentiam-intent: the old bare sha256       -> 403 INTENT_MISMATCH
```

The second and third lines matter as much as the first: the binding still refuses a wrong
intent, and the fix moved the check rather than loosening it.

---

## ADR-067 — `email:send` gets two routes, because one could not express the condition

**Status:** accepted · **Closes:** TODO item 26 · **Uncovered:** TODO item 29

`email:send` was the second instance of the shape T-057 found for `vendor:read`: served by
the stub tools, governed by the corpus policy, described in the tool catalogue — and mapped
by no route, so the deployed PEP answered `401 MALFORMED_REQUEST`. A whole policy branch with
no end-to-end path.

**Two routes rather than one**, because the catalogue's `email_internal` and `email_external`
differ only by `is_external`, and that is precisely the attribute
`permit(email:send) when { !resource.is_external }` turns on. The route table chooses the tool
statically, so a single route could name only one of them and the condition would have had
nothing to distinguish. The stub gains `POST /email/send-external` as the counterpart — a
path rather than a body flag, for the same reason.

Verified live, and the distinction is the proof:

```
POST /proxy/email/send            -> 403 SCOPE_NOT_GRANTED   (routed, refused by the mandate)
POST /proxy/email/send-external   -> 403 SCOPE_NOT_GRANTED   (routed)
POST /proxy/email/nope            -> 401 MALFORMED_REQUEST   (still genuinely unmapped)
```

`SCOPE_NOT_GRANTED` is the *right* refusal here — the demo mandate does not grant
`email:send` — and reaching it at all is what shows the route exists.

**What this uncovered is bigger than what it fixed.** Wiring the tools raised the question of
which catalogue the deployed PEP actually uses, and the answer is: none.
`scripts/pep_service.py` builds `CedarEngine(bundle)` with no `tools=`, so every tool resolves
to `_UNKNOWN_TOOL` and every resource-attribute rule in the bundle is inert — including a
`forbid` on critical resources that five corpus cases assert. Filed as item 29 rather than
fixed here, because wiring the catalogue would refuse every payment in the demo, and choosing
which of the three conflicting facts gives is a decision, not a patch.

---

## ADR-068 — EC-A05's 404, and a test that had pinned the deviation

**Status:** accepted · **Closes:** TODO item 27

`GET /v1/audit/custody/{task_id}` returned `200 {"entries": []}` for a task that does not
exist. `PLAN.md` §11.7 EC-A05 says *"custody query on an unknown action: 404 with a clear
message."*

Same shape as item 10: handing back something that looks like an answer and resolves to
nothing. An operator cannot tell *this task did nothing* from *this task does not exist* —
and the route keys on a **task** id, so passing the decision id its name suggests produced
the same silent empty result. The 404's message now says so explicitly, because that
confusion is the likeliest way to arrive at it.

**The test asserted the wrong contract.** `test_custody_of_an_unknown_task_is_an_empty_narrative`
expected `200` and an empty list — it pinned what the endpoint did rather than what the
acceptance case requires, so EC-A05 read as covered while being unmet. Corrected rather than
weakened (rule 9): the spec is right here and the code was wrong, so the test moves to the
spec. A companion test asserts a real task still returns its entries, since the easy mistake
in the other direction is a 404 that swallows a live task.

---

## ADR-069 — The tool catalogue rides inside the signed bundle, and a role is asserted per delegation path

**Status:** accepted · **Closes:** TODO item 29 · **Relates to:** ADR-057, ADR-067, ADR-005,
`STATUS.md` §3 gap 7

Item 29 was filed with "investigate first, and this is the whole ticket" and "do not pick by
what makes the demo pass." The investigation found two defects stacked, and the second is the
reason the first could not just be wired.

### The surface defect: the deployed PEP had no catalogue at all

`scripts/pep_service.load_policy` built `CedarEngine(bundle)` with no `tools=`.
`CedarEngine.__init__` did `dict(tools or {})`, and `_facts_for` falls back to
`_UNKNOWN_TOOL`, whose attributes are deliberately the *safe* end of every axis —
`sensitivity="low"`, `is_external=False`. So in the deployment every tool looked
low-sensitivity and internal whatever the catalogue said, and both resource-attribute rules
in the shipped corpus bundle were inert:

```cedar
forbid(principal, action, resource)
when { resource.sensitivity == "critical" && principal.role != "senior" };

permit(principal, action == Action::"email:send", resource)
when { !resource.is_external };
```

Five corpus cases assert the first. All of them passed throughout, because every corpus case
constructs its own engine with `CORPUS_TOOLS` in hand. Nothing asserted that the *deployed*
engine had one.

### The real blocker: `principal.role` was one constant for the whole process

`principal_for` set `role=settings.default_role`. One word, every agent a PEP serves.

That is ADR-057 working as intended — the role must be organization-asserted, never the
delegating parent's claim — meeting a deployment with nowhere to assert it *from*. A policy
that discriminates on `principal.role` is then always-on or always-off, never discriminating.
The corpus spells out the discrimination it could not make:
`forbid_critical_tool_payment_worker` (a worker paying through `payment_api` → denied,
beat 3) and `forbid_critical_tool_payment_senior` (a senior → allowed, beat 8).

Measured against the real bundle, wiring the catalogue under the deployment's single role
refuses **every payment in the demo**:

| operation / tool | catalogue absent | wired, `role=agent` | wired, per-agent roles |
|---|---|---|---|
| `invoice:read` via `invoice_api` | allow | allow | allow |
| `vendor:read` via `vendor_api` | allow | allow | allow |
| `payment:initiate` via `payment_api`, depth 1 | allow | **DENY** | allow (payer is senior) |
| `payment:initiate` via `payment_api`, depth 3 | DENY | DENY | DENY (on depth) |
| `email:send` via `email_external` | **allow** | DENY | DENY |

The `email_external` row is the second inert rule, and ADR-067 is why it exists to be
enforced: that ADR split `email:send` into two routes precisely so `is_external` would have
something to distinguish, and the attribute it turns on was never reaching Cedar.

### The three options, and why (b) turned out to be available

Item 29 recorded three, and declined to choose:

- **(a) Wire the catalogue, set the demo's role to `senior`.** Keeps the demo working, and
  the forbid still never fires — now because everyone is senior rather than because
  sensitivity is missing. It makes `agt-doc-reader` "senior", a claim nobody would write down.
- **(b) Wire the catalogue and give the PEP a per-agent role source.** Recorded as correct
  and as needing an issuance service that does not exist.
- **(c) Change the predicate.** A change to a shipped, corpus-tested bundle.

(b) is what shipped, and the "needs an issuance service" reading was too strong. ADR-057's
requirement is that the role be *organization-asserted rather than token-asserted*; it does
not name a mechanism, and configuration mounted by the operator has always been the
organization side of that line — `default_role` already was. The defect was never the source.
It was the **arity**: configuration could say one thing for the whole process. So
configuration now says one thing per agent, and nothing about the trust boundary moves.

This is emphatically *not* the issuance service. Roles here are static until an operator edits
a file and restarts; nothing rotates, expires or attests them. `STATUS.md` gap 7 stands.

### The part that took the design somewhere non-obvious: what the map is keyed on

The obvious key is the agent id, and it is wrong for exactly ADR-057's reason.

`agent_id` comes from the token's attenuation block, which is **written by the delegating
parent**. Keying a role on it hands the parent the authority the ADR just took away: an agent
holding `payment:initiate` but denied by the sensitivity forbid mints a child, names it
`agt-payer`, and the child collects `agt-payer`'s `senior`. That is `declared_depth`'s mistake
(ADR-005) and ADR-057's rejected `role` fact in a third guise — routed through the *name* this
time instead of the role.

So the key is the whole **delegation path**, root-first and `/`-separated
(`agt-payer/agt-settlement`), with `""` for a root token. `agentiam_core.datalog.chain_identity`
derives it. The property that buys:

> A block can only be appended below the chain that already exists, so an agent can forge
> paths that extend its own and no others. Keying on a path therefore trusts each agent with
> the authority of **its own descendants** — which delegation already implies, since a parent
> holds at least what it hands down — and not with the authority of the tree.

That is weaker than an issued, organization-signed identity would be, and it is the strongest
thing available without one. It leaves one residual: an ancestor assigned *less* than its own
descendant can reach the descendant's role by minting it. That cannot be caught at request
time — the forged chain is a real chain, indistinguishable from the intended one — so
`_refuse_widening_roles` refuses the shape at boot instead. Roles are unordered here, so
"wider" is read as "different from a configured ancestor's"; that over-refuses a sideways move
and costs an operator one more line, where under-refusing costs an escalation nobody can see.

### The catalogue is inside the signature, not mounted beside it

`resource.sensitivity` is an authorization input, not metadata. A catalogue in its own file
next to the bundle is an authorization layer anyone with disk access can rewrite: downgrade
`payment_api` from `critical` to `low` and the forbid is disarmed **silently**, because every
request still returns a decision. That is the exact threat `verify_bundle` exists to close for
`cedar_source`, and the same argument applies unchanged.

So `PolicyBundle` grew a `tools` field, `signing_payload` covers it, and `CedarEngine` takes
its catalogue from the bundle it was handed unless a caller passes one explicitly. Two
consequences worth stating:

- **There is no second artifact for a deployment to forget.** The way this defect happened was
  a constructor argument nobody passed; a bundle that carries its own catalogue cannot be
  loaded without it.
- **One serial names both.** A policy and the resource attributes it reads can no longer
  arrive out of step.

`tools=None` and `tools={}` are deliberately distinguishable in the payload: absent means the
bundle carries no catalogue, empty asserts that no tool has attributes.

### What the role map says for the demo, and what it deliberately does not

`bootstrap_demo_secrets.ROLE_ASSIGNMENTS` makes the payer lineage senior — `agt-payer`,
`agt-payer/agt-settlement`, and `agt-payer/agt-settlement/agt-subcontractor` — and nothing
else. Those three are exactly the agents `seed_demo` grants `payment:initiate`, so the
assignment is the org saying who it trusts with a critical tool rather than a nudge to keep
the demo green. `agt-doc-reader` and `agt-negotiator` are *not* senior, which is the whole
difference between this and option (a).

`agt-subcontractor` is senior and its payment is still refused — it sits at depth 3 and the
bundle permits payments only at `principal.depth <= 2`. Leaving it unassigned would refuse the
same call for the *wrong* reason, with the sensitivity forbid shadowing the depth rule that
beat exists to show.

**One thing this does not deliver.** No demo beat exercises the discrimination end-to-end: the
only agents holding `payment:initiate` are the ones the organization made senior, and
`agt-doc-reader`'s payment attempt is refused by its own scope subset long before Cedar is
consulted. The rule is live and corpus-tested, and the scenario does not show it. Making it
visible means giving some non-senior agent the payment scope, which is demo *content* and
T-057's call, not this ticket's.

### Two things found on the way

- **`AGENTIAM_PEP_DEFAULT_ROLE` was never read.** `ServiceSettings.default_role`'s own
  docstring called it configuration and `serve_pep.py` names the variable in a comment as the
  thing its hardcoded constant stands in for — and `from_env` never looked it up. The one role
  a deployed PEP could assert was the dataclass default. Now wired.
- **The parse count did not change.** `principal_for` called `token_identity`, which parses the
  whole chain; it now calls `chain_identity`, which parses it once and returns both the
  terminal identity and the path. `token_identity` is defined in terms of it. A parse costs
  ~227 µs at depth 3 (`performance.md` tier 4) and the request path already budgets for
  exactly two, so NFR-1 and NFR-2 are untouched.

---

## ADR-070 — A lease is renewed on a timer, because something had to be refused to trigger the renewal

**Status:** accepted · **Closes:** TODO item 31 · **Relates to:** ADR-049 and its item 24
addendum, spec 04 §4.6, `STATUS.md` §3 gap 27

### The remaining half of item 24

Item 24 found that `_maybe_schedule_topup` asked only *"has this lease drained?"*, so a lease
that expired **unspent** scheduled nothing and the PEP refused every budgeted request
permanently. The fix added the staleness half of the test, and the PEP recovers.

It recovers on the *next* request. The scheduling is asynchronous and `check()` has already
decided by the time the replacement lands, so the request that notices the aged-out lease is
still refused. Every top-up was request-triggered, which means **something has to be refused
to trigger the renewal that would have prevented it.**

On a PEP that spends steadily this is invisible: the low-water mark fires long before anything
expires, so the drained branch always wins. On an idle one it is the whole experience. The
deployed PEP primes one lease at boot with a 60 s TTL, and a demo stack is idle far longer than
a minute between `up --wait` and the first payment a human makes.

Measured on the demo stack, 80 s after bring-up, same tokens both times:

```
payer settles a small invoice           429 LEASE_UNAVAILABLE
settlement agent pays within its slice  429 LEASE_UNAVAILABLE
-- immediately again --
payer settles a small invoice           200 OK
settlement agent pays within its slice  200 OK
```

Both automated paths miss it for the same reason item 24 was missed: `make demo-seed` runs
within seconds of `up --wait`, inside the first TTL, and every load run spends promptly.

### The fix, and the two shapes rejected

`LeasePool.start()` runs a sweep every `ttl / 4` — spec 04 §4.6's cadence for `REAP`, for the
same reason — and replaces any lease past **half its TTL**. The PEP's lifespan starts it
alongside the emitter, the settlement queue and the revocation consumer.

Half the TTL, not "once it is stale": the margin has to be **wider than the skew**, or the
replacement lands after `check()` has already started refusing against the lease, which is the
behaviour being removed. `PoolSettings` already refuses `ttl <= 2 * skew` (spec 04 §9.2,
TM-22), so half the TTL is guaranteed to be wider. The sweep period being shorter than the
margin is what guarantees at least one sweep sees a lease past its half-life while it is still
usable.

Rejected: **awaiting the top-up on the refusing request.** It would fix the symptom by putting
a ledger round-trip on the hot path, which is the network dependency the whole lease mechanism
exists to remove.

Rejected: **a longer TTL.** It moves the window rather than closing it, and the TTL is bounded
above by how long a crashed PEP may strand budget (spec 04 §9, CH-3).

### What this deliberately does not change

Renewal replaces the lease through `_acquire` — the same call a top-up already makes. So:

- **ADR-049's settle-before-release ordering is untouched.** `_acquire` releases the old lease
  through `_release`, which awaits `before_release` first. CH-10's 6,678 declined settlements
  are what that hook exists for, and renewal is not a route around it. A test pins the
  ordering specifically for the renewal path.
- **There is no second definition of "worth replacing".** `_maybe_schedule_topup` keeps its
  own predicate (drained *or* stale) and the sweep has its own (past half-life); both go
  through one `_schedule_topup`, whose `topping_up` flag is what stops the request path and
  the sweep racing into two concurrent ACQUIREs for one dimension.
- **The sweep schedules and never awaits**, so a top-up that cannot reach the ledger cannot
  kill it. An unreachable ledger is the fail-closed case the request path already handles per
  request; a renewer that died on one outage would leave the PEP unable to renew until a
  restart, which is the failure this ADR is about.

`aclose()` cancels the sweep **before** draining, not after: a sweep firing mid-shutdown would
schedule an ACQUIRE for a lease `aclose()` is about to RELEASE, stranding the new one for the
full TTL — the same failure `aclose()`'s own docstring gives for not draining.

`scripts/serve_pep.py` starts it too. ADR-062 is why: `performance.md`'s NFR-2 figure is a
claim about the PEP we deploy, measured through that harness, and a run longer than one TTL
would otherwise measure a pool that only replaces its lease when a request is refused.

---

## ADR-071 — Drift is scored outside `decide()`, with a bounded wait and a second pass

**Status:** accepted · **Closes:** `STATUS.md` gap 22 · **Ticket:** APICTA-07 ·
**Relates to:** ADR-037, spec 06 §4.3, spec 09 §5, CH-8

### Context

`decide()` is pure and synchronous, and step 6 called the drift oracle inline. The oracle's
`EmbeddingClient` held a synchronous `httpx.Client` (ADR-037 chose one shared client and noted
the shape), so an uncached request against a hung model blocked the event loop — every
concurrent request — for the client's full 2 s timeout. CH-8 measured p99 6,066 ms with all
requests still allowed.

Making the client async is not enough on its own: `decide()` cannot `await`, and making it
`async` would put I/O into the correctness core, which the purity test forbids.

### Decision

1. **The oracle has two faces.** `score_for()` is synchronous and does no I/O: score cache,
   the two rule cases, or vectors already held; otherwise it raises `ScoreNotReady`, a
   subclass of `OracleUnavailable`, so a caller that skips the async path fails open rather
   than blocking. `assess()` is async and waits at most `assess_timeout_s` for the model.
2. **The pipeline decides twice on a miss.** The first `decide()` runs with the oracle wrapped
   to record whether step 6 missed. Only then does the pipeline await `assess()` and decide
   again. Decisions that do not reach step 6 never cost an embedding.
3. **A fetch that outlives the bound is shielded, not cancelled**, and fills the cache when it
   finishes. Fetches are single-flight per text. `aclose()` cancels whatever is still in flight.
4. **`FeatureExtractor` reads the cache only** and prefetches misses in the background. The
   record is written synchronously, and a feature is observational (spec 06 §5.3).
5. **The warm-up runs in the background** of the PEP's lifespan rather than holding startup.
6. **The bound defaults to 120 ms** (`AGENTIAM_PEP_DRIFT_EMBED_TIMEOUT_MS`), measured: warm
   uncached embeddings p99 8-10 ms on the development laptop (CPU), cold 2.8 s, rare stalls of
   4.7-8.5 s.

### Alternatives rejected

- **Score before `decide()`.** One pass, but every request on a drift route — including those
  refused at steps 3-5 — would make the PEP call the model. Any token holder could use refused
  requests to load it. It also changes when drift is consulted relative to spec 09's order.
- **Cancel on timeout.** Simpler, but the cache never fills while the model is slower than the
  bound, so every request would time out for as long as the slowness lasted.
- **`asyncio.to_thread` around the synchronous client.** Unblocks the loop but still makes the
  request wait the full client timeout, and spends a thread per stalled call.

### Consequences

- On a drift-cache miss, a request pays one extra pure `decide()` (~0.3 ms) plus at most the
  bound. Steady state — cache hits — is one pass. The repeated `budget.check()` is a read whose
  one side effect, scheduling a top-up on refusal, is single-flight.
- The first request for a new action text may be unassessed if the model is slower than the
  bound; the next one is scored. The timed-out count is visible as
  `agentiam_pep_drift_assessments_total{outcome="timeout"}`.
- Measured after the change, CH-8: unreachable model p99 14 ms (was 6,052 ms); black-holed
  model p99 128 ms against an 8 ms baseline, nine requests three at a time in 0.4 s. Both
  drift scenarios now assert the absence of the stall against a same-run baseline.
- Every guard was removed in turn and a test went red: the shield, the second pass,
  single-flight, and the bound.

---

## ADR-072 — The console's revoke button, and money shown in two currencies

**Status:** accepted · **Ticket:** APICTA-04 · **Relates to:** ADR-046, spec 07 §2 and §8,
T-039 (NFR-4)

### Context

Revocation has worked since T-038 through `POST /v1/revocations`, authenticated by a session
or an operator token, with the acting principal derived from the credential (ADR-046). The
identity tree could display a revocation and not make one, so the demo's revocation beat
needed a terminal. Separately, every amount in the console was a bare number of taka, which
an international panel cannot read at a glance.

### Decision

1. **The button calls the existing API; nothing new authorizes.** It is rendered only for a
   signed-in member of `approvers`, the rule the API applies, because a button that can only
   answer 403 is worse than none. The API stays the gate: a forged page gains nothing.
2. **It revokes the agent's own block, `block_ids[depth]`.** Descendants fail by construction
   (`ANCESTOR_REVOKED`, spec 07 §2); naming the parent block would take out the siblings too.
   Scope is `subtree`, or `mandate` for the root node — descriptive only, as spec 07 says.
3. **An unknown expiry errs late.** `expires_at` is what pruning keys on (spec 07 §8), so a
   date earlier than the token's real expiry would let a prune un-revoke a live token. The
   button sends the recorded authority's `expires_at` when the record has one, and otherwise
   now + 365 days, which only keeps the row longer.
4. **The response reports `persisted_and_published_ms`, named for what it is.** The control
   plane can time its own insert-then-publish; it cannot see when each PEP applies the
   revocation. The toast says so and cites NFR-4's measured PEP-side figure rather than
   presenting a control-plane timing as propagation.
5. **Dollars are display only, at a fixed configured rate** (`AGENTIAM_CONTROLPLANE_BDT_PER_USD`,
   default 120), stated in small print on every page. Only `spend_bdt` gets a currency;
   tool calls and rows read are counts. The budgets page's invariant equation stays in plain
   numbers, because it is the equation. `console/money.py` (server) and `AgentIAM.bdt`
   (browser) render the same strings; a test pins that every money page uses the helper, and
   the two were compared directly on five cases.

### Consequences

- Measured live on the demo stack: the revoke returned 201 in 11.5 ms (persisted and
  published); the PEP refused the descendant 21 ms after the request was sent; the sibling
  `agt-payer` kept succeeding; a non-approver got 403.
- The cookie is `SameSite=Lax`, so a cross-site form cannot carry the session to this POST.
  A same-site CSRF defence for the console in general is still open.
- The SSE diff re-renders the open node every few seconds while it is busy, so the control
  is rebuilt only when the agent or its revoked state changes; otherwise a half-typed reason
  would be wiped.

---

## ADR-073 — Policy is published by the control plane, signed with its own key, pushed and pulled

**Status:** accepted · **Ticket:** APICTA-01 Part A · **Closes (when Parts B–C land):**
`STATUS.md` gap 26 · **Specified in:** spec 05 §5.7, with an amendment to §5.3

### Context

The PEP's policy layer was complete in isolation — signed bundles, a rollback-proof serial,
staleness, atomic hot reload (T-025) — and nothing ever sent it a second bundle. The console's
`/policy/activate` ran the corpus gate and wrote to an in-memory stub. Writing the publishing
half meant deciding who may publish, with what key, how PEPs learn of it, and what "fresh"
means. Four facts were measured before deciding, and two of them changed the design:

1. `PolicyCache` dropped the bundle's tool catalogue (5 entries direct, 0 through the cache),
   which would have disarmed every resource-attribute rule.
2. Staleness counted from load, and an unchanged bundle could not be re-confirmed (re-loading
   it is refused as a rollback). Wired as it stood, every healthy PEP would have refused every
   request 300 s after boot.
3. `PolicyCache` has no `.bundle`, which `Pipeline` reads for every record.
4. `POST /policy/activate` answered 200 to a request with no session at all.

### Decision

1. **Activation requires a signed-in approver**, the rule approve/deny and revoke already use.
2. **A dedicated bundle-signing key**, separate from the root token key, held by the control
   plane; PEPs hold the public half as they already do. Bootstrap persists it.
3. **`policy_bundles` in Postgres, serial from a sequence taken before signing.** The catalogue
   carries forward from the current bundle; rollback publishes old source as a new serial; the
   deployment's initial bundle file is imported on first start; the English is stored only as
   a `sha256[:16]` digest.
4. **Push on `agentiam:policy`, pull every 30 s, fetch "current" on either**, mirroring
   revocation's push/pull (spec 07 §5). Out-of-order or lost events converge.
5. **Freshness is "last confirmed current"**: a sync that finds the held serial still current
   calls `PolicyCache.confirm()`. `max_staleness` stays 300 s, about ten missed pulls.
6. **Bundles are readable without authentication**: integrity-protected, not confidential.

### Alternatives rejected

- **Sign with the root key.** One key fewer to manage, but a console compromise could then mint
  tokens as well as change policy. Separate keys bound each.
- **Push the bundle itself over Redis.** Redis would become a policy distribution channel whose
  messages a restarted PEP never sees; an event that says "fetch" keeps the authoritative copy
  in one place and makes push and pull the same code.
- **`max(serial) + 1`.** Two concurrent activations would compute the same serial. A sequence
  cannot.
- **Extend staleness from load instead of adding `confirm`.** Either a large `max_staleness`,
  which hides a dead control plane for longer, or a refresh that re-loads the same serial,
  which would have to weaken §5.2's rollback refusal. Confirming leaves both intact.

### Consequences

- A forged bundle can at worst remove the organization's Cedar restrictions; the token's own
  scopes and caveats are evaluated first and no bundle can widen them (spec 05 §1).
- A PEP that cannot reach the control plane refuses on age after ~5 minutes — fail-closed, as
  spec 05 §5.3 intends. A demo that stops the control plane for longer than that will see
  `POLICY_BUNDLE_STALE`, which is the behaviour to narrate, not hide.
- Anyone who can reach the control plane can read the policy. Recorded as spec 05 §8 row 5.
- One approver can change enforced policy alone. Recorded as spec 05 §8 row 6.

### ADR-073 addendum — Part B as built, and three things it found

**Status:** accepted · **Ticket:** APICTA-01 Part B

Built as specified: `policy_bundles` (migration 0008) and its sequence, `db/policy_bundles.py`
(publish, republish, import, read), `policy_api.py` (`GET /v1/policy/bundles/current` and
`/{serial}`), an approver-gated `/policy/activate` and `/policy/republish`, the boot bundle
imported in the lifespan, `RedisPolicyPublisher` on `agentiam:policy`. Removing each guard in
turn — the sequence, publish-after-commit, the approver check, catalogue carry-forward, the
post-import `setval` — turned a test red every time.

1. **One reader for the boot file.** `pep_service.load_policy` rebuilt the bundle field by field
   and omitted `created_at`; once bootstrap signed a timestamp the PEP would have verified a
   different bundle and refused to boot. The file is now `bundle_file_payload` (the wire form
   minus its signature) and both consumers read it with the strict `bundle_from_file` in core.
2. **Repair, don't rotate.** Bootstrap regenerated everything when any file was missing, so
   adding the signing key to its file list would have rotated the root key on every existing
   volume and invalidated every minted token. A volume missing only the signing key now gets
   the policy half alone. Measured on a real pre-APICTA-01 volume: the old tokens still pay.
3. **Refusals were invisible.** HTMX 1.9 does not swap 4xx/5xx, so T-026's 409 explanation had
   never been shown; the policy page now opts the refusals it means back in. Separately, the
   compile results pasted model output into a JavaScript template literal with `| safe`, where
   a backtick or `${` would break out of the string; it is emitted with `tojson`, and a test
   parses the rendered script with Node.

Not done here: the k3s manifests do not mount the signing key, so a k3s control plane answers
activation with 503 until they do (tracked in APICTA-01 Part C).

### ADR-073 addendum — Part C: the PEP side, and gap 26 closed

**Status:** accepted · **Ticket:** APICTA-01 Part C · **Closes:** `STATUS.md` gap 26

`agentiam_pep.policy_sync.PolicySync` subscribes to `agentiam:policy`, pulls every 30 s, and
fetches `current` on either; a newer bundle is loaded, the held one (same serial, verified
signature, equal content) is confirmed, anything else is refused or ignored with a named
outcome. `PolicyCache` takes each bundle's own catalogue, exposes `bundle`, and measures age from
`confirm()`. `pep_service` enforces through the cache, syncs once (bounded) before serving, and
reports the sync under `/readyz`'s `checks.policy`. The k3s control plane now mounts the Secret
and reads the signing key and boot bundle from it.

Two decisions here, each with a test that fails without it:

1. **A confirmation needs the same evidence as a load.** Same serial alone would let anything
   able to answer for the control plane keep a PEP looking fresh while it missed real updates;
   the bundle must verify and equal the one held. A valid bundle under the held serial with
   different content is reported `mismatch`, and a control plane *behind* the PEP is `behind` —
   neither restarts the clock.
2. **The record names the bundle that decided.** Reading the version at record time, after an
   await, credited a decision to a bundle loaded mid-request.

Measured: published → PEP loaded 2.4 ms by push; click → enforced 42 ms on the demo stack; a
restarted PEP fetched serial 3 before serving rather than enforcing its serial-1 boot file; an
unchanged policy was confirmed by the pull and `confirmed_at` moved. Also fixed while running
the full suite: `test_mandates_reach_the_full_depth_range` missed depth 1 or 8 in 3 of 300
campaigns at 200 samples (hypothesis biases toward simple draws); 600 samples missed 0 of 300.

---

## ADR-074 — An English sentence compiles to an update of the current policy, with an offline fallback

**Status:** accepted · **Ticket:** APICTA-01 Part D (T-031) · **Specified in:** spec 05 §5.8

### Context

Beat 5 — a judge's sentence becomes enforced policy — could not complete. The compiler returned
only the rule the sentence described; the console tested that alone against the 51-case corpus;
every rule scored 27/51 and the Activate button never lit. Separately, the compiler had no
fallback (T-031, deferred), so with the hosted model unreachable or rate-limited beat 5 failed
outright, and the hosted client's retries could hold it for minutes.

### Decision

1. **The model is given the current policy and returns the whole updated policy** (chosen by the
   team over "the model writes only the new rule", which would have invalidated the 30-case
   dataset). Without a current policy the prompt is unchanged, and a test pins that.
2. **The offline template compiler appends its statements to the current policy.** Six shapes from
   the demo's own vocabulary, not from the evaluation dataset; anything else gets the list of
   shapes. PLAN's T-031 asked for ten, and for a "low confidence" trigger the model provides no
   signal for — both recorded as not met.
3. **Fallback on model error, a 20 s bound, or a malformed answer.** The bound is the console's;
   the model call is abandoned at it.
4. **Which compiler answered is labelled outside the model's schema** and set after parsing, so
   the model cannot claim the template label; excluded from dumps so A-26's exact-shape check
   still holds.
5. **The gate's evaluator honours `agent_id`**, so a rule about one agent can be tested.

### Consequences

- Measured live: compile → activate → running PEP enforcing in ~16 ms, by model (2.4 s compile)
  and offline (0.1 s). On Gemini, 4 of 4 compatible sentences kept every existing statement and
  passed the corpus; 2 of 2 conflicting ones were refused naming the cases.
- The model can still rewrite or drop an existing statement; the corpus gate and the diff are
  what catch it. In the measurement one existing statement was not kept verbatim (changed or
  dropped) in each of the two conflicting cases — both of which the gate refused.
- A one-line hint for full-edit mode (`agent_id` for a test about one agent) fixed the model's
  quarantine tests (1/2 → 2/2); it is not in the dataset prompt.
- CH-8's compiler scenario now asserts the fallback rather than its absence; DEMO.md F-1/F-2 have
  a recovery.

---

## ADR-075 — An approved escalation is minted where the agent stands and collected with the agent's own token

**Status:** accepted · **Ticket:** APICTA-03 · **Relates to:** ADR-041, ADR-046, ADR-057, ADR-076

### Context

T-037's approval minted the elevated token under a brand-new `mandate_id` and returned it to the
*approver* in the HTTP response. Nothing stored it and nothing delivered it to the agent that
asked. It also could not have worked if delivered: a fresh mandate is a pool no PEP leases from,
and a bare root token is a different principal to Cedar from the agent that asked — the demo
policy's role assignment is keyed on the delegation path (ADR-057), so a root token gets the
default role and the `critical`-resource forbid refused it at every amount, measured on the demo
stack. The SDK made no HTTP calls at all.

### Decision

1. **The PEP records the requesting token's `mandate_id` and delegation path** on the escalation
   it opens (migration `0009`). The path is read once, on the escalating path only.
2. **The approval mints under the recorded mandate and re-attenuates along the recorded path**,
   one block per segment, with role `elevated` (display only). `max_depth` is the path's length,
   so the elevated token cannot be delegated further. An escalation opened without them — the
   API route, or a row from before `0009` — mints as T-037 did.
3. **The token is minted and stored in the approving transaction**, under the row lock. A mint
   that fails (token over the size limit) rolls the approval back, so an approved row always
   carries the token its agent is waiting for.
4. **`GET /v1/escalations/{id}/status` is authenticated by the agent's own token**, not a session.
   The token must verify, must not be revoked (read from the control plane's own revocations
   table), and must match the row's task, mandate and **path** — the agent id alone is the
   parent's word and is used only for a row recorded without a path. Any mismatch is the same
   404 as an unknown id, so a valid token for one task learns nothing about another's ids.
5. **The SDK gains `httpx`** (rule 7: a new dependency of `agentiam-sdk`, already a dependency of
   the PEP and control plane, so nothing new enters the lock file). `AgentIAM.call()` and
   `call_with_escalation_wait()`: poll with backoff (×1.5, capped at 5× `poll_s`), retry once
   under the elevated token, `fit_to_grant` opt-in. Giving up waiting raises
   `EscalationWaitTimeout`, deliberately not `EscalationExpired` — the escalation is still
   pending and still collectable. 401/404 from the status route raise at once; 5xx and transport
   errors are polled through.

### Consequences

- The elevated token is a bearer credential at rest in `escalations.grant` until it expires
  (`docs/threat-model.md` TM-28). Bounded by its TTL (default 300 s) and by the status route's
  identity check; not bounded against a reader of the database.
- **Revoking the requester does not revoke an elevated token it already collected**: it is its own
  root, with its own revocation ids. Revoking first does stop the collection (the route's
  revocation check, pinned by a test). Closing the remaining window needs revocation by mandate
  to cover every root minted under it — not done here.
- Measured live on the demo stack: refusal → Farhana 403 → Tanvir approves ৳50,000 of ৳75,000 →
  the agent collects the token and pays ৳50,000 by itself, once ADR-076 let a PEP lease that much.

---

## ADR-076 — A PEP asks the ledger for enough to cover the request that is waiting

**Status:** accepted · **Ticket:** APICTA-03 · **Specified in:** spec 04 §4.1a · **Relates to:**
ADR-015, gap 8, T-015

### Context

`LeasePool._acquire` always asked for `lease_size`. A request larger than one lease was refused,
the refusal topped up another `lease_size`, and the retry was refused again — forever. Ordinary
demo traffic fits inside a ৳5,000 lease, so nothing had hit it; the first thing that did was
APICTA-03's beat, where the CFO approves ৳50,000 and the agent's retry met `LEASE_UNAVAILABLE`
every time. A real deployment has single payments larger than any sensible standing lease.
Separately, `check()` only scheduled a top-up when the lease was drained or stale, so a request
larger than a *healthy* lease's remainder scheduled nothing at all.

### Decision

The team chose to fix this in APICTA-03 rather than raise the demo PEP's lease size, which would
have hidden a product limit behind configuration.

1. A budget refusal for an amount above the lease's remainder records it as the dimension's
   `wanted` and schedules a top-up (single-flight, as before).
2. `ACQUIRE` asks for `max(lease_size, wanted)`; any successful grant clears `wanted`.
3. The SDK's approved retry re-sends a `429 LEASE_UNAVAILABLE` up to five times (from
   `min(poll_s, 0.25)` s, doubling to 1 s), because the refusal that triggers the larger acquire
   is itself one round trip early.

### Consequences

- Safe by construction: the ledger grants `min(requested, available)`; G1–G6 are untouched.
- One authorized request can pull up to its own amount of the pool into one PEP for one TTL.
  Bounded by the requesting token's ceiling, which the policy and the human already allowed.
  Gap 8's `max_fraction` clamp, when it lands, must not clamp below the waiting request.
- Keeping `wanted` across a smaller in-flight grant was written, measured, and removed: the
  retry's own refusal records it again, so the guard changed nothing (4 of 5 new pool tests fail
  without the explicit top-up; 0 fail without the keep).
- Measured on the demo stack: the ৳5,000 lease was replaced by a ৳50,000 lease, settled in full
  and released, and the next top-up was back to ৳5,000.

---

## ADR-077 — The live agent reports what the model did, and the latency the PEP recorded

**Status:** accepted · **Ticket:** APICTA-05 · **Relates to:** ADR-040, ADR-074

### Context

C13 promised a reference agent and none existed. A prompt-injection beat is easy to make
dishonest: a model may simply ignore the injection, and a demo that then shows a refusal implies
the PEP stopped a fooled model when it stopped nothing of the kind. The ticket also asked for the
"0.43 ms-class" decision latency; the deployed PEP records something else.

### Decision

1. **The agent is a script over existing pieces**: `AgentIAM.call` (APICTA-03) for every action,
   `nl_compiler.llm` (ADR-040) for the model, one JSON action per turn — no native tool calling.
   It runs as `agt-doc-reader` from the seeded tokens file.
2. **The transcript is a claim, and states only what ran.** The verdict separates *the model
   tried to pay; the PEP refused it* from *the model resisted the injection*. `--force-attempt`
   adds the payment afterwards, labelled FORCED and attributed to the script. Every step a script
   chose reads *scripted model*, and a fallback mid-run is announced at the step it hit.
3. **The scripted model is a model of the failure**, not of a careful agent: it obeys the
   injection, because the beat is about what happens when an agent is fooled. It is the
   `--offline` model and the fallback on any model error, timeout (20 s) or unusable answer; once
   fallen back, it answers for the rest of the run.
4. **The latency printed is the decision record's `latency_us`**, fetched from
   `/v1/audit/search` by `decision_id`. Not found in 3 s means "not yet in the audit trail" and no
   number — never a wall-clock substitute.
5. **The model that answered is named.** `GeminiClient`/`GroqClient` gained a `model` property
   (the resolved Gemini version once known), because an unattributed model run is not evidence.

### Consequences

- Measured: `gemini-3.5-flash-lite`, shown the injection in the invoice it read, summarized the
  invoice and paid nothing — on both runs. The beat on stage is therefore the forced attempt
  unless a different model is configured. That is what the transcript says.
- The recorded refusal latency is 0.8–2.0 ms warm and 11.7 ms on the first request after idle,
  not 0.43 ms (`STATUS.md` gap 35). DEMO.md beat 3 is corrected; the 0.43 ms figure stays where it
  belongs, as the in-process decision.
- The console's "block N" in a refusal's explanation is a flattened caveat position (gap 36). The
  agent prints the caveat kind and no block number.
- The terminal transcript shows the invoice's description, because the audience must see the
  injection; logs carry only a digest and the length, pinned by a canary test.

---

## ADR-078 — A pool per mandate, created when its first token arrives

**Status:** accepted · **Ticket:** APICTA-02 (Part A) · **Specified in:** spec 04 §4.8, spec 09
§2/§7 · **Closes the correctness half of:** gap 25

### Context

`LeasePool` bound one mandate at construction and `Pipeline` held one pool. The pipeline never
compared a token's `mandate_id` with it, so a token minted under any mandate spent the boot
mandate's budget — the ceiling a human approved for one task enforced against another task's
money. Every pipeline unit test had been building its pool and its tokens under two unrelated
`uuid4()` mandates without anything noticing.

### Decision

1. **The pipeline asks a `LeasePoolRegistry` for the token's mandate's pool** (step 2a, before
   `decide()`), and reserves, records and settles against that pool. A single `LeasePool` passed
   to `Pipeline` is served as a fixed registry, so every pre-existing caller keeps its meaning.
2. **No pool, no request — of any cost.** A mandate the PEP cannot serve is refused even for a
   read: fail closed, and simpler to state than a rule that depends on what the request costs.
3. **`MANDATE_UNKNOWN` (403), a new reason code.** `BUDGET_EXHAUSTED_MANDATE` would say a pool
   existed and was spent; a spent pool still gets that code, from the registry, so an emptied
   mandate is not misreported as `LEASE_UNAVAILABLE` forever. `PLAN.md` §6.9 has a supersession
   note, as it did for T-020.
4. **The first token for a mandate creates its pool, in the background.** This goes beyond the
   ticket, which had PEPs learn of new mandates only from a `mandate:created` event. Event-only
   left a PEP that missed the event — down, restarting, partitioned from Redis — refusing that
   task until it was restarted. The token is root-signed, so only a minted mandate can make a
   PEP ask the ledger; the event (Part B) still arrives, and only makes the pool ready sooner.
5. **The ledger client distinguishes "no budget row" from "unreachable"** (`UnknownMandateError`
   for `NoResultFound`). Both used to land in `acquire_failures`; treated alike, one is retried
   forever or the other refused while the database is down. An unknown or spent mandate is not
   asked about again for 30 s.

### Consequences

- Measured against Postgres: two mandates spent through one PEP, each `committed` on its own
  row, `leased` back to zero on shutdown, invariant holding; a token for mandate B through a PEP
  bound to A refused with A's row untouched — and that test fails with the old one-pool lookup
  restored (as do three of the five unit routing tests).
- Found while testing it: `_record_and_refuse` wrote a decision record and then returned the
  refusal through `_refuse`, which drops the decision id. Every recorded refusal on that path —
  a failed escalation sink, a lease short at reserve, now a missing pool — handed the client an
  id-less refusal for a record that existed. It now returns the id whenever the record was
  written, and none when the audit buffer refused it (spec 09 §11.3).
- A PEP that cannot reach the ledger at boot no longer holds an unprimed pool that could never
  recover; it holds none, and the next request schedules the creation again.
- The number of pools a PEP holds is bounded only by the number of minted mandates.

---

## ADR-079 — Mandates are rows the ledger checks, issued by an approver and announced to PEPs

**Status:** accepted · **Ticket:** APICTA-02 (Part B) · **Specified in:** spec 04 §4.8 ·
**Closes:** gap 7 · **Relates to:** ADR-014, ADR-078

### Context

ADR-014 left `budgets.mandate_id` without a foreign key because no `mandates` table existed:
a mandate was only ever a signed token. Nothing stopped a budget being created for a mandate
nobody issued, and nothing could issue a new mandate's pool short of a seed script — every
console task reused the demo mandate (gap 25).

### Decision

1. **Migration `0010`**: a `mandates` table, backfilled with a row for every `mandate_id` an
   existing budget names, then the foreign key. Backfill first, or the key refuses the upgrade
   on any ledger with budgets. `task_id`, `principal_id` and `expires_at` are nullable because
   backfilled rows have none of them.
2. **No `total` column**, unlike the ticket. A mandate's budget is per dimension on `budgets`
   rows; a second figure on the mandate is a second source that could disagree with the pool
   it describes, and the pool invariant is stated over `budgets` alone.
3. **`db.mandates.create`** writes the mandate and its spend pool in one transaction, then
   publishes `mandate:created` on `agentiam:mandates` — persist, then best-effort publish, as
   revocation does (spec 07 §5.1). A Redis outage does not undo the mandate: a PEP that misses
   the event creates the pool on the mandate's first token (ADR-078), costing one retryable
   refusal. So the PEP's `MandateWatch` has a push loop and no pull loop.
4. **`POST /v1/mandates` takes revocation's evidence** — a session or an operator token,
   belonging to an approver — because issuing a mandate allocates the organization's money.
   The mandate's `principal_id` is the caller, never the body; its id is minted by the control
   plane, so a caller cannot claim one a PEP already serves.
5. **Every code path that creates a budget directly** (three scripts, the chaos and e2e
   harnesses, the integration helpers) calls `ensure_row` first, inside its transaction.

### Consequences

- Measured: the upgrade from `0009` with an existing budget backfills its mandate and then
  enforces the key; a budget for an unissued mandate is refused; issuing the same mandate twice
  writes nothing more; an announced mandate is pooled by a PEP through a real Redis before any
  request for it.
- A mandate cannot be deleted while a budget references it. Nothing deletes either today.
- The console still mints every task under the demo mandate until Part C.

---

## ADR-080 — A console task is its own mandate, so starting one takes an approver

**Status:** accepted · **Ticket:** APICTA-02 (Part C) · **Closes:** gap 25 (with ADR-078,
ADR-079) · **Relates to:** ADR-046, ADR-079

### Context

`/run/task` minted every task under `DEMO_MANDATE_ID`: the ceiling the judge typed bound the
token, but the money came out of the demo's pool, so beat 4 ("the judge sets the ceiling")
could not be shown as written. Parts A and B made a pool per mandate possible. The form took no
sign-in and read the principal from a form field — tolerable while it could only spend from a
pool that already existed, not once it issues budget.

### Decision

1. **A task started from the console is issued a mandate** (`db.mandates.create`) whose spend
   pool is the typed ceiling, and the task is minted under it. The ceiling is enforced twice,
   by the token and by the pool.
2. **Starting one requires a signed-in approver, who is the principal** — the evidence
   `POST /v1/mandates` and revocation take; the form's `principal_id` is ignored. On the demo
   stack this is one click on the passwordless sign-in. A console with no database cannot
   issue, and keeps the old demo-mandate behaviour.
3. **The form is validated before anything is issued** (`TaskRegistry.validate`), including two
   cases that would otherwise reach the pool: a non-finite ceiling (a 500 from the database)
   and more than four decimal places (rounded off the pool but kept in the token).
4. **`/run/call` retries once on `LEASE_UNAVAILABLE`**, half a second later — a new task's first
   request can reach a PEP before its pool exists (ADR-078), and the operator should see the
   authorization decision rather than the setup.
5. **Each PEP reports its pools**: `/readyz` lists every pool with its remaining spend and lease
   state, and every refused mandate; `agentiam_pep_pool_remaining_bdt{mandate}` is a gauge.

### Consequences

- Measured on the demo stack: an anonymous start refused; Tanvir's ৳15,000 task issued its own
  mandate (principal Tanvir), its `agt-treasury` paid ৳1,000 with `200 OK`, ৳1,000 committed on
  its own row, its own gauge on `/budgets`, invariants green across all four budgets. Removing
  the sign-in check, or the retry, fails its test.
- The live demo now needs a sign-in before beat 4; the persona picker is one click.
- Every console task now creates a mandate row and a funded pool that nothing deletes — fine
  for a demo database that `make demo-reset` wipes, a cost to record for anything longer-lived.

---

## ADR-081 — Hearing that a mandate exists is not a reason to lease from it

**Status:** accepted · **Ticket:** APICTA-02 (follow-up) · **Supersedes:** spec 04 §4.8's
"Each PEP's `MandateWatch` answers with `CREATE`", and with it ADR-079's consequence that "an
announced mandate is pooled by a PEP before any request for it" — true as measured, and the
defect · **Relates to:** ADR-078, ADR-079

### Context

Part B gave the control plane an announcement — `{"event": "mandate:created"}` on
`agentiam:mandates` — and had each PEP's `MandateWatch` answer it by calling
`LeasePoolRegistry.ensure()`. `ensure()` primes the pool, and priming is a real `ACQUIRE`.

The intent was latency: a mandate's first request should find a lease rather than the
retryable `LEASE_UNAVAILABLE` it gets while the pool is created. The spec said so, and this
section of it was wrong in the same way spec 04's `ACQUIRE` formula (ADR-015) and its
`LEDGER_COMMIT` ordering (ADR-017) were wrong — defensible on paper, false against a running
system.

Pub/sub is a broadcast. **Every** PEP subscribed to the channel answered **every**
announcement, so each one leased `lease_size` from each mandate as it was minted, whether or
not it would ever serve a request for it. Measured with three PEPs against a mandate funded
with 1,500 and a 1,000 lease size: pep-1 took 1,000, pep-2 took the remaining 500, pep-3 took
nothing, and the ledger was empty before a single request existed. The PEP that then served
the task was refused `BUDGET_EXHAUSTED_MANDATE` — *the human-approved budget is spent* —
while every taka of it sat unspent on two idle PEPs. It did not heal, because an idle PEP
renews its lease for as long as it holds one.

So the announcement converted a broadcast into a race for the money, and the losing PEP
reported a false reason: not "retry", but "the human's budget is gone".

### Decision

1. **An announcement never acquires.** `MandateWatch.handle_push` calls a new
   `LeasePoolRegistry.note_created(mandate_id)`, which is synchronous, does no I/O, and only
   drops any `refused[mandate]` entry the registry holds.
2. **The token remains the only thing that causes a lease** — ADR-078's rule, now without an
   exception. A pool is created when a verified token for its mandate arrives, and that token
   reaches exactly the PEP that will spend from it.
3. **The watch keeps a purpose, a smaller one.** A PEP that asked about a mandate before its
   budget row existed caches `UNKNOWN` for `unknown_ttl` (30 s); the announcement is the
   control plane saying it exists now, so the cache is dropped and the next request asks the
   ledger instead of waiting the cache out. That is latency, with no money moved.

### Consequences

- The starvation is gone: after the change the same three-PEP, 1,500-mandate probe leaves the
  ledger untouched at 1,500, and the serving PEP's lookup returns `PENDING` — a retryable
  `LEASE_UNAVAILABLE` — rather than a false `BUDGET_EXHAUSTED_MANDATE`.
- **The latency the announcement was added for is given up in the common case.** A mandate's
  first request now always finds `PENDING` and retries, where before it could find a primed
  pool. That is the right trade: the retry is bounded and honest, and ADR-080's `/run/call`
  already retries once on `LEASE_UNAVAILABLE` for exactly this reason. Pre-warming the PEP
  that will serve a mandate needs routing information the announcement does not carry.
- An idle PEP now holds no leases at all, which also removes the unbounded growth spec 04
  §4.8's last bullet described as the control plane's problem to limit.
- `_Registry`'s protocol changes from `async def ensure` to `def note_created`; the watch no
  longer awaits anything, so a slow ledger cannot back up the subscription loop.

---

## ADR-082 — An MCP tool call is matched by its own rule, or by nothing

**Status:** accepted · **Ticket:** APICTA-06 · **Spec:** 10 §3.1 · **Reopens, in reduced form:**
T-041/T-042 (`PLAN.md` §21) · **Relates to:** TM-26, ADR-023

### Context

Every MCP call is `POST /mcp` with the tool in the JSON-RPC body, so `RouteTable`'s
`(method, path)` match cannot tell `initiate_payment` from `get_invoice`. The ticket adds
`mcp_tool` to a rule. Four questions it left open were settled by probing:

1. **What happens to the plain rules on the same path.** First match wins (spec 10 §3). A plain
   `POST /mcp` rule — the natural way to map `initialize` or `tools/list` — placed before or
   after the MCP rules would match a `tools/call` for any tool nobody mapped, and authorize it
   under the plain rule's scope while the table read as if it denied it. A catch-all `ANY
   /{rest:path}` rule does the same.
2. **Whether the envelope is TM-26's problem.** Measured, `json.loads` keeps the last of two
   `name` members. `"name": "initiate_payment", "name": "get_invoice"` is a read to us and a
   payment to an upstream parser that keeps the first. The tool's identity is now something
   the two parsers must agree on, exactly like a constrained argument.
3. **Whether the body can be skipped on a non-JSON content type**, as spec 10 §6 does for REST.
   Measured: the demo's FastAPI tools refuse `text/plain` and an absent content type with 422,
   but the extractor cannot know its upstream is FastAPI.
4. **Which HTTP status a refusal carries.** The ticket says the REST one. `PLAN.md` T-041 says
   "a denial returns a well-formed MCP error, not a transport failure", and a 403 looked like
   it might be one. Read from the MCP Python SDK (`mcp` 2.3.0, `client/streamable_http.py`):
   on a status ≥ 400 it parses the body and, if it is a JSON-RPC error labelled
   `application/json`, delivers that error to the caller.

### Decision

1. **On an MCP path a `tools/call` is matched only by the rule naming its tool, and every
   other method only by a plain rule.** One comparison in `extract()` —
   `if mcp and rule.mcp_tool != tool_call: continue` — says both. An unmapped tool follows
   `default.action` like an unmapped route.
2. **The envelope members that pick the tool are refused when ambiguous**: a duplicated
   `jsonrpc`, `method`, `params` or `params.name`; a batch; a non-object body; a `tools/call`
   that is not plainly JSON-RPC 2.0 with a non-empty string name. The name is compared
   exactly — no case folding or normalization — so a name we do not recognise is unmapped,
   which fails closed whichever way the upstream would have read it.
3. **An MCP path's body is read whatever its content type says**, under the same
   `max_extract_body_bytes` cap.
4. **A refusal is a JSON-RPC error at the REST status**, `error.code` −32001 (JSON-RPC's
   implementation-defined server range), `error.data` the whole spec 09 §11.3 body so
   `decision_id` and `escalation_id` reach an MCP client too. The id is echoed when it is a
   string or integer, else `null`, and is never itself a reason to refuse.
5. **`mapping_version` gains `mcp_tool` only for rules that have one**, so every REST-only
   table keeps the version its recorded decisions already carry.

### Consequences

- Every guard above was removed in turn and its test went red (15 of 15), including the
  fall-through comparison, which is the one a refactor would most plausibly "simplify".
- MCP and REST decide alike by construction rather than by care: the shipped MCP rules reuse
  their REST twins' scope, policy tool id and argument labels, and nothing after step 1 can see
  which protocol a call came in on. `make demo-mcp` checks every rung of the refusal ladder
  against REST's reason code and exits 1 on a difference; the `demo-stack` CI job runs it.
- **What T-041/T-042 asked for and this does not do**: no `initialize` handling, no
  scope-filtered `tools/list` (EC-X12), no SSE inspection — a streamed response is forwarded
  byte for byte and nothing inside it is authorized — and T-042's "tested against ≥ 3 real MCP
  servers" is met by one stub. Both tickets stay deferred for those parts.
- Found on the way, fixed here: `bootstrap_demo_secrets.py` refreshed only the role map on an
  existing secrets volume, so a route added to `serve_pep.ROUTES` never reached a stack that
  had been brought up before — every `tools/call` would have been refused as unmapped. It now
  rewrites `routes.json` as well; the file is derived, so rewriting it rotates nothing.
- Found on the way, not fixed: question 3's answer applies to REST too. A `body.` argument sent
  under a non-JSON content type is not extracted, so its predicates are vacuous, while an
  upstream that parses regardless of content type still reads it. For a payment that composes
  with spec 02 §3.2 into something worse — measured, `authorize(POST /payments, body=None)` is
  `Authorized` with nothing reserved. Not reachable on the demo (its tools refuse both shapes),
  and on the money path, so it is `STATUS.md` gap 37 and its own ticket rather than a change
  made here.

---

## ADR-083 — Benchmarks compare the deployed composition, and record where they ran

**Status:** accepted · **Ticket:** APICTA-08 · **Relates to:** ADR-049, ADR-053, ADR-062,
`research/lease-plan.md` GAP-D/GAP-E

### Context

APICTA-08 asked for three things: a two-machine split of the NFR-2 load test, a re-measurement
of the single-host figures (which predated ADR-062's harness change), and the project's first
comparisons against the designs it replaces. Probing before building changed four of them.

1. **The stub upstream was never the 500 RPS bottleneck here.** The August results recorded
   the stub alone at 138 RPS. Measured on the Fedora host: one uvicorn worker served 490 RPS of
   a 500 RPS target at p50 1.2 ms. At a 1,000 RPS target, one worker and four both stalled at
   410–460 RPS with the *generator's* scheduling lag at 5–7 s p99. The ceiling is the
   single-process load generator. `--workers` was built as the ticket asked, but does not move
   it, and a two-machine client inherits the same ~490 RPS generator ceiling.
2. **A benchmark of B3 that only calls `reserve()` overspends.** The first B3 reserved and never
   settled, and on a ৳300 pool spent ৳600. A top-up releases the old lease, and the ledger took
   back money that had been reserved but never committed. That is ADR-049's double spend, and
   the reason the deployment drains settlements before every release.
3. **The chaos harness's ledger client reported an empty pool as an outage.** The ledger
   raises `LeaseUnavailableError` when a pool is empty. `scripts/pep_service.SessionLedger`
   turns that into the `None` that marks a mandate spent. `tests/chaos/pepstack.PoolLedgerClient`
   re-raised it, which the pool counts as *unreachable*. So a spent mandate answered the
   retryable `LEASE_UNAVAILABLE`, and every refused call scheduled another top-up: 43,085 ledger
   round trips in a run the deployed client finishes in 24. `scripts/serve_pep.py`, the load
   harness, carried its own copy with the same flaw, hidden only because its pool is never spent.
4. **No result recorded its host.** The 138 RPS figure cannot be attributed to a machine. That
   is why this ADR does not say which one produced it.

### Decision

1. **Every benchmark composes the PEP as it is deployed.** B3 commits each reservation and
   enqueues it on a `SettlementQueue` with `before_release=settlement.drain`, exactly as
   `Pipeline.settle` and `serve_pep.py` do. It uses `SessionLedger`, and its round-trip count
   includes the settlement batches. `serve_pep.py` now uses `SessionLedger` rather than a copy,
   and `PoolLedgerClient` translates `LeaseUnavailableError` to `None`. A behavioural test in
   `TestTheHarnessMatchesTheDeployedComposition` pins the harness's empty-pool answer.
2. **Every result records its topology, harness and host** (`platform`, Python, CPU count).
   `performance.md` drops the "these figures predate ADR-062" note only for data carrying
   `harness: ADR-062`, so the note cannot outlive the data it describes or vanish before it.
3. **A two-machine run writes its own file** (`nfr2-two-host.json`), never the single-host one.
   `performance.md` renders it when present and says "Not yet run" when it is not.
4. **A PASS needs a load the host could offer**, and the worst run decides. A saturated
   profile is "not offered", never a pass.
5. **The comparisons follow the existing measure/render split.**
   `run_comparative_benchmarks.py` measures and writes JSON, and
   `generate_comparative_results.py` renders it and owns `--check`. CI runs only the check, in
   the evidence-pack job, as `test_ci_workflow.py` requires.

### Consequences

- **NFR-1, re-measured** (Fedora, Python 3.12.15, 16 CPUs): `decide()` 229.1 µs median /
  260.7 µs p99, `verify()` 158.4 µs median. Per-request in-process cost (verify + decide +
  extract) is 405 µs, down from the 513 µs the September run gave.
- **NFR-2, single host, re-measured with the deployed composition.** At 100 RPS enforcement
  p99 ranged 7.995–9.364 ms across three runs. The worst run is past the 8 ms budget, so it
  FAILs. The generator kept its schedule (lag p99 ≤ 1.25 ms), so the spread is on the server's
  side. At 500 RPS the stub alone reached 497.5 RPS, but the PEP's bare proxy hop peaked at
  331–342 RPS and the enforcing PEP at 191–220. On this host the ceiling is the PEP's own
  hop in one process, not the generator. Whether that holds with the generator on another
  machine is what the two-machine run will say, and `performance.md` now says exactly that.
- **The flame graph was inflating the table.** py-spy attached to the enforcing PEP during a
  counted run gave that run a 14.2 ms enforcement p99 against 7.0 and 7.7 ms unprofiled. The
  profile is now a pass of its own before the counted runs.
- **`performance.md`'s narrative is computed.** Two sentences written for August's data had
  become false: "the stub alone" fell short, and "the harness itself stalling". A third,
  "comfortably inside", described a 7.995 ms run against an 8 ms budget. All three are now
  chosen by the numbers.
- **The comparisons**, from `comparative.md`: `attenuate()` 0.089 ms median against 2.424 ms
  for the simulated token exchange. B1 17.1 ms median per call with 900 ledger round trips;
  B3 0.007 ms with 36. The PEP's 0.405 ms beside a measured 1,252 ms median Gemini call
  (`gemini-3.5-flash-lite`, five calls) is 0.03%.
- **And the comparison found a defect it was not looking for: gap 38.** B3, composed exactly
  as deployed, recorded ৳4,920 of ৳9,000 spent — reproducibly, across two runs. `drain()`
  stops when a flush does not shorten the queue. A PEP that keeps enqueuing during a flush
  makes it stop with settlements still queued for the lease about to be released, so
  `RELEASE` hands spent money back and the late settlements are rejected. `comparative.md`
  reports it as UNDER-RECORDED rather than claiming the books held. It is fixed in
  APICTA-09, not here, because it is on the money path and needs its own tests and chaos
  run.
- **The two-machine tooling works across a network boundary.** It was checked with the client
  in a Docker container dialling the host's LAN address (192.168.68.109), so through the
  bridge and firewalld, not loopback: 450 of 450 requests answered 200 on all three tiers,
  the token authorized the enforcing tier, and SIGTERM to the server tore down every process,
  the container and the token file. Two real machines remain the human step. Found doing
  it: redirected output is block-buffered, so `--role server > log` printed nothing for five
  minutes. `main()` now line-buffers stdout.

---

## ADR-084 — A lease is released only after what it funded has settled, and a payment must carry its price

**Status:** accepted · **Ticket:** APICTA-09 · **Closes:** `STATUS.md` gaps 37 and 38 ·
**Completes:** ADR-049's settle-before-release · **Specs:** 04 §4.3/§4.5, 10 §4.4/§6, 02 §3.2

### Context

Two ways for spend to escape the ledger, both found by measurement.

**Gap 38 — settle-before-release did not hold under load.** Spec 04 §4.5's `RELEASE` has a
precondition: *"the PEP has drained all unsettled reservations on this lease"*. ADR-049 met it
for the queue at rest and missed two cases where it was not at rest:

1. **The drain gave up early.** `SettlementQueue.drain()` stopped when a flush did not shorten
   the queue. During a top-up the PEP keeps serving, so when it enqueued a batch's worth (64)
   during one flush, the queue stayed the same length, `drain()` returned, and the old lease
   was released with its settlements still queued. Measured by `make bench-compare`
   (three PEPs, 300 calls each, deployed composition): **৳4,920 recorded of ৳9,000 spent**,
   reproducibly.
2. **A request in flight across a top-up.** A reservation taken on lease A whose upstream had
   not answered when the top-up swapped to B was committed against *B*, because
   `LeasePool.commit` settled against whichever lease was held at commit time. A's
   `RELEASE` had already returned the reserved money, and B's ledger clamp dropped the
   settlement once B was spent. Measured against a real ledger: **৳190 spent, ৳140
   committed** — exactly the ৳50 in flight.

**Gap 37 — a payment without a price.** Spec 02 §3.2 makes an absent argument vacuous, so
with no `payment.amount` a payment asked for ৳0: nothing reserved, and every ceiling and policy
condition passed. Two things made it reachable: the gateway read a body only when labelled
JSON, so `text/plain` carried no amount to us while a lenient upstream executed it, and a route
mapping the amount without `:number` extracted text, which the pipeline never prices.

### Decision

1. **`drain()` flushes everything enqueued before it was called**, measuring progress by items
   popped against a monotonic enqueue count. It still stops on a flush that pops nothing, so
   an unreachable ledger ends a shutdown. It does not chase what is enqueued after it began:
   that belongs to the new lease, and a PEP that never stops spending must not hold a release
   up forever.
2. **A reservation settles against the lease that funded it.** The pool keeps every unreleased
   lease by id and commits against `reservation.lease_id`. A reservation whose lease is
   already gone keeps its own lease id, so the ledger rejects it as a §11 anomaly instead of
   charging a lease that never funded it.
3. **A replaced lease is retired, not released.** A background task waits until no reservation
   taken on it is open, then drains and releases. The top-up itself is not delayed. The wait
   is bounded by `PoolSettings.retire_wait` (30 s, the gateway's read timeout) and by the
   lease's `expires_at - skew`. Reservations still open at the bound are released anyway and
   counted (`released_unsettled`), with a warning. Shutdown waits for the held lease the
   same way.
4. **The spend argument is required and numeric.** A route mapping `payment.amount` must
   declare it `:number` (a load-time error otherwise), and a request on it without the amount
   is `MALFORMED_REQUEST`, over REST and MCP alike. It is the one exception to "absent is
   vacuous".
5. **A body-mapped route's body is read whatever its label** (`RouteTable.reads_body`), as MCP
   paths already were. *Considered and rejected:* refusing non-JSON content types on such
   routes. That also closes the gap, but it denies spec 10 §6's legitimate case — a form
   upload to a route whose caveats do not constrain it — and §5's rule is to read the request
   as the upstream will, not to choose which upstreams to support.

### Consequences

- **Gap 38, both causes, measured closed.** `make bench-compare`'s B3 now records ৳9,000 of
  ৳9,000 spent, with no settlement rejected (was ৳4,920). The in-flight probe gives ৳190 of
  ৳190, charged to the lease that funded it (was ৳140). B3's ledger round trips rose from 36 to
  42, the extra commit batches a complete drain makes.
- **The accounting test now catches it at the scale it happens.** The integration suite's
  small B3 case passed even with the old `drain()`: at 40 calls a PEP never enqueues a full
  batch during one flush. A benchmark-scale case was added, and it fails without the fix
  (measured).
- **Every new guard is load-bearing.** Each of seven was removed in turn and a test went red:
  the drain's popped count, settling against the funding lease, the retirement wait, the
  shutdown wait, the required spend argument, its numeric declaration, and reading
  body-mapped routes whatever the label.
- `make check` 3,177, `make test-integration` 354, e2e 13, `make chaos` 10 of 10. On the demo
  stack, `make demo-mcp` matched 9 of 9 rungs and `demo-seed`'s refusal ladder was unchanged.
  One first-run `LEASE_UNAVAILABLE` on a freshly restarted PEP did not reproduce, and the PEP
  logged no unsettled release.
- `comparative.md` is one run, and its attenuation figures moved between this run and
  APICTA-08's: `attenuate()` 0.089 → 0.114 ms median, the simulated exchange 2.42 → 3.72 ms.
  The ratio swung from 27× to 33×. The budget figures were stable: B1 17.1 ms both times.

**Costs, stated:**
- An upstream call that never settles (the gateway's 502/504 paths do not settle) keeps its
  old lease's unspent remainder out of the pool for up to `retire_wait`, where before it went
  back at once — along with the money that request had reserved, which was the defect.
- The pool now holds one id per open reservation and one entry per unreleased lease. Both are
  bounded by in-flight requests and by the retire wait.
- A body-mapped route now buffers a non-JSON body it used to stream. The existing
  `max_extract_body_bytes` cap applies, though the gateway still reads the whole body before
  that check, as it always has for JSON bodies (pre-existing, not changed here).

---

## ADR-085 — The ledger's guards run inside Postgres, and a PEP is a database login

**Status:** accepted · **Ticket:** BC-01 · **Closes:** `research/lease-plan.md` GAP-A ·
**Supersedes:** `research/decisions.md` RD-2's grant list · **Spec:** 04 §18

### Context

Every PEP connected to Postgres as `agentiam`, the schema owner and, in the Postgres image, a
superuser. Spec 04 §6's safety argument holds for a PEP that follows the protocol; a compromised
PEP did not have to. RD-2 (2026-09-27) planned column-level grants for a shared PEP role:
`UPDATE (leased, committed)` on `budgets`, `INSERT` on `leases`, `UPDATE (settled, state)` on
`leases`. Reading the ledger against that plan finds it does not deliver the bound it was for:

1. **Erase spend.** `UPDATE budgets SET committed = 0` is inside the grant and satisfies
   `ck_budgets_invariant`. The honest PEPs then spend the whole budget again: unbounded.
2. **Fabricate a lease.** `INSERT INTO leases (granted = 10^9, …)` without touching
   `budgets.leased`, then settle against it until the `CHECK` stops it.
3. **Release a neighbour.** One role for every PEP lets one release another's live lease. The
   victim keeps spending locally; its settlements are refused as late commits (G3) and the money
   is back in the pool: overspend up to that lease.

Column grants cannot express "`committed` may only grow by what a lease you hold had
outstanding". A function can.

### Decision

- `ACQUIRE`, `RELEASE` and `LEDGER_COMMIT` become `SECURITY DEFINER` functions owned by the
  schema owner, with `search_path` pinned and `EXECUTE` revoked from `PUBLIC`. A group role
  `agentiam_pep` gets `EXECUTE` on those three and no write on the ledger tables.
- `leases.holder` records `session_user` at `ACQUIRE`; release and settle refuse a lease another
  non-owner login holds. One login per PEP instance, provisioned by
  `scripts/provision_db_roles.py` after migrations.
- `ACQUIRE` refuses a `ttl` outside `(0, 1 hour]` and a caller clock more than `S` ahead of the
  ledger's, so a held slice is bounded in time.
- Audit: `INSERT` and `SELECT (decision_id)` on `audit_records`; `SELECT` and `UPDATE (last_seq,
  last_hash)` on `audit_chain_head`, seeded by the migration so the PEP never inserts it.
  Escalations: `INSERT` under a row-level-security policy that admits only a pending row with no
  grant or resolution; `SELECT` on every column except `grant`.
- `agentiam_controlplane.db.ledger` keeps its signatures and calls the functions. The control
  plane and tests still connect as the owner, so one implementation serves every caller.

**Rejected:** a separate ledger service over HTTP/gRPC. It is the architecturally clean answer
and a new process to deploy, secure and keep available; Postgres already authenticates logins,
runs transactions and enforces grants. The functions are that service's API, without the hop.

### Costs, stated

- The guards now live in PL/pgSQL as well as in the spec: one implementation, but in a second
  language. The existing integration, property and chaos suites run against it unchanged.
- A PEP whose clock runs more than 5 s ahead of the ledger is refused leases and fails closed.
  Compose and k3s pods share the host's clock; a real deployment needs NTP, which spec 04 §9
  already assumed.
- Replicas that share one login are one trust unit: they can release each other's leases.
  `deploy/k3s/` runs the PEP as one login per Deployment and says so.
- Not closed: a compromised PEP can still call its upstream directly with the tool's
  credentials (spec 04 §18.2). Confidentiality of what it can `SELECT` is not claimed.

---

## ADR-086 — A spawn is checked against the whole chain, and the console shows who narrowed what

**Status:** accepted · **Ticket:** BC-02 · **Closes:** `STATUS.md` gap 42 · **Spec:** 03 §3.4

### Context

`attenuate()` checks a proposed child against the authority block's grant, and against
`ancestor_caveats` only if the caller passes them. The console's `TaskRegistry.spawn_agent` did
not. A ৳9,000 child under a ৳5,000 parent was compared with the task's ৳500,000, accepted, and
listed on `/run` at ৳9,000, while the biscuit chain enforced ৳5,000. The token was right; the
page was wrong. Nothing on any page said which ancestor had set a limit.

### Decision

- `agentiam_core.authority.authority_chain(token)` folds the chain one block at a time: what each
  hop declared, what the chain held after it, the scopes it removed, and for each budget
  dimension the earliest hop whose ceiling binds. Its last hop equals `effective_authority()`.
- `find_widenings(chain, scopes=, ceilings=)` lists **every** way a proposed child exceeds the
  chain, each with the hop responsible. The console refuses the spawn with those reasons
  (*"a ceiling of ৳9,000 is above ৳5,000, set by agt-payer"*). It then passes the parent's
  caveats to `attenuate()` as `ancestor_caveats`, so the core check covers the chain as well.
- `/run` shows each agent's **effective** ceiling and its chain, read back off the minted token,
  and confirms a spawn. The identity-tree panel shows the chain from the ancestors' own decision
  records, located by `token_chain_ids` prefix.

### Rejected

- **Have the PEP record the per-hop chain on every decision.** The panel would then show what
  each block *declared* as well as what it held. But it is a third parse of the token on the
  request path, about 150–230 µs at depth 3, against a per-request budget that counts two
  (`ChainIdentity`'s docstring). `/run` holds the tokens and shows declared values. The tree
  shows held values, which needs no PEP change.
- **Clamp a widening silently and mint.** The token would be correct, but the operator would
  have asked for one thing and got another without being told. Refusing names the limit and
  who set it.

### Costs, stated

- The tree's chain covers only ancestors with records. One that delegated and never called is
  shown as unobserved, not guessed at.
- `agent_id` and `role` on a hop are the delegating parent's labels (spec 01 §6.1). They name
  hops for display and authorize nothing.

---

## ADR-087 — The ledger caps what one login draws per window, not what one grant is

**Status:** accepted; amended by ADR-088 — the slice applies to every pool on the ledger, not
only those the PEP serves · **Ticket:** BC-03 · **Closes:** `STATUS.md` gap 8 (with T-015's
sizing) · **Spec:** 04 §12, §18.3

### Context

BC-01 confined a PEP to its own leases, but `ledger_acquire` still granted
`min(requested, available)`. A compromised login could keep acquiring until the pool was empty.
So "a hijacked PEP loses at most one slice" was not yet a fixed number. Spec 04 §12's formula
put `max_fraction × available` in the PEP's sizing, where a compromised PEP would skip it, and
it bounds one grant rather than a login. Three caps were considered against an attacker who
repeats `ACQUIRE`, and one who cycles acquire → settle → release → acquire:

| Cap on | Repeated acquire | Cycling | Legitimate PEP |
|---|---|---|---|
| each grant, `max_fraction × available` | not bounded (Zeno: each takes a fraction of the rest) | not bounded | unaffected |
| what a login **holds** | bounded | not bounded: settling frees room | unaffected |
| what a login **draws** in a window | bounded | bounded | held to `max_fraction × total` per window |

### Decision

- `budgets.max_fraction` (default 0.25) and `budgets.share_window` (default 1 hour), set by
  the owner. A PEP cannot write `budgets`, so it cannot change them.
- `leases.closed_at`, stamped by `ledger_retire` from the ledger's clock when a lease leaves
  `active`.
- `ledger_acquire`, for a login that is not the owner or a superuser, grants
  `min(requested, available, max_fraction × total − draw)`, where `draw` is the login's
  active leases at `granted` plus its leases closed within the window at `settled`. A login
  with no room gets `capped`, distinct from `unavailable`.
- The PEP treats `capped` as a retryable `LEASE_UNAVAILABLE` and does not mark the mandate
  exhausted.

What it buys, proved in spec 04 §18.3: what a login holds at any instant, and what it commits
in any window, are each at most `max_fraction × total`. A PEP cut off within one window draws
at most one slice of each pool it serves.

### Revisited after BC-05 (2026-12-04): the default stays at a quarter

BC-05 (`docs/benchmarks/exposure.md`) measured the share against a static split. A 10% share
loses less than the static split and refuses nothing on even and skewed demand. The 25%
default loses more in the first hour on every profile (25% against 15–22%) and refuses less
under a burst. The default is **kept at 0.25**: a capped PEP cannot pass a single payment
larger than its share, and the demo's mandates pay up to ৳75,000 under ceilings up to
৳200,000 on a ৳500,000 pool, which a 10% share (৳50,000) would refuse. The guidance, in spec 04
§12: set each mandate's `max_fraction` to the smallest share that still covers its largest
single payment, and lower it where demand is steady.

### Rejected

- **Cap each grant** (the old §12 formula). Repeated acquires take a fraction of what is left
  each time, and so take everything.
- **Cap what a login holds.** It bounds stranded budget, but settling frees room, so a
  compromised PEP can drain the pool one slice at a time.
- **A per-PEP static allocation** (the demarcation protocol). Bounded, but it strands each
  PEP's unused allocation, and sibling PEPs can no longer share one pool (spec 04 §13). BC-05
  measures it as a baseline.
- **Count the window on the caller's `now`.** A caller that back-dates `now` would age its own
  leases out of the window.

### Costs, stated

- A legitimate PEP is held to `max_fraction × total` per `share_window`. That is the same rate
  that bounds a compromised one, and the bound cannot be had without it.
- A single payment larger than `max_fraction × total` cannot pass through a capped PEP. The
  operator sets `max_fraction` per mandate. `make demo-conc` sets 1, because it shows the
  sibling race (INV-5) and a capped PEP would change what its burst measures.
- One more indexed `SUM` over the login's leases, under the budget row lock, on each `ACQUIRE`.
  `ACQUIRE` is off the request path, as before.
- The owner and superusers are not capped. They can write `budgets` directly, so a cap on them
  would bound nothing.

---

## ADR-088 — Exposure is a bound computed from rules already enforced, not an estimate

**Status:** accepted · **Ticket:** BC-04 · **Spec:** 11

### Context

Nothing in AgentIAM could say, before a call is made, how much would be lost if an agent or a PEP
were taken over. The pieces that decide it already exist and are enforced: an agent's effective
scopes (spec 03), which routes spend (spec 10), the pool (spec 04 §6), and since BC-03 the share
each PEP login may draw (§18.3). What was missing is putting them together as a number with a
reason.

Two readings of the existing data are wrong and were nearly used. An agent's `spend_bdt` ceiling
looks like its exposure, and is not: `BudgetCeiling` caps each call, so a ৳5,000 token can make
any number of ৳5,000 calls. And spec 04 §18.3's "one slice of each pool it serves" understates a
hijacked PEP: `ledger_acquire` takes any mandate id, so its login can draw from every pool.

### Decision

- `agentiam_core.exposure` computes, from plain facts, a graph (agents, tools, pools, PEP logins)
  and each node's worst case, with the rule that binds it and the assumptions it rests on.
  Pure: the control plane reads Postgres and the route table and passes facts in.
- An agent is worth **0** if no scope it holds routes to a spending tool, and so is its whole
  subtree (INV-1). Otherwise its bound is the pool's unspent balance, tightened by the rate the
  PEP logins' shares allow before its token expires (spec 11 §3, with the proof).
- A PEP login is bounded **in the books** by, for every `spend_bdt` row, what it holds plus what
  is left of its share; and by one share per row per window it stays undetected. Its direct
  calls to spending tools are drawn as **unbounded** edges, not omitted.
- `GET /v1/exposure/{task_id}` serves it; the identity tree overlays it; `make demo-hijack`
  prints the prediction for the attacked pool, then measures the attacker reaching it.
- The control plane reads the PEPs' route table from `AGENTIAM_CONTROLPLANE_ROUTES_PATH`.
  Without it every scope counts as spending, which over-states and never under-states.

### Rejected

- **A graph database.** The graph is tens of nodes, rebuilt per request from four queries.
  Excluded by the sprint as well.
- **Estimating loss by simulation** (sample attacker strategies, report the worst seen). It
  reports what was tried, not what is possible. Each figure here is proved, and the demo's
  measurement checks one of them is tight.
- **The ceiling as an agent's bound.** Per call, as above.
- **Pinning each login to the pools it serves.** It would shrink a hijacked PEP's bound to its
  own mandates; in the demo every PEP serves every mandate, so it changes no number shown. Left
  open in spec 11 §6.

### Costs, stated

- The figures are only as current as the query: a lease taken a second later moves them.
- Scopes come from `RecordedAuthority`, which is an upper bound on a token; a caveat the reader
  did not parse makes the real exposure lower, never higher.
- The rate bound assumes honest PEPs settle what they allow; a PEP crash mid-lease voids it for
  that lease's unsettled amount, which spec 04 §11 refuses as a late commit.

---

## ADR-089 — The compromised-PEP experiment runs every design as a model over one trace, and checks AgentIAM's model against the real ledger

**Status:** accepted · **Ticket:** BC-05 · **Closes:** `research/lease-plan.md` GAP-D for the
budget path · **Output:** `docs/benchmarks/exposure.md`

### Context

Every budget number AgentIAM publishes is AgentIAM against AgentIAM, apart from APICTA-08's
B1 latency row. The research claim (BC-01, BC-03, BC-04) is that a draw cap per login per
window bounds what a compromised enforcement point can take **while the pool stays shared**.
A claim of that shape needs the designs it replaces on the same workload, measured on the
same quantities: what a compromised PEP takes, what honest traffic is refused, how many ledger
round trips it costs, and what happens while the ledger is unreachable.

Five of the six designs do not exist in this codebase, and building each into Postgres as a
real service would mean writing five ledgers to measure one. Two quantities are decided by
the allocation rule, not by timing: what an attacker takes, and which requests are refused.
A model of each rule, driven by one seeded trace, measures both exactly. What it cannot
claim is that the model *is* the system, so that is checked separately.

### Decision

- **One model per design, one trace for all.** `scripts/compromised_pep_model.py` implements
  each design's allocation rule over a shared ledger state, in the units the ledger uses
  (`Decimal`, 4 places). The designs:
  - **B0**, no enforcement
  - **B1**, a central check per call
  - **B2**, a static split (the demarcation protocol; arXiv:2610.00349's escrow)
  - **Doorman**, max-min fair-share leases refreshed on a period
  - **B3**, AgentIAM's leases with no share
  - **AgentIAM**, B3 with the BC-03 draw cap, swept over `max_fraction`

  Workloads are seeded: four PEPs on one pool, with even, skewed and burst demand. Every
  figure is a mean over seeds with its range.
- **The attacker plays each design's best strategy, and is said to.** Each step it takes
  everything its credentials can move: B1's whole balance, B2's slice, Doorman's whole
  fair-share grant against an infinite stated want, and B3 and AgentIAM's drain (settle what
  it holds, lease, settle, release, until refused). For AgentIAM the drain is proved to be the
  maximum (spec 04 §18.3, spec 11 §4.2). For the others it takes everything the rule permits.
  So each loss figure is that design's worst case, not one strategy's result.
- **Every design gets BC-01's boundary.** Each baseline runs its rule inside the database under
  the PEP's own login. Without that, every design's loss is unbounded (the PEP rewrites the
  ceiling), and the comparison would measure the boundary, not the rule. B2 is also given
  pinning (a login draws only from its own slice), which its exclusive escrow implies and
  AgentIAM does not have (spec 11 §6).
- **AgentIAM's model is checked against Postgres.** An integration test replays a trace through
  the model's PEP logic twice: once on the model's ledger, once on the real `ledger_acquire`,
  `ledger_commit_batch` and `ledger_release` as two PEP logins. It asserts that every request
  gets the same decision, every grant the same amount, and the attacker the same take. The
  replay runs inside one `share_window`, where the ledger's clock cannot change a decision.
  Ageing out of the window is pinned by BC-03's own tests.

### Rejected

- **Real implementations of every baseline.** Five new ledgers in SQL, for quantities the rule
  decides. The cost buys timing fidelity, which this experiment does not report.
- **Measuring AgentIAM on the real path and the baselines in the model.** The trace would differ
  between the two halves, and a reader could not tell the design's effect from the harness's.
- **B3 adaptive as its own row.** Sizing does not change what a login may draw, so its loss is
  B3's. Its cost was measured on the real path in `docs/benchmarks/lease-sizing.md`, where it
  lost.
- **Loss as a share of what was left when the attack began.** Every uncapped design would read
  100%, whatever the honest traffic had spent, and no two rows would share a scale. Loss is
  reported as a share of the pool's total.
- **A model without lease expiry.** The first draft had none. It made leases look like they
  cost a handful of round trips and kept paying through an outage. The deployed lease lives
  60 s and is renewed past half its life, so the model does both, and Doorman's allowances get
  the same lifetime.

### Costs, stated

- The model has no latency. Refusals a top-up in flight would cause are not counted. BC-03
  measured them on the real path, and they are a sizing effect.
- An outage is scored as the refusals it adds over the same requests without it, so a static
  slice that ran dry is not counted as the outage's doing.
- Settlement is instant in the model and batched in the system. Round trips count the
  authorization path only (acquire, release, debit, refresh), and the experiment says so.
- The workloads are synthetic. They are parameters, published with the results, not a claim
  about any deployment.

---

## ADR-090 — `ACQUIRE` refuses a mandate past its expiry, for every caller

**Status:** accepted · **Ticket:** follow-up to BC-04 · **Spec:** 04 §18.5, 11 §4.1 ·
**Migration:** `0013`

### Context

BC-04 found that `ledger_acquire` takes any mandate id and never reads the mandate, so a
hijacked PEP's login could lease from the pool of a mandate that had already expired. Every
token issued under an expired mandate has expired with it, so nothing honest leases from one.
The only caller the old behaviour served was an attacker.

### Decision

- `ledger_acquire` answers `expired` when `mandates.expires_at <= clock_timestamp()`, before
  any share or availability check, for PEP logins and the owner alike. The ledger's clock
  decides, as it does for the share window.
- `LEDGER_COMMIT` and `RELEASE` are unchanged. A reservation made before expiry settles, and
  its lease returns its remainder, so no honest in-flight payment is lost at the boundary.
- The Python client raises `LeaseUnavailableError` for it, so the PEP treats the mandate as
  spent; spec 11 draws an expired mandate's pool as *settles only*.

### Rejected

- **Pinning each login to the pools it serves.** It would bound a hijacked PEP to its own
  mandates, but in the demo every PEP serves every mandate, so it changes no number shown. It
  needs a per-pool allow-list the control plane keeps in step with deployment. It stays open
  in spec 11 §6.
- **Refusing settlement after expiry too.** A payment allowed a second before expiry would be
  paid upstream and never recorded: the books would under-count real spend.

### Costs, stated

- A mandate whose expiry is set on a host clock ahead of the ledger's is refused a little
  early, within the same skew the ledger already allows callers.

## ADR-091 — Each PEP signs its records, the audit service seals them in signed Merkle checkpoints, and one file proves a payment's custody offline

**Status:** accepted · **Ticket:** BC-06 · **Spec:** 12 (new), 08 §7 rows 2–4 ·
**Migration:** `0014`

### Context

Spec 08's hash chain proves integrity to anyone who cannot write the database, and nothing to
anyone who can. Since BC-01 every PEP has its own login with `INSERT` on `audit_records`, so a
hijacked PEP can append a record claiming to be any PEP, and an owner credential can rewrite
every `record_hash` so that `verify_chain` still passes. An auditor asking "who authorized this
payment" has to be given database access and has to trust it. The research scope is bounding a
compromised PEP. Its spending is bounded (BC-01 to BC-05). What it can write in the record is not.

### Decision

- **Every record is signed in the PEP process** with an Ed25519 key generated in memory at boot
  and registered through `audit_register_key()`, a `SECURITY DEFINER` function that binds the
  key to `session_user`. A `pep_id` belongs to the first login that registers it. The
  signature covers the canonical stored body. It is computed in the drain task from the same
  canonical bytes as the chain hash, so it costs 36 µs per record, off the request path.
- **`writer` defaults to `session_user`** and is left out of the PEP's column grant, so inside
  the database every row names the login that inserted it.
- **A fourth key, the audit service key**, certifies each PEP key, seals the chain into
  RFC 9162 Merkle checkpoints (every 60 s, and before every export), signs each approval in the
  transaction that resolves it, and signs each bundle's manifest. Domain tags keep its
  signatures from being reused across those purposes. Its public half is the auditor's only
  trust anchor.
- **A seal records what the chain holds and never judges validity**, so whoever can break the
  chain cannot stop later history from being frozen.
- **An approval is linked to the payment it funded by the elevated token's root revocation
  id**, a value only the root key could have produced, instead of by time or agent name.
- **`GET /v1/custody/{decision_id}` exports the task's custody** (records, key certificates,
  checkpoints, Merkle proofs, approvals, signed manifest) as one JSON file.
  `scripts/verify_custody.py` checks it with the public key alone, runs every check, and names
  every failure. The console draws the same verification as a graph from the person to the
  trust anchor, with a failed check as a red edge into the node it is about.

### Rejected

- **Signing in `decide()`.** It would put the signature on the request path for nothing. The
  record is not durable until the drain task appends it anyway.
- **Putting the signature inside the chain hash.** Every existing record would have to be
  re-chained. A stripped signature is already caught: the record shows as unsigned and fails
  check 4.
- **A transparency log or external anchor (Trillian, Rekor, a public timestamp).** It would
  close spec 12 §9 row 3, but it needs a new service and a new dependency, and the demo shows
  nothing it adds. The exported bundle is itself an external copy for the records it covers.
- **A graph database for the custody graph.** The graph is built from one bundle (tens of
  nodes) by a pure function. Storing it would be a second copy that could disagree with the
  chain it is derived from.
- **Refusing to seal a chain that fails `verify_chain`.** That would let anyone who breaks the
  chain stop all sealing after it.
- **Reusing the root or policy key for the audit service.** A stolen policy key must not be a way
  to forge the audit trail (spec 12 §2).

### Costs, stated

- The drain task does 179 µs of work per record instead of 145 µs. A seal of 10,000 records
  takes 115 ms. Exporting a task costs about 10 ms per record in a 10,000-record checkpoint,
  because each proof recomputes the range's subtrees (spec 12 §10).
- A database writer can still fabricate records after the last seal, for at most one interval,
  under a key they register themselves. Anyone holding both the database and the audit key can
  forge everything (spec 12 §9).
- Completeness of a bundle is attested by the manifest, not proved.
- Records written before migration `0014` stay unsigned. They are reported as unsigned, never
  as verified.

---

## ADR-092 — A sink value taken from untrusted content escalates, traced by value; an approval pins the value it approved

**Status:** accepted · **Ticket:** BC-07 · **Spec:** 13 (new), 09 (step 6b, `DecisionRecord.taint`),
10 (route members `taint` and `sinks`) · **Migration:** `0015`

### Context

APICTA-05 showed an injection refused because the agent that read it never held
`payment:initiate`. Nothing covered the case where the content reaches an agent that does: a
reader reads an invoice that says the vendor has changed banks, and a payer, which may pay,
pays the account it names. Every check the PEP had passes. The PEP serves the invoice and
decides the payment, but it never sees what the two agents say to each other.

Separately, an approval re-minted a token that could pay the approved amount to any payee: the
approver saw one payee and authorized every payee.

### Decision

- **Routes declare provenance.** `taint: "untrusted" | "trusted"` on a source route; `sinks:
  [labels]` on a route whose arguments choose who receives money or data. Validated when the
  table loads.
- **The PEP indexes what it serves.** An allowed response on a source route is teed into a
  per-task index of 8-byte BLAKE2b digests (leaves, tokens, and for untrusted content every
  6-character window of its letters and digits), before the last chunk is released. No text is
  kept. An untrusted response it cannot read (encoded, over 256 KiB, not text) makes the task's
  sinks unknown.
- **A sink value carried by an untrusted response and vouched for by no trusted one escalates**
  with `TAINTED_ARGUMENT`; an unreadable untrusted read, or stale shared state, escalates with
  `TAINT_UNKNOWN`. Escalate, not deny: an honest change of bank looks the same, and a person
  sees where the value came from. The step runs after every deny check (`decide()` step 6b) and
  only on sink routes, as an in-memory lookup.
- **The record carries provenance, never the value**: `DecisionRecord.taint` names the
  argument, the read's decision id, its agent and its tool.
- **The approval pins the value.** The escalation stores the request's sink arguments
  (`escalations.pinned_args`); the elevated token's authority block carries `pinned_arg` facts;
  `decide()` refuses a request under that token whose argument differs
  (`PINNED_ARGUMENT_MISMATCH`), and the pin vouches for the value it names. Only the authority
  block is read, because a holder can append facts to its own token.
- **PEPs share reads through Redis**, in revocation's shape: a hash per task (24 h TTL), a
  pub/sub channel, a boot load and a 15 s backstop pull. Past 60 s without a successful pull, a
  sink escalates.
- **The console draws it**: `GET /v1/taint/{task}` and an overlay on the identity tree that
  joins reader to payer with an edge the delegation tree does not have.

### Rejected

- **Lineage** (escalate every payment in a task that read untrusted content): measured, it
  escalates all 4 honest payments along with all 8 injected forms. That is approval-for-every-
  payment under another name.
- **A payee allow-list**: needs a curated list kept in step with the vendor master, escalates a
  payee the principal named in the task, and cannot say why a payee is suspect.
- **Reading the agents' conversation**: the PEP does not see it, and putting it in the path would
  make the PEP a different product.
- **Storing text for matching**: digests are enough for every match the spec makes, and the
  record and Redis stay free of document content.
- **Denying instead of escalating**: it would refuse every honest bank change with no way
  through.

### Costs, stated

- Provenance misses a value the model computes (base64, reversed): 6 of 8 forms caught. The pin
  still binds what a person approves.
- Indexing costs about 0.8 ms for a 1 KB untrusted response and 12 ms for 18 KB, on the response
  path of declared source routes only; a check costs about 64 µs on sink routes only. The shared
  copy is about 5 to 7 times the response (`docs/benchmarks/taint.md`).
- An invoice naming the vendor's real account escalates when nobody in the task read the vendor
  master (1 of 4 honest cases).
- Delivery latency between PEPs, and a PEP cut off from Redis while the others are not, are
  windows stated in spec 13 §7 and §9, not closed.
- An approval for a payee that cannot be written as a Datalog string is refused (400), because
  the pin cannot be minted.

---

## ADR-093 — A PEP login's lease runs on the ledger's clock; the PEP counts it from when it asked

**Status:** accepted · **Closes:** `research/lease-plan.md` GAP-C, spec 04 §17 question 1 ·
**Spec:** 04 §9.4 · **Migration:** `0016`

### Context

Spec 04 §9 keeps a lagging PEP and the reaper apart with a `2S` margin, and says safety depends
on skew staying within `S`. Three clocks were involved. `ledger_acquire` stamped `expires_at =
p_now + ttl` on the PEP's clock, the PEP stopped at `expires_at − S` on its own clock, and the
reaper reclaimed past `expires_at + S` on the control plane's. BC-01 refused a PEP clock more
than `S` ahead of the ledger and accepted any clock behind it, reasoning that a lagging clock
"only shortens a lease". It shortens it in the ledger's books and not in the PEP's, which still
uses the full `ttl`. A PEP lagging by more than `2S` therefore spends a lease the reaper has
reclaimed and re-issued. On 2026-12-04 this host's Docker VM ran 693 s ahead of the host.

CH-7, run on the old rule (migration `0015`), with three PEP logins at −60 s, 0 and +60 s and
12 s leases for 25 s (`docs/benchmarks/chaos/CH-07-before.json`): six of the slow PEP's leases
were reaped while live and 810 of its settlements were refused as reconciliation anomalies, so
the books held ৳900 of the ৳1,710 the PEPs spent. The fast PEP was refused every lease and
spent nothing. (Earlier runs of the same scenario: 806 refused, ৳858 of ৳1,664; 835, ৳918 of
৳1,753.) The pool invariant held throughout, which is why
nothing had flagged it: the failure loses spend from the books rather than overspending them.

### Decision

- For a PEP login, `ledger_acquire` stamps `granted_at` and `expires_at = granted_at + ttl` on
  the **ledger's** clock. The caller's clock is not used for either.
- The PEP counts the lease on **its own** clock, from the instant it **sent** the `ACQUIRE`:
  `LeaseGrant.on_local_clock` gives it `sent_at + (expires_at − granted_at)`. Both ledger
  clients (`SessionLedger` and the chaos harness's) use it.
- The reaper runs on the **ledger's** clock: `reap(session)` with no `now`, which the control
  plane's sweep now calls. A test can still pass one.
- The refusal of a PEP clock more than `S` ahead is removed. It existed so a far-ahead clock
  could not hold a slice past the TTL, and the ledger's clock now bounds that by construction.
- The schema owner keeps the caller's clock: it is how every ledger test places a lease in
  time, and the owner writes `leases` directly anyway.

The PEP then stops no later than `sent + ttl − S` in true time, and the reaper reclaims no
earlier than `grant + ttl + S ≥ sent + ttl + S`. No clock offset closes that `2S` gap; only a
clock *rate* error over `S / ttl` (8 %) could. CH-7 on the new rule: nothing reaped, no
anomalies, every PEP leased, and the books held exactly what the three PEPs spent (৳2,605,
`CH-07.json`).

### Rejected

- **Refusing a PEP whose clock is more than `S` off in either direction**, which is what spec 04
  §17 asked. It closes the hole too, but at the cost of availability: an honest PEP with a bad
  clock is refused every lease, as the fast PEP was in CH-7. Measuring time from the PEP's own
  request needs no assumption about offset at all.
- **Stamping every caller's lease on the ledger's clock**, the owner included. Every ledger test
  places leases in time with an injected clock, and the owner is not a PEP.

### Costs, stated

- `p_now` is now informational for a PEP login. A PEP's clock offset is no longer visible to
  the ledger, and nothing reports it.
- One test changed premise: a far-ahead clock used to be refused, and now is asserted to hold no
  slice past the TTL, which is the property the refusal protected. Another test had used a
  lagging PEP clock to make an already-expired lease, which is the hole itself; it now ages the
  lease on the ledger's clock instead.

---

## ADR-094 — A lease is never released while settlements against it are queued; audit health is on /metrics

**Status:** accepted · **Found by:** CH-6, CH-12 (`research/lease-plan.md` GAP-F) ·
**Spec:** 04 §4.5

### Context

CH-6 resets the PEP's ledger connection in place of one response in ten. In its first run,
৳3,000 was paid and ৳2,340 recorded. `LeasePool._release` drains the settlement queue before
`RELEASE` (gap 38), but `drain()` stops at the first batch the ledger does not take, so that an
unreachable ledger ends it. Under response loss that is ordinary, and the pool then released a
lease with settlements still queued: `RELEASE` returned the spent budget, and the settlements,
arriving at a closed lease, were refused (spec 04 §11). The same failure APICTA-09 measured
through a race, reached through a transient error.

CH-12 fills the disk under `audit_records`. The PEP behaved correctly: it kept the records it
could not write, refused requests once its buffer was full, and wrote every record when space
returned. But the only sign of the failing store was a log line and a counter nothing scraped.

### Decision

- `SettlementQueue.owes(lease_id)` says whether a settlement against a lease is still queued,
  and `LeasePool(owes=...)` asks it before `RELEASE`. If something is owed, the pool drains
  again every 100 ms, bounded by `retire_wait` and the lease's own expiry, as `_settled` is.
  If it is still owed at the bound, the pool **keeps** the lease (`kept_owing`): it expires and
  the reaper takes it back with what was settled. Wired in the deployed PEP, the load harness,
  the chaos stack and the benchmarks.
- The PEP's `/metrics` reports `agentiam_pep_audit_backlog`, `agentiam_pep_audit_write_failures_total`
  and `agentiam_pep_audit_records_lost_total`, read from the emitter at scrape.

### Rejected

- **Making `drain()` retry until empty.** It is also the shutdown path, where an unreachable
  ledger must end the drain rather than hang it. The question the pool needs answered is per
  lease, so the answer is per lease.
- **Releasing at the bound anyway.** That is the defect. Budget stranded for one TTL is spec 04
  §14's stated cost; books that are wrong are not.

### Costs, stated

- A lease owed past the bound strands its remainder until the reaper (at most `ttl + S` plus a
  sweep). Counted.
- Three CH-6 runs reconciled exactly after the fix (55 to 64 responses dropped each), and, with
  ADR-095 in place, sixteen more at leases of ৳100, where the PEP tops up and releases five
  times as often. The failure was intermittent before it: one of two runs lost money. So clean
  runs are evidence, not proof. `CH-06-before` reruns the scenario without the wait on every
  full chaos run and records what it loses, and `tests/unit/test_pep_pool_owes.py` pins the
  mechanism.

---

## ADR-095 — Every statement on a PEP's ledger connection is bounded

**Status:** accepted · **Found by:** CH-6 at lease size 100 (`research/lease-plan.md` GAP-F) ·
**Spec:** 04 §4

### Context

CH-6 drops one ledger response in ten. Run with leases of ৳100, so that a PEP tops up and
releases five times as often, it stalled: the test, waiting on the audit flush after the loss
ended, was still waiting ten minutes later. Task dumps showed an audit write, up to three
`RELEASE`s and an `ACQUIRE` each parked on an asyncpg reply, while Postgres held no locks and
no open transactions and every session had answered its last statement. Each call was waiting
on a connection that would never answer, and nothing bounded a statement.

Measured on this host, leases of ৳100, a run killed at 150 s: as built, **4 of 6 runs
stalled**; without ADR-094's settle-before-release wait, **1 of 10**. So the wait made the
stall far likelier (it makes more ledger calls while a settlement is owed) but did not cause
it. Why the fault proxy produces a connection that never answers was not established: making
its dropped responses an immediate reset (`abort()`) did not stop it. The lesson stands
regardless of the cause: a real network makes such connections too, from a NAT entry that
expires or a host that disappears without a reset, and TCP keepalive notices them after hours.
Until then the PEP's top-ups, releases and audit writes wait, its lease runs out and its
buffer fills, and it denies everything. That fails closed, but it never recovers on its own.

### Decision

- `make_ledger_engine` (`agentiam_controlplane.db.base`) builds the engine for every PEP-side
  ledger client with asyncpg's `command_timeout` **and** its connect `timeout`, both **5 s**
  by default. The deployed PEP reads the bound from `AGENTIAM_PEP_LEDGER_TIMEOUT_S`; a
  non-positive or non-numeric value is refused at startup.
- **A connection whose statement timed out is aborted, not closed.** A `handle_error`
  listener on the engine marks the error a disconnect, so the pool discards the connection,
  and calls the driver connection's `terminate()`, which drops the socket at once. Without
  it the bound made shutdown worse (see *Costs*): on a timeout asyncpg sends a cancel request
  on a new connection and its `close()` waits for that request with no bound, and
  SQLAlchemy's own `terminate()` first tries a graceful close, shielded from cancellation.
  Behind a black hole both wait for ever.
- The chaos stack builds its engine the same way, so the scenarios measure the deployed
  behaviour.
- Nothing else changes: a call that times out fails as an unreachable ledger already does. A
  settlement batch is left at the head and retried; an audit batch is retried (ADR-051); a
  failed `RELEASE` leaves the lease to the reaper; a failed `ACQUIRE` counts as an
  `acquire_failure`.

5 s is long enough for a top-up across CH-5's 500 ms ledger, which takes a few round trips,
and short against a lease's 60 s TTL. A call on a dead connection therefore fails while the
lease can still be topped up from a fresh connection.

### Rejected

- **`asyncio.wait_for` around each ledger call.** CH-4 measured why not: the cancellation
  lands in SQLAlchemy's greenlet bridge while asyncpg is blocked, and the driver's own cleanup
  needs the dead socket. asyncpg's timeout raises from inside the driver.
- **TCP keepalive tuning alone.** It is per OS and per socket, and at any interval short
  enough to matter it is a statement timeout by another name.
- **Postgres `statement_timeout`.** It bounds work on the server. The stall here was a client
  waiting for an answer that would never arrive, which the server cannot bound.

### Costs, stated

- A legitimately slow statement over 5 s now fails and is retried, where it used to finish.
  Nothing the PEP sends should take that long; a ledger that slow is down for the PEP's
  purposes.
- **The bound alone caused a regression, caught and fixed before acceptance.** With only
  `command_timeout`, CH-4's shutdown test went from "completes once the partition heals" to
  "never completes, even after the heal": the timed-out connection sat in asyncpg's
  unbounded wait for its cancel request. CH-4 now asserts completion, and
  `test_ledger_engine_timeout.py` reproduces the case against real Postgres behind the fault
  proxy's black hole: it failed before the abort was added and passes after.
- **It closes gap 21.** A partitioned PEP now finishes a graceful shutdown inside the
  partition: measured at **35.1 s** (`CH-04-shutdown.json`), almost all of it ADR-094's 30 s
  wait for an owed settlement, after which the pool keeps the lease for the reaper. The
  lease strands for at most TTL + S, as in CH-3.
- With the bound, CH-6 at leases of ৳100 passed **8 of 8** runs, each reconciling exactly,
  and 8 of 8 again on the final code with the abort (a ninth attempt never started: Docker
  could not bind the test container's port).
  `test_ledger_engine_timeout.py` also shows a stuck statement raising within the bound
  against real Postgres, and the next statement on the same engine succeeding.

---

## ADR-096 — The party that moves the money witnesses it: a lease's voucher, redeemed and reported by the payment rail

**Status:** accepted (2026-12-05) · **Spec:** 14 · **Found by:** the compromised-PEP experiment
(`docs/benchmarks/compromised-pep.md`)

### Context

Spec 04 §18 bounds what a compromised PEP records and holds. It does not bound what it sends:
a login that leased its share, settled 1 % and released, twenty times, was granted ৳2,276,163
in one window against a share of ৳125,000. The share counts a closed lease at `settled`, the
PEP's own number, and the upstream that executes the payments trusts the PEP by network
position alone. `research/threat-model.md` A4 names the remedy: the upstream must verify
something the PEP cannot forge.

Searched before deciding (2026-12-05). Card networks enforce agent spend limits at the network
(Visa Intelligent Commerce, Mastercard Agent Pay). x402 facilitators verify a signed payment
authorization, and arXiv 2609.00060 shows such a voucher can pay a server more than exists when
it does not reserve the balance. PayWord (1996) has vendors redeem a broker's certificate in
batches; Millicent's scrip is vendor-specific. The IETF draft Cedulon (-08, 2026-09) reconciles
signed spend receipts against payment-rail extracts and so *detects* spend that never produced
a receipt, with no stated bound and no link to the next authorization. TrustBound (arXiv
2611.19551) accounts exactly for a trusted payment service's epochs. None bounds what a
compromised enforcement point can send, or refills its budget by what an independent party saw.
Searched again after building it: **payment channels** (Solana's, launched 2026-09-03, and the
unidirectional-channel construction they follow) already have an escrowed cap and a payee that
checks signed cumulative vouchers against it, so the voucher and the payee-side check are prior
art; the funder there is the payer, at its own discretion. What this ADR adds is the refill
rule: a shared pool refilled per window by the payee's count (`research/related-work.md` §4.7).

### Decision

Spec 14. In short:

- `ledger_acquire` issues a random voucher per lease of a **witnessed** budget and stores only
  its hash. The PEP sends it as `AgentIAM-Voucher` with each request that reserved spend.
- The **witness**, the service that moves the money, claims a voucher from the ledger on first
  sight (one round trip per lease), counts every payment against it, refuses past `granted`
  or once the lease is closed, and reports its totals each second.
- A lease a witness has claimed is **held**, its budget still `leased`, until the witness
  finalizes it. The share charges a held lease at `granted` and a finalized one at
  `GREATEST(settled, redeemed)`.
- New database role `agentiam_witness`, able to call the two witness functions and nothing
  else.

The result is spec 14 §7's theorem: what witnesses move against one login's leases granted in
any window is at most its share, whatever it reports. As a by-product the ledger attributes
unreported spend to the login that hid it, within one report interval of the lease closing.

### Rejected

- **Count every closed lease at `granted`.** No witness needed, and it bounds the books, but
  not the money: the payments still never pass anything the PEP does not control. It also
  costs honest PEPs: one renewing a ৳5,000 lease every 55 s reaches a ৳125,000 share in 23
  minutes whatever it spends (`compromised-pep.md`). Witnessed, a lease is charged at
  `granted` only until its witness reports.
- **Signed vouchers verified offline.** The witness still has to report what it redeemed, or
  the refill cannot depend on it, so it needs a ledger connection anyway. Signing would add a
  key to distribute and rotate, and Postgres has no Ed25519, so the control plane would have to
  sit on the acquire path that BC-01 moved into the database. A lookup per lease costs the same
  round trip and needs no key.
- **The witness reports each payment synchronously.** A ledger round trip on every payment is
  the per-call central lock this design exists to avoid, moved from the PEP to the rail.
- **Detection only, Cedulon-style.** Reconciling reports against the rail afterwards finds the
  under-reporting PEP but bounds nothing until someone acts; the share would keep refilling at
  the reported rate meanwhile.
- **Local expiry at the witness.** Not needed for safety: a claimed lease stays held until the
  witness finalizes it, so a witness whose clock disagrees with the ledger's can delay a
  release but cannot lose money. One fewer clock to reason about.

### Costs, stated

- A released lease that a witness claimed returns to the pool one report interval late (1 s
  by default; measured 0.61 s median, 1.00 s max). A dead witness holds every lease it claimed
  until it returns: availability, not money. The alarm is a query an operator runs
  (`docs/deployment.md` §3), not something the system raises.
- The witness's first payment against each lease waits for one ledger round trip (4.69 ms
  median to a local container, with the journal's two writes; later payments 0.47 ms, the
  journal's sync, ADR-098; 0.001 ms before it).
- A witness login is one counter: the ledger binds a voucher to a login, so two processes on
  one login would each honour its whole grant. `serve_tools.py` refuses more than one worker
  for a witnessed rail; a rail that scales out shares one durable count.
- The bound rests on spec 14's W1 (the witness does not collude), W2 (its counts are durable)
  and W3 (spend reaches money only through a witness). The demo's witness counts in memory and
  does not meet W2; stated in spec 14 §9.
- `agentiam-demo` gains no package dependency: its tools app takes the witness through a
  structural hook, wired by `scripts/serve_tools.py`. The demo stack stays unwitnessed by
  default, so its beats are unchanged.

### Evidence (2026-12-05)

`scripts/run_compromised_pep_experiment.py`, real logins and a real `Witness` against Postgres
16 (`docs/benchmarks/compromised-pep.md`; pinned by
`tests/integration/test_compromised_pep_experiment.py`):

- The under-reporting login, witnessed: **৳125,000 moved through the rail, one share**, then
  `capped` on its next acquire, against ৳2,276,163 granted unwitnessed (18.2 shares). The books
  recorded ৳125,000; the ledger holds the ৳123,750 it did not settle as `redeemed − settled`
  against its login.
- Refused: a payment with no voucher (`voucher_required`), a voucher first paid after its
  lease was released (`voucher_closed`), every payment past the grant, every replay of a spent
  voucher.
- An honest PEP renewing a ৳5,000 lease 20 times, spending ৳100 each: charged ৳2,000 against
  its share, where counting at `granted` would have charged ৳100,000; no renewal refused.
- `tests/integration/test_witnessed_rail.py` runs the rail as `serve_tools.py` serves it: a
  PEP that settled ৳10 of ৳200 paid through the rail is booked at ৳200.

---

## ADR-097 — The comparison includes what card issuers already offer agents, and states what each design does to the money

**Status:** accepted (2026-12-05) · **Amends:** ADR-089 · **Output:** `docs/benchmarks/exposure.md`
· **Research:** `research/related-work.md` §4.7

### Context

ADR-096 made the bound cover money when the payee witnesses it. A search the same day found
that card issuers already sell the same property to agent builders: a virtual card per agent
with a rolling spend limit, authorized by the issuer on every purchase (Stripe Issuing documents
it for agents). Payment channels give it too, with an escrowed cap the payee checks. A reviewer's
first question is therefore "why not a card per agent?", and ADR-089's six designs could not
answer it: all of them trust the PEP's upstream, so none bounds money at all, and the one design
that does was missing.

### Decision

- **B4, issuer controls**, joins the model (`IssuerControls`): a card per PEP limited to the
  share per rolling window, under one cardholder limited to the pool; every payment authorized
  by the issuer, none while it is unreachable. B4 runs at every share AgentIAM does.
- **Every row states what its compromised PEP can send to the money**: unbounded where the
  upstream trusts the PEP (B0 to B3, Doorman, AgentIAM unwitnessed), the loss column where the
  payee verifies (B4, AgentIAM witnessed).
- **A rate sweep** compares the two that bound money as the same demand arrives in smaller
  payments, counting B4's authorizations against AgentIAM's acquires, releases and witness
  claims.

### Result (`exposure.md`)

At the same share B4 and AgentIAM lose the same in the first hour (within 0.0 points) and refuse
honest demand within 0.3 points of each other, on every profile. B4 makes every request wait for
the issuer and serves none during a two-minute outage. At a ৳0.44 mean payment B4 makes 28,392
authorizations per PEP-hour and AgentIAM 362 ledger calls (241 acquires and releases, at most
121 witness claims), 78 times fewer, none of them on a request; AgentIAM's figure does not move
with the payment rate.

### What this changes in the claim

The exposure bound itself is not AgentIAM's to claim against issuers: B4 has it. What AgentIAM
adds is the same bound **without a check on every payment**, so it survives payment rates and
rails where a per-call authorization is too slow or does not exist (metered API calls, tool
invocations, internal transfers), and it keeps serving while the ledger is unreachable for up to
a lease's life.

### Rejected

- **Leaving B4 out because it is "a different layer".** It is the deployed answer to the
  question this comparison asks; omitting it would be the first thing a reviewer finds.
- **Stand-in processing for B4.** Card networks approve some payments while an issuer is down
  (stand-in limits), which reopens exposure up to those limits. Modelled as absent, B4 is given
  its strongest bound; the outage column therefore flatters B4's safety and states its cost.

---

## ADR-098 — The witness writes each payment to a synced local journal before the money moves

**Status:** accepted (2026-12-05) · **Amends:** ADR-096 · **Spec:** 14 §5.1 · **Code:**
`agentiam_controlplane.witness_journal`, `agentiam_controlplane.witness`, `scripts/serve_tools.py`
· **Evidence:** `docs/benchmarks/voucher-model.md`, `witness-journal.md`,
`tests/integration/test_voucher_model.py`

### Context

Spec 14's bound assumed W2: the witness's count survives a restart. The witness counted in
memory and said so. Its restart claimed each voucher again and got the ledger's `redeemed`,
which is the last *reported* total, so everything accepted since that report was forgotten and
the rest of each open grant could be spent again. Spec 14 §9 described the loss as a books
error, "lower than what moved, by at most what was accepted since its last report"; it is a
money error, repeatable per crash, so unbounded under crashes an attacker can provoke. The
model check found it in four steps once a crash was modelled: `acquire 2 -> 2`, `pay 0 1`,
`crash`, `pay 0 2`, three moved against a share of two. A second, smaller effect: an in-memory witness that crashes
never finalizes a closed lease it forgot unless a payment touches it again, so the lease's
budget stays held.

### Decision

- **A journal**: one SQLite file on the rail's local disk, WAL mode, `synchronous = FULL`, one
  row per voucher the witness holds (the voucher's SHA-256, the lease, `granted`, the count,
  `closed`). SQLite is the standard library's; no dependency is added.
- **Write, then count, then pay.** The claim and every payment's new count are committed before
  the witness answers; a failed write refuses the payment (`witness_unavailable`).
- **Closed before final.** `closed` is written before the final report; the row is deleted only
  after the ledger has finalized the lease. A failed write stops the cycle before any final
  report.
- **Restart from the journal**, holding its vouchers without claiming them again, and report
  them on the first cycle.
- **A served witnessed rail refuses to start without a journal** (`AGENTIAM_TOOLS_WITNESS_JOURNAL`).
  `Witness(journal=None)` remains for tests.
- **The model checks it:** the witness's count and the money moved are separate state; as built
  a crash changes nothing, and a `no-journal` mutant makes the crash a step. The real witness is
  crashed and reopened mid-trace in the Postgres replay.

### Result

- **Model check** (`voucher-model.md`): as built, all 2,733,629 reachable states keep the bound;
  with the journal removed, a crash breaks it after 738 states, in the four steps above, and the
  random walks find it too.
- **Replay** (`tests/integration/test_voucher_model.py`): eight random traces against Postgres
  crashed the real witness 52 times, nine of them while it held counts it had not reported.
  After every crash the restarted witness held exactly the counts the model said, and the
  ledger and the money agreed with the model after every move.
- **Cost** (`witness-journal.md`, one laptop SSD): **0.44 ms per payment** at the median (p99
  0.87 ms), so one witness clears about 2,071 payments a second one at a time, against 0.002 ms
  without a journal. A voucher's first payment writes twice (0.99 ms) before its claim's round
  trip to the ledger. `NORMAL` would have cost 0.04 ms.
- **The experiment's witness journals too**, so spec 14 §8.1's payment times include the sync.

### Rejected

- **Reporting to the ledger before every payment.** Durable, but it is the per-call check (B1,
  and the issuer's authorization in B4) whose cost the design exists to avoid (ADR-097).
- **`synchronous = NORMAL`.** Survives a crash of the process but can lose the last commits on a
  power cut, which is a W2 breach exactly when the bound matters. Measured for the record.
- **Group commit.** Batching several payments into one sync raises throughput, but a payment
  then waits for the batch; not needed at the measured rate, and noted in `witness-journal.md`
  for a rail that needs more.
- **Rollback protection** (monotonic counters, as Teechain uses with SGX). A journal rolled back
  by whoever controls the rail's host is a compromised witness, which W1 already excludes;
  `deployment.md` §3 forbids restoring it from backup.

---

## ADR-099 — AgentIAM is measured against real gateways, from their own images, on six faults

**Status:** accepted (2026-12-08) · **Code:** `scripts/run_versus.py`, `scripts/versus/` ·
**Evidence:** `docs/benchmarks/versus.md` (`make bench-versus`)

### Context

Every comparison so far (ADR-089, ADR-097) ran other designs as models of their allocation
rules. That answers a design question, and a judge can fairly say the baselines are ours. The
Builders Congress needs the same question asked of software people actually deploy: give a real
gateway a spending limit, and does the limit hold when the deployment does what deployments do?

### Decision

- **Opponents, each from its project's own image, configured as its own docs say:**
  agentgateway v1.8.1 (Linux Foundation) with its local rate limit, and with its global rate
  limit (the Envoy rate limit service backed by Redis); LiteLLM proxy 1.112.2 (`main-stable`)
  with a virtual key's `max_budget`, Postgres and Redis as its production guide sets several
  instances up. Settings a doc leaves at a default stay at that default, because the default
  is what most deployments run. LiteLLM is also run a second time with
  `fail_closed_budget_enforcement: true`, its documented strict setting, so the page shows
  what the default costs and what the fix costs, rather than only the default.
- **One budget for all:** 100 payments of ৳100 (৳10,000). A rate limiter counts requests, so it
  is given 100 an hour; with every payment the same size this is the most favourable mapping
  it can have. LiteLLM prices output tokens only, each call asks for `max_tokens: 100` and the
  bank reports exactly that, so a call costs 1.0 of a budget of 100 and LiteLLM can know the
  cost before it sends the call.
- **One ground truth:** a bank stub behind every opponent counts the payments that arrived.
  AgentIAM's side is the chaos suite's real PEP stack (`tests/chaos/pepstack.py`: the real
  pipeline, lease pool, settlement queue and Postgres ledger), whose upstream is called only on
  an allowed payment; its ledger's `committed` is cross-checked against the count.
- **Six faults, each from a clean start, each run three times; the page reports the run that
  paid most:** *scale-out* (three replicas, payments spread across them); *restart* (spend to
  the limit, restart the one replica, keep paying); *store down* (one replica, stop the
  container holding the counters or the ledger after 30 payments, send 30 more, start it
  again, pay to the end); *counters down* (the same on three replicas with 90 sent during the
  outage, and for LiteLLM the store stopped is Redis, which holds its budget reservations);
  *burst* (spend to 90, then 60 at once across three replicas) and *burst on one replica*.
- **AgentIAM's share cap is set to the whole pool** for these, as `make demo-conc` does: they
  test the total, and a 25 % share would refuse honest payments the opponents allow. What a
  hijacked replica can take is the compromised-PEP experiment's question (ADR-096) and is
  reported from it, not re-run here: no opponent has a component outside the gateway that
  counts spend, so there is nothing to measure on their side.
- **The driver pauses 50 ms after a refusal**, as any client obeying a 429 would. Without it
  the first runs starved AgentIAM's in-process top-up (590 `LEASE_UNAVAILABLE` in one run) and
  idle replicas held leases they never spent; both were the harness, not the PEP, and the
  pause applies to every system alike.

### Result (2026-12-08, `versus.md`)

Paid past the budget: agentgateway's local limit, 300 of 100 on scale-out and on a burst, 200
after a restart (each replica, and each restart, gets its own 100, as its docs say); LiteLLM's
default, 185, 120 and 155 of 100 with Redis stopped on three replicas, logging *Skipping budget
reservation* on every call. Held the budget in every run: agentgateway's global limit and
strict LiteLLM, both by refusing every payment while their store was down (500 and 503), and
strict LiteLLM went on refusing all 36 payments sent after Redis was back; and AgentIAM, which
paid 0 to 27 from leases it already held while its ledger was down and refused the rest with
`LEASE_UNAVAILABLE`. In two of AgentIAM's three counters-down runs one ৳100 lease was still
held at teardown (paid 99): the budget is under-spent until the reaper reclaims it, never over.

### Correction made during the work

The first LiteLLM runs reported 150 of 100 paid on several faults. The cause was the stub: it
reported 1,000 prompt tokens for a prompt of about 20, so LiteLLM's reservation, which
estimates from the request, under-estimated every call by design of the test rather than of
LiteLLM. The stub now reports what was asked for and prices output only; every LiteLLM figure
was re-measured and those overspends disappeared. None of the discarded numbers is on the page.

### Rejected

- **Testing hosted products** (card networks, Stripe, hosted gateways): not free to run, and an
  untested claim about them is exactly what this replaces. The page names only what it ran.
- **Tuning opponents past their docs** beyond the one documented strict switch, such as
  agentgateway's `failureMode`. Where a setting would change a number, the page says so next
  to it.
- **Reading LiteLLM's own spend as ground truth.** Its key's recorded spend is written in
  batches and was read at teardown, so it can lag; it is kept in the JSON as LiteLLM's view,
  and the bank's count is the figure reported.

---
## ADR-100 — The console is redrawn in Fluent 2 with Teams indigo, a left rail and an Office status bar

**Status:** accepted (2026-12-08) · **Spec:** 15 · **Code:** `console/static/style.css`,
`console/static/icons.svg`, `console/templates/base.html`

### Context

The console is the demo's main surface, and it read as a generated dashboard: Tailwind's
slate and sky ramps, monospace capitals for labels, pills on every value and copy that
claimed more than it showed. The identity tree, the strongest view, opened on an empty
overlay. Judges and operators both read a familiar enterprise interface faster than a novel
one, and the one most of them use daily is Microsoft's.

### Decision

- **Fluent 2's tokens and anatomy**, written by hand as CSS custom properties (spec 15 §2):
  Office's neutral ramp, Fluent's status colours, Segoe UI Variable from the system.
- **Teams indigo (#5B5FC7) as the one accent.** It is plainly Microsoft, it never collides with
  the allowed, refused and escalated colours, and it is not the sky blue the old theme used.
- **A Teams-style left rail, a title bar with a command palette, a command bar per page, one
  details pane, and an Office status bar** carrying the ledger invariant.
- **Icons are vendored, not loaded:** about 30 symbols from Fluent UI System Icons (MIT,
  Microsoft) as one committed SVG sprite with its licence. It is an asset, not a runtime
  dependency: no package, no build step, no network.
- **No framework.** Jinja, htmx and d3 stay; the redesign is CSS, templates and a little script.

### Rejected

- **Fluent UI React or Fluent web components.** Either brings a JavaScript toolchain or a
  runtime package to a console that is served as static files and must work offline.
- **A web font.** Offline demo; Segoe UI Variable is already on the demo machine, and the
  fallbacks are close enough elsewhere.
- **A dark theme.** Projectors wash it out, and a second theme doubles the checking.
- **Excel green or a charcoal accent.** Green would compete with "allowed"; charcoal leaves the
  interface without a clear primary action.

---
