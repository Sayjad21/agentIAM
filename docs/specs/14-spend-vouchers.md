# Spec 14 — Spend Vouchers: the Money a Compromised PEP Sends, Bounded by Whoever Moves It

**Status:** accepted (2026-12-05, measured) · **ADR:** ADR-096, ADR-098 (the journal) ·
**Research:**
`research/lease-plan.md`
**Depends on:** [`04-lease-protocol.md`](04-lease-protocol.md) §4 (the lease), §9.4 (the
clocks), §18 (the PEP's database boundary and the per-login share)
**Code:** migration `0017`, `agentiam_controlplane.db.voucher` (the ledger calls),
`agentiam_controlplane.witness` (the redeeming side), `agentiam_controlplane.witness_journal`
(its durable count, §5.1), `agentiam_core.voucher` (the header's
name), `agentiam_pep` (`pool`, `pipeline`, `headers`, `app`: the header), `agentiam_demo.tools`
(the demo's payment rail), `scripts/serve_tools.py` (serves the rail witnessed),
`scripts/provision_db_roles.py` (witness logins), `scripts/run_compromised_pep_experiment.py`,
`scripts/voucher_model.py` and `scripts/run_voucher_model_check.py` (§7, checked)
**Tests:** `tests/integration/test_spend_vouchers.py`, `test_witnessed_rail.py`,
`test_compromised_pep_experiment.py`, `test_voucher_model.py`; `tests/unit/test_witness.py`,
`test_witness_journal.py`, `test_voucher_model.py`, `test_serve_tools.py`,
`test_provision_db_roles.py`, and the voucher cases in `test_pep_pool.py`,
`test_pep_pipeline.py`, `test_pep_headers.py`, `test_demo_tools.py`

> A compromised PEP that settles 1 % of what it spends and releases its lease was granted 18
> times its share in one window (`docs/benchmarks/compromised-pep.md`). The share counts a
> closed lease at what the PEP *settled*, and the PEP chooses that number. This spec makes the
> party that actually moves the money count it instead, and charges the share by that count.

---

## 1. What this adds, and against whom

The adversary is **A4, a compromised PEP** (`research/threat-model.md`): arbitrary code in a
PEP process, its live leases, and its own database login, which may call the ledger's
functions and write no ledger table. Spec 04 §18 bounds what A4 can **record and hold**. It
does not bound what A4 **sends**, because a payment the PEP never reports never reaches the
ledger, and the upstream that executes it trusts the PEP by network position alone.

This spec adds one party that A4 does not control, the **witness**: the service that moves the
money (a payment rail, a payment provider's API, the demo's `tools` service). The ledger issues
each lease a **voucher**. The witness honours a payment only against a live voucher, never
past the lease's `granted`, and reports what it redeemed to the ledger. The ledger charges a
login's share, and holds a lease's budget, by what the witness redeemed.

**The claim (§7):** for a witnessed budget, the money the witness moves against the vouchers of
one login's leases granted in any window of length `W` is at most that login's share,
`max_fraction × total`, whatever the login reports. With `k` compromised logins it is at most
`k` shares, and never more than `total`.

## 2. Parties and what each is trusted for

| Party | Trusted for | Not trusted for |
|---|---|---|
| **Ledger** (Postgres and its functions) | Everything it computes. A5 is out of scope | — |
| **PEP** | Nothing in this spec | Any number it reports; which requests carry which voucher |
| **Witness** | Counting what it redeems against each voucher, durably, before money moves; reporting those counts; refusing past `granted` | Nothing else. It cannot forge a voucher or claim another witness's |

Assumptions the bound rests on, each stated where it is used:

- **W1** — the witness does not collude with the PEP. A witness that colludes can move money
  without any voucher, so no ledger design bounds it.
- **W2** — the witness's per-voucher count is durable: a redemption it has accepted is never
  forgotten, across restarts. The witness keeps it in a journal (§5.1, ADR-098); without one, a
  crash breaks the bound, not only the books.
- **W3** — every spending request reaches the money through a witness. A route that spends
  without one is outside the bound, as it is today.

The bound does **not** assume anything about clocks. A lease's budget is held until the
witness says it has stopped (§6.3), so a witness and a ledger that disagree about the time can
only delay a release, not lose money.

## 3. The voucher

- `ledger_acquire` issues a voucher for a lease of a **witnessed** budget
  (`budgets.witnessed`, default false) and returns it once, as `o_voucher`. A budget that is
  not witnessed gets none, and behaves exactly as before.
- A voucher is 64 hex characters drawn from two `gen_random_uuid()` values (244 random bits).
  The ledger stores only its SHA-256 (`leases.voucher_hash`, unique), so a read of the table
  does not yield a spendable voucher.
- A voucher names nothing. Whoever presents it to a witness spends against its lease, up to
  `granted`, until the lease closes. It is a bearer secret, like the token, and travels over
  the same TLS.

## 4. Carrying it: the PEP

- `LeaseGrant` carries the voucher; the pool keeps it with the lease.
- When the pipeline has reserved spend against a lease that has a voucher, the PEP adds
  `AgentIAM-Voucher: <voucher>` to the upstream request. The reservation, and so its lease, is
  known before the request is built (spec 09 step 8), so this touches no network.
- The PEP removes any `AgentIAM-Voucher` header the agent sent. An agent never holds a
  voucher; a header from one is either a mistake or a probe.
- A request that reserves nothing carries no voucher, so a read never discloses one.

An honest PEP needs nothing else. A compromised one may send any voucher it holds with any
request, or none; §5 and §6 are written so that neither choice moves the bound.

## 5. The witness

The witness keeps, for each voucher it has seen: the lease id, `granted`, `redeemed` (its own
count), and whether the lease is **closed** to it. On a spending request:

1. **No voucher** → refuse (`402`, `voucher_required`).
2. **Unknown to this witness** → **claim** it: `ledger_voucher_claim(voucher)`. The ledger
   binds the lease to this witness's login (`leases.redeemer`) on the first claim and returns
   `granted` and what the ledger already holds as redeemed. A claim is refused for an unknown
   voucher, a lease that is not active, or a lease another witness has claimed → refuse the
   payment (`402`, with the reason).
3. **Closed** → refuse (`402`, `voucher_closed`).
4. **`redeemed + amount > granted`** → refuse (`402`, `voucher_exhausted`).
5. Otherwise write `redeemed + amount` to its journal (§5.1, W2), then count it, then move
   the money.

The amount is the witness's own reading of the payment, never a figure the PEP supplies.

**Reporting.** Every `report_interval` (1 s by default) the witness calls
`ledger_witness_report(vouchers, totals, final)` with every voucher it holds open. The ledger
raises each lease's `redeemed` to the reported total (never lowers it) and returns, for each,
whether the lease is still active. For each one that is not, the witness marks it closed,
refusing from then on, and in the same cycle reports it again with `final = true`. Anything it
accepted between the two calls is in the final total, because it closed the voucher before
sending it.

**One counter per witness login.** The ledger binds a voucher to a *login*, not to a process.
Two processes on one witness login would each claim the same voucher successfully and each
count to `granted`, so a witness login is one counter: one process, or several sharing one
durable count (W2). `scripts/serve_tools.py` refuses `--workers` above 1 for a witnessed rail
for this reason.

**Shutdown.** The witness reports once more as it stops, so a graceful restart loses nothing
even without a journal. A crash loses nothing either, because of the journal (§5.1).

### 5.1 The journal (W2, ADR-098)

A witness that counts only in memory forgets, on a crash, what it accepted since its last
report. Its next claim of the voucher returns the last *reported* total, so it honours the rest
of the grant again: each crash can move up to `granted − reported` more against one lease, and
a crash the attacker can provoke repeatedly makes that unbounded. The model's `no-journal`
mutant finds the trace (§7). The witness therefore keeps a **journal**: a local SQLite database
(WAL, `synchronous = FULL`, so a commit survives power loss), one row per voucher it holds, with
the voucher's SHA-256 (never the voucher), the lease, `granted`, its count, and whether the
voucher is closed. Three rules:

1. **Write, then count, then pay.** A payment's new count is committed to the journal before
   the witness counts it in memory and before it answers. A failed write refuses the payment
   (`witness_unavailable`). A crash after the write and before the money moves leaves the
   count above what moved, which costs the owner, not the bound.
2. **Closed is written before the final report.** When the ledger says a lease has closed, the
   witness writes `closed` first, then refuses the voucher, then reports it as final; it deletes
   the row only after the ledger has finalized the lease. So a row that says open never belongs
   to a finalized lease.
3. **A restarted witness starts from the journal.** It loads every row, holds those vouchers
   without claiming them again, and reports them in its first cycle, which also finalizes those
   whose lease closed while it was down. An in-memory witness never finalizes a closed lease it
   forgot unless a payment touches it again, so the journal also stops a crash from holding
   budget forever.

The journal is the witness's own state on its own host: an adversary who can roll it back
controls the witness, which W1 excludes. It must live on a local file system (SQLite's WAL uses
shared memory). A witnessed rail refuses to start without one (`scripts/serve_tools.py`).

## 6. The ledger

### 6.1 Schema (migration `0017`)

- `budgets.witnessed boolean NOT NULL DEFAULT false`. Set by the schema owner.
- `leases.voucher_hash bytea UNIQUE NULL`, `leases.redeemer text NULL`,
  `leases.redeemed numeric(20,4) NOT NULL DEFAULT 0`, `leases.finalized_at timestamptz NULL`;
  `CHECK (redeemed >= 0 AND redeemed <= granted)`.
- A group role `agentiam_witness` (NOLOGIN) with `EXECUTE` on `ledger_voucher_claim` and
  `ledger_witness_report` only, and a `provision_witness_login` beside `provision_pep_login`.
  A PEP login cannot call either; a witness login cannot call the PEP's three.

### 6.2 A lease is **held** while a witness may still redeem it

A lease is *held* if it is active, or if a witness has claimed it and not finalized it.

- **Retire** (release, expiry, revocation) of a lease no witness has claimed returns
  `granted − settled` to the pool and sets `finalized_at`, as today. No witness can claim it
  afterwards: a claim needs an active lease, and both take the lease's row lock.
- **Retire of a claimed lease** sets `state` and `closed_at` but returns nothing. The budget it
  holds stays `leased` until the witness finalizes it.
- **Finalize** (`ledger_witness_report` with `final = true`, by the lease's redeemer, on a lease
  that is not active): `spent = GREATEST(settled, redeemed)`; `committed += spent − settled`;
  `leased −= granted − settled`; `finalized_at = now`. The pool gets back `granted − spent`.
  Finalizing twice is a no-op.

### 6.3 The share charges what was witnessed

`ledger_acquire`'s draw for a login (spec 04 §18.3) becomes:

```
charge(l) = granted                        if l is held
          = GREATEST(settled, redeemed)    otherwise
drawn     = Σ charge(l) over the login's leases that are held or closed in the last W
```

For a budget that is not witnessed, no lease is ever claimed, `redeemed` stays 0, and this is
spec 04 §18.3's rule unchanged.

### 6.4 What the books then say

`committed` includes what the witness redeemed beyond what the PEP settled. A lease whose
`redeemed` exceeds its `settled` after finalization is **unreported spend**, attributed to its
`holder`: the ledger has detected the PEP that under-reported, at the latest one report
interval after the lease closed. The reverse, `settled > redeemed`, is a PEP that settled a
payment the witness refused; it stays in the books, which over-state and never under-state.

## 7. The bound

**Theorem.** Let `B` be a witnessed budget, `L` a login, `cap = max_fraction × total`, and `I`
any interval of length `W`. Under W1–W3, the money witnesses move against vouchers of `L`'s
leases on `B` granted in `I` is at most `cap`.

*Proof.* A witness moves money against a voucher only after counting it (§5 step 5), never past
`granted` (step 4), and never after the lease is finalized (it closes the voucher before its
final report, and a finalized lease accepts no new claim). So for every lease `l`, the money
moved against `l` is at most `redeemed(l)`, and `redeemed(l)` is final once `l` is finalized.

`charge(l) ≥` the money that will ever be moved against `l`, at every instant: while `l` is
held, `charge(l) = granted(l) ≥ redeemed(l)` and no more can be redeemed than `granted`; once
finalized, `charge(l) = GREATEST(settled, redeemed) ≥ redeemed(l)`, which no longer changes.

Let `g` be the last grant to `L` on `B` in `I`, at time `t`. Every lease of `L` granted in `I`
was granted no later than `t` and is, at `t`, either held or closed at or after its grant,
so within the last `W` of `t`. All of them are therefore in `drawn` at `t`, with `l = g`
itself added by the grant, and `ledger_acquire` grants only if the result is at most `cap`
(G1 serializes this under the budget's row lock). Summing, the money moved against leases of
`L` granted in `I` is at most `Σ charge(l) ≤ cap`. ∎

**Corollaries.** `k` logins under one compromised operator: at most `k × cap`. Every login
together: at most `total`, because a held lease's `granted` stays in `leased` until it is
finalized and `committed + leased + allocated ≤ total` is a table constraint.

**Checked** (`docs/benchmarks/voucher-model.md`). `scripts/voucher_model.py` states this spec as a
state machine: an adversarial login that acquires, under-settles, releases and pays in any
order, and an honest witness whose report and final report are separate steps, so payments
interleave with both. As built, all 2,733,629 reachable states within its bounds keep the bound,
and 159,680 steps of random walks at larger bounds find no violation. Each of six safeguards the
proof uses is necessary: charging a closed lease at `settled`, releasing a claimed lease before
the witness reports, a witness that does not refuse past `granted`, a voucher claimable after
its lease closed, a witness that honours a voucher after its final report, and a witness
without a journal (§5.1) each break the bound in three to seven steps. The model is tied to the
code by `tests/integration/test_voucher_model.py`, which replays random model traces through the
real ledger functions and the real witness, crashes included, and compares every column after
every move. The corollary for `k` logins is measured: `min(k × cap, total)` exactly, for `k` = 1
to 5 (`tests/integration/test_collusion.py`).

What the theorem does not say: that the money moved was *authorized* by a policy. A4 still
chooses which payments to make inside its share. The share is the bound on that choice, as
spec 04 §18.3 already says; this spec makes it hold for money, not only for the books.

## 8. What this costs, and the evaluation it needs

| Cost | Where | To measure |
|---|---|---|
| One ledger round trip per **lease**, at the witness, on the first payment of each lease | The witness's first payment per lease | Its latency, against payments that need no claim |
| A released lease stays held until the witness's next report | The pool's availability | Hold time (≈ `report_interval`), and refusals for honest PEPs under renewal, witnessed vs not |
| A dead witness holds every lease it claimed | Availability, not money | Stated; an alarm on held-and-closed leases older than `2 × report_interval` |
| Reports: one call per `report_interval` per witness, batched | Ledger load | Calls per second at the CH-scale workloads |

The evaluation is then the compromised-PEP
experiment run twice, unwitnessed and witnessed: money moved through the witness in one
window by an under-reporting login (expected: ৳2.28 M, 18 shares, against at most one share),
and the cost to an honest renewing PEP.

### 8.1 Measured (2026-12-05, `docs/benchmarks/compromised-pep.md`)

Real PEP logins and a real `Witness` on its own witness login, against Postgres 16, on a fresh
৳500,000 pool per run whose share is ৳125,000:

| | Unwitnessed | Witnessed |
|---|---|---|
| Money an under-reporting login could move in one window (settling 1 %) | ৳2,276,163 granted, 18.2 shares, unseen | **৳125,000 moved, one share**, then `capped` |
| What the books recorded | ৳22,762 (what it chose to settle) | ৳125,000 (what the witness counted) |
| Its unreported spend, as the ledger sees it | none | ৳123,750 (`redeemed − settled`) |
| Payment with no voucher; voucher first paid after release; past the grant; spent voucher replayed | — | refused: `voucher_required`, `voucher_closed`, 0 accepted, 0 accepted |
| An honest neighbour's lease short while the attacker runs | 0 of 20 | 0 of 1 |

The honest PEP: 20 renewals of a ৳5,000 lease 0.25 s apart, about 220 times its real renewal
rate, each spending ৳100 through the rail. Its share was charged **৳2,000**, where counting
closed leases at `granted` would have charged ৳100,000; no renewal was refused. A released
lease was held 0.61 s at the median and 1.00 s at most before the witness finalized it, with a
1 s report interval. The rail called the ledger 20 times for 100 payments: a lease's first
payment took 4.69 ms at the median to clear the witness (the claim's round trip to a local
container, and two journal writes), later ones 0.47 ms, the journal's sync (§5.1; 0.001 ms
before the journal, `docs/benchmarks/witness-journal.md`).

Not measured: ledger load from reports at CH scale (one batched call per witness per
second is the design), and the dead-witness alarm, which is stated, not built.
`tests/integration/test_witnessed_rail.py` runs the rail as `serve_tools.py` serves it, end to
end against Postgres.

## 9. What this does not cover

- **A colluding witness** (W1). Out of scope by construction.
- **A witness whose journal is lost or rolled back** (W2). It is then an in-memory witness
  after a crash: it honours each open lease from its last *reported* total, so money can exceed
  the share (§5.1). `Witness(journal=None)`, which the unit tests and the experiment's
  in-process witness use, has this exposure on a crash; the served rail refuses to start
  without a journal.
- **The demo stack is unwitnessed by default.** `docker-compose.demo.yml` serves the rail
  without a witness and seeds no witnessed budget, so the demo's beats are unchanged.
  `docs/deployment.md` §3 says how to turn it on.
- **Payments that bypass a witness** (W3), including any route of a non-witnessed budget.
- **More than one witness per lease.** The first claim binds the lease to one witness. A PEP
  that pays two rails needs a lease per rail.
- **A voucher sent to an upstream that is not a witness.** It learns a bearer secret that
  spends against a live lease at the witness. Bounded by `granted` and by the share like any
  other spend, and attributed to the lease's holder. The PEP sends vouchers only with
  requests that reserve spend (§4) for this reason.
