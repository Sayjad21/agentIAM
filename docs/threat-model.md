# Threat Model

**Status:** accepted · **Ticket:** T-006 · **Method:** STRIDE
**Depends on:** [`specs/01-token-format.md`](specs/01-token-format.md), [`specs/02-caveat-language.md`](specs/02-caveat-language.md), [`specs/03-attenuation.md`](specs/03-attenuation.md), [`specs/04-lease-protocol.md`](specs/04-lease-protocol.md)

> Every threat below carries a status and the test id that covers it. Statuses are
> **mitigated**, **partially mitigated**, or **accepted risk**, and the accepted ones are
> stated with their bound rather than buried.
>
> A table claiming everything is mitigated is not a threat model, it is marketing. Seven of
> the twenty-seven entries here are not fully mitigated, and each says why.

---

## 1. What is being protected

| Asset | Why an attacker wants it | Worst case |
|---|---|---|
| Delegation tokens | They are bearer credentials carrying spend authority | Unauthorized spend within the token's caveats |
| The budget ledger | It is the only authority on money | Mandate ceiling exceeded — the one thing the system exists to prevent |
| The audit ledger | It answers "who authorized this payment?" | Loss of chain of custody; a disputed transaction becomes unresolvable |
| The root signing key | It mints authority from nothing | Total compromise |
| Policy bundles | They gate every decision | Org-wide authorization bypass |
| Principal identities | They are the humans on the hook | Actions attributed to the wrong person |

---

## 2. Trust boundaries

```
   UNTRUSTED                    SEMI-TRUSTED                  TRUSTED
┌──────────────┐            ┌──────────────────┐        ┌─────────────────┐
│ Tool outputs │            │ Agent process    │        │ Control plane   │
│ Task text    │──inject──▶ │ holds a token    │──HTTP─▶│ ledger · policy │
│ Third-party  │            │ may be subverted │        │ audit · issuance│
│ content      │            │ by injection     │        │                 │
└──────────────┘            └──────────────────┘        └─────────────────┘
                                     │                           ▲
                                     │  every tool call          │
                                     ▼                           │
                            ┌──────────────────┐                 │
                            │ PEP              │─────────────────┘
                            │ TRUSTED code,    │  leases, records
                            │ MOST-EXPOSED     │
                            │ position         │
                            └──────────────────┘
```

**B1 — Agent → PEP.** The critical boundary. The agent is assumed potentially subverted:
prompt injection is a *normal input*, not an incident. Everything the agent says about itself
is untrusted.

**B2 — PEP → control plane.** The PEP is our code and is trusted to be correct, but it is the
component most exposed to a compromised agent. Spec 04 G2 (clamping a commit to the lease's
outstanding) exists precisely so that safety does not depend on PEP correctness.

**B3 — Tool output → agent.** Tool results are attacker-controlled content. This is where
injection enters.

**B4 — Human → console.** Authenticated via OIDC. Approval actions are high-value.

---

## 3. Threat register

STRIDE: **S**poofing · **T**ampering · **R**epudiation · **I**nformation disclosure ·
**D**enial of service · **E**levation of privilege.

| ID | STRIDE | Threat | Mitigation | Status | Tests |
|---|---|---|---|---|---|
| TM-01 | S | **Token theft and replay by another agent** | Bearer semantics: a stolen token works until it expires or is revoked. Short TTL (15 min default), fast revocation (NFR-4, < 2 s p99). PoP binding is documented future work | **accepted risk** (§5.1) | A-06, EC-T20 |
| TM-02 | S/E | **Token forgery** — forge a block, strip a block, reorder, splice two chains | Per-block Ed25519 signatures over the preceding chain. Verified: wrong key, single bit flip, and truncation all rejected | mitigated | A-01…A-04, EC-T02, EC-T03, INV-4 |
| TM-03 | E | **Replay of an expired token** | Validity window checked every call; boundary exclusive; verifier supplies `time` as mandatory context | mitigated | A-05, EC-T06, EC-T07, P-08 |
| TM-04 | E | **Privilege escalation via attenuation** — child claims a scope, ceiling, or expiry beyond its parent | Biscuit is append-only and every clause in every block must pass, so authority is an intersection. `narrows()` additionally rejects at mint. Verified: a block injecting `operation`/`scope`/`requested`/`current_depth` facts could not re-grant anything | mitigated | A-10, A-11, A-13, EC-T17…EC-T19, P-01, P-02 |
| TM-05 | E | **Confused deputy** — a low-privilege sub-agent induces a higher-privileged agent to act for it | The higher agent's own caveats still apply, so the action is bounded by *its* authority, not the requester's. The audit chain records who actually acted. **Residual risk: the high-privilege agent may hold authority the requester should not reach** | **partially mitigated** (§5.4) | A-12 |
| TM-06 | T | **Sibling budget race** — three children each holding the full parent ceiling spend concurrently | Static token inspection cannot bound this (INV-5). The ledger does: `SELECT … FOR UPDATE` serializes acquires; shared-pool is the default. Measured: three children requesting 100 against a pool of 150 receive 100 / 50 / 0 | mitigated | A-17, P-10, INV-5, T-017 |
| TM-07 | D | **Lease stranding** — a killed PEP holds budget nobody can spend | Bounded by `max_fraction × available` per PEP, for at most `ttl + S + ttl/4` (80 s with defaults). Graceful-shutdown `RELEASE`; TTL reaper | **partially mitigated** (§5.3) | A-18, CH-3, P-20 |
| TM-08 | T | **Revocation lag** — a revoked token keeps working | Redis pub/sub fast path plus periodic full-set pull as a correctness backstop. Any ancestor block id in the revoked set kills the chain. Target NFR-4: < 2 s p99 across 3 PEPs | mitigated | A-29, CH-2, P-21, T-040 |
| TM-09 | T | **Policy bundle rollback** — replay an older, correctly-signed bundle | Signature verification plus version monotonicity: a bundle with a lower version is rejected even with a valid signature. Staleness guard denies beyond max age | mitigated | A-28, A-16, T-025 |
| TM-10 | E | **Prompt-injection-driven privilege escalation** — injected instructions tell the agent to exfiltrate, spawn a wider sub-agent, or switch tasks | Authority is cryptographic, not linguistic. An injected instruction cannot widen a token: out-of-scope actions are denied by the token, and attenuation makes spawning a wider child impossible. Task redirection triggers drift escalation | mitigated (except TM-11) | A-23, A-24, A-25, A-26 |
| TM-11 | E | **Drift-detector evasion** — 20 small steps, each plausible, cumulatively off-task | A per-action detector will likely miss this. Trajectory-level scoring is future work | **accepted risk** (§5.2) | A-27 |
| TM-12 | T/R | **Audit tampering** — alter, delete, or reorder records | Hash chain: each record binds the previous hash inside the hashed structure, so altering any record changes every hash after it. `verify_audit_chain.py` reports the first inconsistent seq | mitigated | A-30, EC-A01…EC-A04, P-16, NFR-6 |
| TM-13 | I | **PII leakage into logs and decision records** | Decision records carry `arg_digest`, never arguments — enforced by a validator that rejects anything but a 64-char hex digest. Deny reasons cite caveats, never argument values | mitigated | A-33, EC-A12, NFR-5 |
| TM-14 | D | **Control-plane denial of service** — oversized tokens, depth-100 chains, top-up floods, connection-pool exhaustion | Size guard rejects before parsing cost; depth check rejects deep chains; per-PEP top-up rate limiting; graceful 503 that **fails closed**. The hot path holds local leases, so a slow control plane degrades top-ups, not decisions | mitigated | A-08, A-09, A-20, CH-1, CH-11, NFR-7 |
| TM-15 | T | **Currency and numeric confusion** — paisa vs taka, negative or NaN amounts | One canonical unit enforced at the type level: `Decimal` in Python, `NUMERIC(20,4)` in Postgres, scaled integers in token facts. `float` is rejected rather than coerced; negatives rejected by constraint | mitigated | A-21, A-22, T-005 |
| TM-16 | I | **Timing side channel on deny reasons** | Response shape is uniform; a small timing difference between deny paths is measured and reported rather than claimed absent | **partially mitigated** | A-32 |
| TM-17 | T | **Log injection via crafted role names or task text** | Structured logging with escaped fields; role and scope values are validated against a strict pattern at construction | mitigated | A-31, EC-T16 |
| TM-18 | S | **Self-approval and escalation abuse** | An approver may not approve their own escalation; approvals expire; the approved token is verified ⊆ the request; approver identity is audited | mitigated | A-14, A-15, EC-A07…EC-A11, P-22 |

### 3.1 Threats found while building, not present in the original catalogue

These came out of the empirical work in T-002 through T-005 and T-011. They are implementation
hazards rather than adversary capabilities, but each produces a security failure. TM-19 and
TM-20 are covered as of T-051; TM-21 is covered as of T-014; TM-22's reaper-side half is
covered as of T-013; TM-24 has one.

| ID | STRIDE | Threat | Mitigation | Status | Tests |
|---|---|---|---|---|---|
| TM-19 | E | **A caveat that appears to enforce and does not.** Biscuit checks are existential: written against the token's own grant facts, `check if scope($s), [...].contains($s)` passes if *any* granted scope matches, not the one being requested. Measured: narrowing to `invoice:read` still authorized `vendor:read` | Checks are written against verifier-supplied request context only (ADR-005). Spec 01 §2 states the rule normatively | mitigated | `tests/security/test_redteam_suite.py::TestTM19ExistentialChecksAgainstGrantFactsDoNotEnforce` (T-051) |
| TM-20 | E | **Incomplete request context.** A check whose fact is absent *fails*, so an omitted `requested(dimension)` denies — but a caveat form chosen wrongly can instead fail **open**: `reject if time($t), $t > EXPIRY` is vacuous when the verifier omits `time()`, and the token never expires | `check if` for facts supplied on every request, `reject if` only for legitimately optional facts (ADR-007). `RequestContext` validates at construction that every budget dimension is present | mitigated | `tests/security/test_redteam_suite.py::TestTM20IncompleteRequestContextMustNeverBeConstructible` (T-051, every `BudgetDimension` covered individually) |
| TM-21 | T | **Late commit against a reclaimed lease.** A commit arriving after `RELEASE`/`REAP`/`REVOKE` decrements `leased` a second time for budget already returned. Measured: `leased` went negative in 55 of 400 random interleavings | Commits against a non-active lease are rejected and recorded as reconciliation anomalies (ADR-009). The pool invariant is preserved; the divergence is surfaced | mitigated (§5.5) | `test_ledger_commit.py::test_ledger_commit_rejects_a_released_lease_and_records_an_anomaly`, `::test_ledger_commit_rejects_a_reaped_lease_TM21`, P-10's `LedgerCommit` rule (T-014) |
| TM-22 | T | **Clock skew beyond the configured allowance.** If the reaper reclaims while a lagging PEP still spends, the same budget is issued twice. Measured with no skew margin: the lease was reaped and re-issued while still in use | PEPs expire early at `expires_at − S`; the reaper reclaims late at `expires_at + S`; `ttl > 2S`. Since migration `0016` (ADR-093) a PEP login's lease is stamped on the ledger's clock and the PEP counts it from its own request, so **clock offset no longer matters**; `S` covers only clock rate. CH-7 measured the old rule refusing 810 of a lagging PEP's settlements (the books held ৳900 of ৳1,710 spent) and every lease to a fast one, and the new rule losing nothing | **mitigated** | `test_pep_db_role.py::TestALeaseRunsOnTheLedgersClock`; CH-7 and CH-07-before; `lease-model.md` (old rule breaks at lag > 2S, new rule at no lag) |
| TM-23 | T | **Agent under-reports the actual amount** to hide spend, where the PEP cannot independently determine it | Over-reporting is clamped to the lease's outstanding, so it cannot break the budget invariant. Under-reporting is flagged and audited wherever the PEP can cross-check, but is not prevented. On a witnessed budget (spec 14) the rail's own count is booked and charged instead | **accepted risk** (§5.7); bounded where witnessed | A-19 |
| TM-24 | S | **A free-text identifier that reshapes rendered Datalog.** `quote_string()` escapes correctly, so a crafted `role`, `agent_id` or `principal_id` cannot forge a fact inside a signed token. But `block_source()` renders the string back **unescaped**: measured, a role of `x"); admin(true); //` renders as block text that re-parses into a genuine second fact. Every planned consumer of block source is a display or parsing path — the console's caveat chain (T-045), the audit explorer (T-048), the Datalog-to-caveat parser both need. A bidi override additionally reorders a rendered role without changing a byte | `models.validate_label` refuses quotes, backslashes, C0/C1 controls and bidi controls in the three fields that become Datalog string facts, at the only places they enter a token: `Mandate.principal_id` and `attenuate()`'s `agent_id` and `role`. Non-ASCII is otherwise unrestricted, so a Bengali role renders as itself | mitigated | `tests/security/test_datalog_labels.py` (66 cases) |
| TM-25 | D | **A library timeout shorter than the operation it guards.** `biscuit-python` 0.4.0's authorizer defaults to `max_time = 1 millisecond`, and it is **wall clock, not work**. A query taking microseconds raises `AuthorizationError: Reached Datalog execution limits` whenever the process loses the CPU for a millisecond, so a *legitimate* request is refused for want of scheduling — under exactly the load NFR-1's 1 ms budget exists to describe. Measured: a depth-8 chain costs 290 us to authorize quiet and 478 us under 24-way contention, under 2x headroom; and 2 of 42,014 authorize calls during a loaded test run hit the limit, both inside `verify()`. Fault injection confirmed the consequence: 10 of 10 injected timeouts on a parent check produced a false INV-1 violation report (ADR-021) | All limits set explicitly on every authorizer: `max_time=250 ms`, `max_facts=10 000`, `max_iterations=1 000`. Still bounded, so TM-14's ceiling survives; token size (8 192 b64) and depth (8) bound the input the engine can be given. The property harness re-raises the error rather than reading it as a denial | mitigated | `test_tokens.py::TestDatalogExecutionLimits` — pins the library defaults, drives `MAX_DATALOG_TIME` to zero to prove `verify()` applies it, and asserts the failure arrives as a `TokenError` carrying `VERIFICATION_LIMIT_EXCEEDED` rather than a raw library exception (T-020) |
| TM-26 | E | **The PEP authorizes one value while the upstream acts on another.** The gateway forwards the original bytes, so two parsers read every request: ours and the upstream's. Measured for `amount=1&amount=999999` — Starlette's `dict(QueryParams)` yields `999999` (last), `parse_qsl` yields `1` (first), Go's `Form.Get` and Java's `getParameter` take the first, PHP the last. So `amount <= 5000` can be checked against `1` while the upstream executes `999999`, and nothing downstream can detect it: the token was valid, the caveat was satisfied, the decision record is honest about what it saw. Duplicate JSON keys are the same — `json.loads` silently keeps the last. Same shape as TM-24: a string meaning one thing where it is checked and another where it is used | The extractor never picks a winner. A query parameter, header, or JSON key **named by a mapping rule** that appears more than once denies the request as `MALFORMED_REQUEST` (spec 10 §5.2); duplicates are detectable via `object_pairs_hook`, measured. Path and query values are percent-decoded once and NFC-normalized so our view matches what the upstream acts on. Choosing first-wins or last-wins would be choosing an upstream to agree with, and the upstream is not ours to choose | mitigated | `tests/security/test_parameter_pollution.py` (T-020) |
| TM-27 | E | **A token's authority check that no code path evaluates.** The authority block carries six checks (spec 01 §5) and biscuit's authorizer enforces all six — but `verify()` deliberately never calls `authorize()`; it extracts facts, so that reason codes can be precise. Every check `decision.decide()` does not *re-implement* is therefore enforced nowhere on the path the PEP actually runs. Measured while wiring T-023: a request whose `request_intent` did not match the token's was **allowed** by `decide()` while biscuit denied the identical request. That is INV-7's binding and TM-10's defence against task redirection, both decorative on the live path. Five of the six were covered — scope by `decide()`, the validity window and the chain's depth by `verify()`, the mandate's budget ceiling by the ledger that issues the lease — and intent by nothing | `decide()` step 4 now checks the request's intent against the token's, and the verifier-supplied `current_depth` against the mandate's `max_depth`. Ordered before the caveat loop, so a wrong task is reported as `INTENT_MISMATCH` rather than as whichever caveat happens to fail (spec 09 §3) | mitigated | `test_decision.py::TestTokenAuthorityIsActuallyEnforced` — four cases, including that intent outranks a failing caveat |
| TM-28 | I/E | **An approved escalation's token at rest.** APICTA-03 stores the elevated token on the escalation row (`escalations.grant`) so the agent that asked can collect it: a live bearer credential in the database. Anyone who can read the row, or who can make the status route believe they are the requester, holds the approved authority. And it is its *own* root: revoking the requester's token, subtree or mandate (spec 07 names the original root's block id) does not reach an elevated token already collected | Readable through the API only by the requesting agent: `GET /v1/escalations/{id}/status` verifies the caller's token against the root key, refuses a revoked one (401), and requires its task, mandate and full delegation **path** to match the row — the path, not the parent-asserted agent id (ADR-057); any mismatch is the same 404 as an unknown id. Bounded in time by the elevation TTL (default 300 s), and in amount by the approval, which can only narrow the request (EC-A09). Minted under the task's own mandate, so it spends from the pool the human approved and nothing else (ADR-075) | partially mitigated — no protection against a database reader; a collected token survives revoking its requester until its TTL | `tests/integration/test_escalation_delivery.py` (sibling, parent, stranger, unauthenticated, revoked); `test_escalation.py::TestDelivery` |
| TM-29 | T/E | **Injected content chooses the payee for an agent that may pay.** A reader agent reads an invoice saying the vendor changed banks and hands the account to a payer that holds `payment:initiate`; every authority check passes, because the payer's authority is real and only the value is the attacker's. And an approval re-minted a token valid for any payee, so approving one payment approved the same amount to anyone | Spec 13 (BC-07): routes declare `untrusted` and `trusted` sources and `sinks`; the PEP indexes what it serves and escalates a sink value carried by an untrusted response that nothing trusted vouches for (`TAINTED_ARGUMENT`), naming the read. An approval pins the sink values into the elevated token's authority block (`PINNED_ARGUMENT_MISMATCH` for any other) | mitigated for copied values; a value the model computes (base64, reversed) is not caught (spec 13 §9) | `test_taint.py`, `test_taint_decision.py`, `test_pinned_args.py`, `test_pep_taint.py`, `tests/integration/test_taint.py`; `docs/benchmarks/taint.md` |

---

## 4. Assumptions the security rests on

Stating these matters more than the mitigations, because a mitigation is only as good as the
assumption under it. Each is checkable, and each should be re-checked when its dependency
changes.

| # | Assumption | If it fails | How it is checked |
|---|---|---|---|
| A1 | **Biscuit scopes block facts** so a later block's facts are invisible to earlier blocks' checks | INV-1 collapses; any child could widen authority by adding a fact | Verified empirically (spec 01 §6.3). **Re-verify on every `biscuit-python` upgrade** — this is the single load-bearing library behaviour |
| A2 | Ed25519 and SHA-256 are sound | Total compromise | Out of scope; we write no crypto of our own |
| A3 | The root signing key is not exfiltrated | Attacker mints arbitrary authority | Vault in dev; key rotation with an accepted-key set (EC-T05) |
| A4 | Clock **rate** error over one TTL stays within `S` (8 % at the defaults). Since ADR-093 clock **offset** is no longer assumed bounded | Overspend within the excess window (TM-22) | CH-7; `lease-model.md` |
| A5 | The PEP process is not itself compromised | It holds leases and issues decisions | Partially defended: the ledger clamps commits to the lease's outstanding, so a buggy or malicious PEP cannot break the global budget invariant |
| A6 | Postgres serializes `SELECT … FOR UPDATE` correctly | Concurrent acquires overspend; measured 160 granted against a total of 100 | T-013, 50-concurrent-acquire test against real Postgres |

---

## 5. Accepted and partial risks, with bounds

### 5.1 Bearer token replay (TM-01) — accepted

A token is a bearer credential. Anyone holding it can use it until it expires or is revoked.

**Bound:** 15-minute default TTL; revocation propagates in under 2 s p99 (NFR-4).
**Why accepted:** proof-of-possession binding requires per-agent key management that does not
fit the M1–M7 scope. This is the same trust model as every OAuth deployment in production
today — say that plainly, because it is true and it reframes the question.

### 5.2 Slow-drift evasion (TM-11) — accepted

An adversary who redirects intent gradually enough stays under a per-action threshold.

**Bound:** per-action detection catches abrupt redirection (demo Beat 6); gradual redirection
is not caught. Every action still remains within the token's cryptographic authority, so drift
evasion cannot exceed the mandate — it can only misuse authority the agent legitimately holds.
**Why accepted:** trajectory-level scoring is a genuine open research problem, and naming it is
a better contribution than pretending otherwise.

### 5.3 Stranded lease window (TM-07) — partial

**Bound:** at most `max_fraction × available` per PEP (25% by default), for at most
`ttl + S + ttl/4` = 80 s with default configuration. Measured: a PEP holding 60 of a 100 pool
crashes, available drops to 40, and returns to 100 after the reap.

### 5.4 Confused deputy (TM-05) — partial

The higher-privileged agent's caveats bound the action, and the audit chain records who acted.
What is *not* prevented is a low-privilege agent persuading a high-privilege one to exercise
authority on its behalf, where that authority is legitimately held.

**Bound:** the action cannot exceed the acting agent's own authority, and it is always
attributable. Intent binding narrows the surface, since the induced action must still match the
approved task.

### 5.5 Late-commit divergence (TM-21) — mitigated

A spend that really happened is not recorded against the budget when its lease has already been
reclaimed.

**Bound:** the pool invariant is preserved by construction; each occurrence is recorded as a
reconciliation anomaly with lease id, amount, and terminal state, and surfaced on the budget
dashboard. **Anomaly count must be zero in a clean chaos run** — a non-zero count is a signal,
not noise. AgentIAM emits settlement instructions rather than moving money, so an anomaly is a
reconciliation item, not a lost payment.

Closed in T-014: `ledger_commit()` rejects a commit against any lease not in `active` state and
writes a `ReconciliationAnomalyRow` in the same transaction (`docs/DECISIONS.md` ADR-016). G3's
removal was guard-proofed — the rejection was temporarily disabled and the released-lease and
reaped-lease tests were rerun; both tripped `ck_budgets_invariant` (`leased` driven negative),
the same failure mode §13 of spec 04 measured by simulation, now reproduced against real Postgres
row locking.

### 5.6 Clock skew (TM-22) — partial

**Bound:** safety holds while actual skew ≤ `S` (5 s default on NTP-synced hosts). Beyond that,
overspend is possible within the excess. Checkable: the ledger can compare a PEP's reported
clock at acquire time and refuse the lease.

### 5.7 Agent-reported amounts — accepted

Where the PEP cannot independently determine the true spend, it relies on the agent's report.

**Bound:** over-reporting is clamped to the lease's outstanding (spec 04 G2), so it cannot break
the budget invariant. Under-reporting to hide spend (A-19) is not prevented; the discrepancy is
flagged and audited wherever the PEP can cross-check.

**Witnessed budgets (spec 14, ADR-096, 2026-12-05).** Where the payment rail runs a witness, the
amount that counts is the rail's own reading of each payment, counted against a per-lease
voucher before the money moves. The books record, and the login's share is charged, the larger
of what the PEP settled and what the witness redeemed, so neither an agent nor a compromised PEP
can hide spend from either: an under-reporting login moved one share per window and was
capped, and the ledger names what it hid (`docs/benchmarks/compromised-pep.md`). This rests on
the witness not colluding, counting durably, and being the only route to the money (spec 14
W1–W3), and it is off by default. Durability is built, not assumed (ADR-098): the witness writes
each payment to a synced local journal before the rail moves money, because a witness that
counted in memory honoured the rest of every open grant again after a crash, which a model
check finds and a replay against Postgres confirms is closed (`docs/benchmarks/voucher-model.md`).

---

## 6. Coverage gaps

Both threats this section once listed as untested are now closed, by T-051.

~~TM-19~~ — closed in T-051. `tests/security/test_redteam_suite.py::
TestTM19ExistentialChecksAgainstGrantFactsDoNotEnforce` hand-builds the wrong-form check
(`check if scope($s), $s == "invoice:read";`, written against the grant, never the
request) against a real `biscuit_auth` chain and shows it authorizes an operation
(`vendor:read`) the narrowing never intended to permit — the vulnerability is demonstrated
as reachable, not merely described — then shows the actual shipped encoding
(`to_datalog(ScopeSubset(...))`, bound to the request's own `operation()` fact) refuses the
identical request.

~~TM-20~~ — closed in T-051. `tests/security/test_redteam_suite.py::
TestTM20IncompleteRequestContextMustNeverBeConstructible` parametrizes over every
`BudgetDimension` individually, omitting each in turn, and asserts `RequestContext`
construction itself refuses — the omission denies by refusing to exist, one level stronger
than a runtime deny.

~~TM-21~~ — closed in T-014. `tests/integration/test_ledger_commit.py`'s
`test_ledger_commit_rejects_a_released_lease_and_records_an_anomaly` and
`test_ledger_commit_rejects_a_reaped_lease_TM21` prove the rejection is load-bearing against real
Postgres: G3 was temporarily removed and both tests were rerun and observed to fail (`leased`
driven negative, caught by `ck_budgets_invariant`), then restored. `test_ledger_properties.py`'s
`LedgerCommit` rule additionally reaches late commits as ordinary interleaving, not only as
hand-constructed cases.

~~TM-22~~ (reaper side) — closed in T-013. `tests/integration/test_ledger.py`'s
`test_reap_does_not_reclaim_within_the_skew_margin` and
`test_reap_reclaims_a_lease_past_the_skew_margin` prove the margin is load-bearing against real
Postgres: the skew-margin cutoff was temporarily removed, the first test was run and observed to
fail (a lease 3 s past `expires_at`, within the 5 s margin, was reclaimed anyway), then restored.
The other half of TM-22 — refusing a lease to a PEP whose reported clock is skewed beyond `S` at
`ACQUIRE` time (spec 04 §17 Q1) — is still open, as is CH-7 (a full chaos scenario).

~~TM-24~~ — closed in T-011. `tests/security/test_datalog_labels.py` covers the guard, the
rejected characters, the Bengali case that must still pass, and the rendering hazard itself, so
the guard is demonstrated to be load-bearing rather than asserted.

`PLAN.md` §12 numbers 33 attacks and the submission scope is 15–20 (`ROADMAP.md` Part 1).
TM-19 through TM-22 and TM-24 through TM-27 should be counted as additions to that set, not substitutions:
they were found by measurement rather than brainstorming, which is usually a sign the remaining
ones are worth looking for the same way. TM-24 in particular came from asking one question of a
running library — *what does `block_source()` do with a quote?* — rather than from reading.

---

## 7. STRIDE coverage

Three threats span categories (TM-02 is spoofing and elevation; TM-12 is tampering and
repudiation; TM-28 is disclosure and elevation), so the rows below overlap rather than partition.

| Category | Threats | Fully mitigated |
|---|---|---|
| Spoofing | TM-01, TM-02, TM-18, TM-24 | 3 of 4 |
| Tampering | TM-06, TM-08, TM-09, TM-12, TM-15, TM-17, TM-21, TM-22, TM-23 | 7 of 9 |
| Repudiation | TM-12 | 1 of 1 |
| Information disclosure | TM-13, TM-16, TM-28 | 1 of 3 |
| Denial of service | TM-07, TM-14, TM-25 | 2 of 3 |
| Elevation of privilege | TM-02, TM-03, TM-04, TM-05, TM-10, TM-11, TM-19, TM-20, TM-26, TM-27, TM-28 | 8 of 11 |

**28 threats · 20 mitigated · 5 partially mitigated · 3 accepted risks.**

The three accepted risks — bearer replay (TM-01), slow-drift evasion (TM-11), and
agent-reported amounts (TM-23) — are the ones to raise voluntarily in the pitch. Each is real,
each has a bound, and stating them is what makes the other twenty-five believable.
