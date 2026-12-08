# Spec 04 — Budget Lease Protocol

**Status:** accepted · **Ticket:** T-004 · **Implements:** `PLAN.md` §6.4
**Consumed by:** T-012, T-013, T-014, T-016, T-017, T-021 · **Invariant:** INV-5

> This is the hardest component in the system and the strongest technical claim. Specify it
> fully before any code.
>
> The safety and liveness arguments in §7 and §8 were **model-checked** before being written
> down (§13). One gap in the pseudocode of `PLAN.md` §6.4 was found that way and is fixed here.

---

## 1. The problem

Enforce a global limit — `Σ spend ≤ mandate` — without a network round-trip on every call,
under concurrent sub-agents, PEP crashes, and network partition.

The two halves pull against each other. A central counter is trivially correct and puts a
network hop in the hot path, destroying NFR-1. A purely local counter is fast and cannot bound
a global sum. The lease protocol buys locality by pre-allocating: a PEP takes a bounded slice of
the budget, spends it locally at memory speed, and settles asynchronously.

**INV-5 is why this exists.** A parent may hand the same ৳50,000 ceiling to three children; each
token is individually valid and together they could spend ৳150,000. No static token check
prevents that (see [`03-attenuation.md`](03-attenuation.md) §5.2). The ledger is the only
authority on budget.

---

## 2. State

### 2.1 Ledger, per `(mandate_id, dimension)`

```
total        Decimal   the mandate ceiling                  NUMERIC(20,4)
committed    Decimal   irrevocably spent
leased       Decimal   held by PEPs, not yet committed
available    Decimal   = total - committed - leased         derived, never stored
version      int       optimistic concurrency
```

Database `CHECK`: `committed >= 0 AND leased >= 0 AND committed + leased <= total`.
The invariant is enforced by the schema, not only by application code — a bug that violates it
MUST fail the transaction rather than corrupt the pool.

### 2.2 Lease record

```
lease_id     UUID
budget_id    FK
pep_id       text
granted      Decimal   deducted from the pool at ACQUIRE; immutable
settled      Decimal   sum of committed amounts against this lease
outstanding  Decimal   = granted - settled                  derived
granted_at   timestamptz
expires_at   timestamptz   ledger-issued, absolute
state        active | released | expired | revoked
```

**Ledger invariant:** `leased = Σ over active leases (granted - settled)`.

> `PLAN.md` §6.4 uses `lease.amount` and `lease.remaining` for both the ledger's and the PEP's
> view. Splitting them into `granted`/`settled` (ledger) and `remaining_local` (PEP) removes a
> genuine ambiguity: `RELEASE` decrements by the *unsettled* portion while `LEDGER_COMMIT`
> decrements by the *committed* portion, and conflating the two is how `leased` drifts.

### 2.3 PEP, per held lease

```
remaining_local  Decimal   = granted - Σ(unsettled reservations)
```

Held in memory. Never authoritative. A PEP that loses it has lost only its own ability to spend,
never the ledger's accounting.

---

## 3. Lease state machine

```
                  ACQUIRE
                     │
                     ▼
                ┌─────────┐
       RELEASE  │         │  REAP (expires_at + S < now)
     ┌──────────┤ active  ├──────────┐
     │          │         │          │
     │          └────┬────┘          │
     ▼               │ REVOKE        ▼
┌──────────┐         ▼          ┌─────────┐
│ released │    ┌─────────┐     │ expired │
└──────────┘    │ revoked │     └─────────┘
                └─────────┘
```

All three exits are terminal and one-way. Each decrements `leased` by `outstanding` **exactly
once**; the state transition and the decrement happen in the same transaction, which is what
makes "exactly once" true rather than aspirational.

`LEDGER_COMMIT` is the only operation that mutates an active lease without leaving `active`.

---

## 4. Operations

Seven. Everything inside `BEGIN … COMMIT` runs in one serialized transaction on the budget row.

### 4.1 `ACQUIRE(mandate_id, dimension, requested, pep_id, ttl) → Lease | Insufficient`

```
BEGIN
  SELECT ... FROM budgets
    WHERE mandate_id = ? AND dimension = ?
    FOR UPDATE                          -- serializes concurrent acquires
  available := total - committed - leased
  grant := min(requested, available, max_fraction * available)
  IF grant <= 0: ROLLBACK; RETURN Insufficient
  leased := leased + grant
  INSERT lease(granted = grant, settled = 0, state = 'active',
               expires_at = now() + ttl)
COMMIT
RETURN lease
```

`FOR UPDATE` is not optional. Without it two concurrent acquires read the same `available` and
both succeed — measured overspend of 160 against a total of 100 (§13, CE-2.2).

A **top-up** is an `ACQUIRE` against the same `(mandate, dimension)`. There is no separate
operation.

### 4.1a A request larger than the lease (APICTA-03, ADR-076)

The PEP asks for `requested = max(lease_size, wanted)`, where `wanted` is the largest amount a
budget check has refused on this dimension since the last successful `ACQUIRE`, and zero when
there is none. The refusal itself schedules the `ACQUIRE` and still answers
`LEASE_UNAVAILABLE` (retryable); the client's retry finds a lease sized to cover it. Before
this, `requested` was always `lease_size`, so **no single request larger than one lease could
ever be authorized** — every refusal topped up another `lease_size` and was refused again.
Found when an approved ৳50,000 escalation met a PEP leasing ৳5,000.

- **Safe by §4.1 as written.** The ledger grants `min(requested, available)`, so asking for
  more cannot overdraw the pool; a short pool grants what it has and the request keeps
  waiting. Nothing about G1–G6 changes: this alters only the number a PEP asks for.
- **Bounded by authority, not by the PEP.** A budget check runs only after the token's own
  ceilings, so `wanted` never exceeds what the requesting token was already allowed to spend in
  one request. One authorized request can still pull up to that much of the pool into one PEP
  for one `ttl` — §14 limitation 1, with the request as its bound instead of `lease_size`.
- **`wanted` is cleared by any successful `ACQUIRE`.** Demand that arrived while a smaller
  top-up was in flight is recorded again by the retry's own refusal; keeping it across the grant
  was measured to change nothing and was dropped (a guard whose removal changes nothing).
- **When `max_fraction` lands (gap 8, T-015)** it must not clamp below the waiting request, or a
  request above `max_fraction × available` becomes unservable again — the defect this section
  removes, reintroduced by the clamp.

### 4.2 `RESERVE(lease, amount) → Reservation | Insufficient`

PEP-side. **No network, no ledger mutation, no lock.** This is the hot path.

```
IF lease.state != 'active': RETURN Insufficient
IF now() >= lease.expires_at - S: RETURN Insufficient    -- expire early, see §9
IF lease.remaining_local < amount:
    trigger async TOP_UP; RETURN Insufficient
lease.remaining_local -= amount
RETURN Reservation(id = client_generated_uuid, amount = amount)
```

The reservation id is generated by the PEP and is the idempotency key (§10).

### 4.3 `COMMIT(reservation, actual)`

PEP-side settlement. `actual` may differ from the estimate in either direction.

```
delta := actual - reservation.amount
IF delta > 0:
    RESERVE(lease, delta) or escalate        -- must be covered before committing
IF delta < 0:
    lease.remaining_local += (-delta)        -- refund, local
enqueue LEDGER_COMMIT(lease_id, actual, reservation.id)   -- batched, async
```

The refund is local and immediate; the ledger learns about it via the reduced `actual`.

`lease` here is **the lease the reservation was taken on** (`reservation.lease_id`), not the
one the PEP holds when the commit happens. They differ for a request still in flight across a
top-up. Charged to the new lease, the settlement was clamped by that lease's `outstanding`
once the new lease was spent, and the in-flight money was lost — measured against a real
ledger as ৳190 spent and ৳140 committed (APICTA-09, gap 38).

### 4.4 `LEDGER_COMMIT(lease_id, amount, reservation_id)`

Ledger-side. Idempotent by `reservation_id`.

```
BEGIN
  IF reservation_id already settled: ROLLBACK; RETURN          -- idempotency (§10)
  SELECT lease FOR UPDATE
  IF lease.state != 'active':                                  -- late commit (§11)
      record anomaly(lease_id, amount, lease.state)
      ROLLBACK; RETURN Rejected
  amount := min(amount, lease.outstanding)                     -- clamp; do not trust the PEP
  IF amount <= 0: ROLLBACK; RETURN
  SELECT budget FOR UPDATE
  committed := committed + amount
  leased    := leased    - amount
  lease.settled := lease.settled + amount
COMMIT
```

Three guards in one operation, and each protects something different — see §6.

### 4.5 `RELEASE(lease)`

> **Never while owed** (CH-6, 2026-12-05). The PEP drains its settlement queue before
> `RELEASE`, and the drain stops at the first batch the ledger does not take. Under response
> loss that is ordinary, and a lease was released with settlements still queued: `RELEASE`
> returned the spent budget and the settlements were refused under §11 (৳660 of ৳3,000
> unrecorded in one run; ৳430 of ৳2,990 in `CH-06-before.json`). The PEP now drains again until nothing against the lease is queued,
> bounded by `retire_wait` and the lease's own expiry, and if something still is, keeps the
> lease for the reaper rather than releasing it owing (`LeasePool(owes=...)`).

Graceful shutdown or idle.

```
PRECONDITION: the PEP has drained all unsettled reservations on this lease     -- see below
BEGIN
  SELECT lease FOR UPDATE
  IF lease.state != 'active': ROLLBACK; RETURN
  leased := leased - lease.outstanding
  lease.state := 'released'
COMMIT
```

**How the PEP meets the precondition** (APICTA-09, ADR-084). It is the whole of ADR-049's
settle-before-release, and two gaps let a release through without it (gap 38):

1. *Reservations still open.* A replaced lease is retired, not released: the PEP waits until
   every reservation taken on it has committed, then releases. The wait is bounded by
   `retire_wait` (default 30 s, the gateway's read timeout) and by the lease's own
   `expires_at - skew`. A reservation still open at the bound, such as an upstream that
   timed out and never settled, is released anyway: its late `LEDGER_COMMIT` is the §11
   anomaly, and the PEP counts it (`released_unsettled`). Shutdown waits the same way.
2. *Settlements still queued.* Before the release, the settlement queue flushes **everything
   enqueued before the release began**, judging progress by items flushed. It used to judge
   by queue length, and stopped while the PEP kept enqueuing: ৳4,920 of ৳9,000 recorded
   under `make bench-compare`'s load. It does not chase settlements enqueued after the
   release began, which belong to the new lease.

### 4.6 `REAP()`

Background, every `ttl / 4`.

```
FOR EACH lease WHERE state = 'active' AND expires_at + S < now():
    BEGIN
      SELECT lease FOR UPDATE
      IF lease.state != 'active': ROLLBACK; CONTINUE
      leased := leased - lease.outstanding
      lease.state := 'expired'
    COMMIT
```

The `+ S` is the clock-skew margin and is load-bearing — §9.

### 4.7 `REVOKE(mandate_id)`

Immediate hard stop. Demo Beat 7.

```
BEGIN
  FOR EACH active lease on this mandate:
      leased := leased - lease.outstanding
      lease.state := 'revoked'
COMMIT
PUBLISH revocation to the Redis channel     -- PEPs drop their leases on receipt
```

Revocation of *authority* is `07-revocation.md`. This operation only returns the budget.

### 4.8 One PEP, many mandates (APICTA-02, ADR-078)

Everything above is per `(mandate_id, dimension)`. A PEP held one pool, bound to one mandate at
boot, and the pipeline **never compared a token's `mandate_id` with it**: a token minted under
any mandate spent the boot mandate's budget. Measured by test against a real ledger before the
fix — and the single-pool fixtures of every pipeline test had been pairing two unrelated random
mandates all along without noticing.

A PEP now holds a `LeasePoolRegistry`: an ordinary pool (§2.3, §4.1–4.5, §4.1a) per mandate. The
pools are unchanged; the registry only chooses one.

```
LOOKUP(token):                       -- step 2a, synchronous, no I/O
  pool := pools[token.mandate_id]
  IF pool: RETURN pool
  IF refused[mandate] and now < its expiry: RETURN refused[mandate]      -- UNKNOWN | EXHAUSTED
  schedule CREATE(mandate) in the background (single-flight)
  RETURN PENDING                      -- the request gets LEASE_UNAVAILABLE and retries

CREATE(mandate):
  pool := new pool(mandate, before_release = settlement.drain)          -- §11, ADR-049
  ACQUIRE(lease_size) for the pool
    granted           -> pools[mandate] := pool; start its renewal
    no budget row     -> refused[mandate] := (UNKNOWN,   now + unknown_ttl)
    pool spent        -> refused[mandate] := (EXHAUSTED, now + unknown_ttl)
    ledger unreachable-> remember nothing; the next request schedules CREATE again
```

- **The token is the signal, and the only one.** A pool is created the first time a verified
  token for its mandate arrives; the token is signed by the root key, so only a minted mandate
  can make a PEP ask the ledger, and it reaches exactly the PEP that will spend from it. The
  control plane's `mandate:created` event does not create a pool (ADR-081) — see below.
- **Never on the hot path.** `LOOKUP` does no I/O (`PLAN.md` §3 design rule 1); creation is a
  background task, as a top-up is.
- **The three outcomes of the first `ACQUIRE` are kept apart.** The ledger client raises
  `UnknownMandateError` for a missing budget row so the pool does not count it as an outage;
  conflating the two would have retried an unfunded mandate on every request, or refused a
  funded one for as long as the database was down. `unknown_ttl` (30 s) bounds both how often a
  stream of tokens for an unfunded mandate reaches the ledger and how long a newly funded one
  waits.
- **Shutdown releases every pool** (§4.5), each draining the shared settlement queue first.
- **Issuing a mandate** (Part B, ADR-079) writes its `mandates` row and its spend pool in one
  transaction, then publishes `{"event": "mandate:created", "mandate_id"}` on
  `agentiam:mandates` — persist, then best-effort publish, as revocation does. There is no
  pull loop: the first token is the backstop for a missed event.
- **An announcement does not `CREATE`** (ADR-081). Each PEP's `MandateWatch` only drops any
  `refused[mandate]` entry it holds, so a PEP that asked before the budget row existed stops
  waiting out `unknown_ttl`. It acquires nothing. Answering an announcement with `CREATE`, as
  this section first specified, made **every** PEP on the channel lease `lease_size` from
  **every** mandate the moment it was minted: on a mandate smaller than the subscribers'
  combined lease size the ledger was empty before the first request (1000 / 500 / 0 of 1500,
  three PEPs), the PEP that actually served the task was refused `BUDGET_EXHAUSTED_MANDATE`
  — *the human-approved budget is spent* — and idle PEPs renewed the leases indefinitely, so
  it did not heal. The token is the only thing that may cause a lease.
- **Not yet bounded:** how many pools one PEP may hold. Each costs one lease of `lease_size`
  for one TTL; the bound is how many mandates this PEP has been sent a token for. Since
  ADR-081 that is no longer "every mandate ever minted" — an announcement alone costs
  nothing — so an idle PEP holds no leases.

---

## 5. Guards

Five, and they are not interchangeable. §13 removes each one and reports what breaks.

| # | Guard | Protects | Removing it |
|---|---|---|---|
| G1 | `SELECT … FOR UPDATE` on the budget row | the pool invariant | **overspend** — 160 granted against a total of 100 |
| G2 | Clamp `amount` to `lease.outstanding` | the pool invariant | **`leased` goes negative** — 12/400 interleavings |
| G3 | Reject commits against a non-active lease | the pool invariant | **`leased` goes negative** — 55/400 interleavings |
| G4 | Idempotency by `reservation_id` | **accounting accuracy, not the pool** | see below |
| G5 | Drain reservations before `RELEASE` | avoids spurious anomalies | subsumed by G3 for safety |

### 5.1 G4 is not what it looks like

Idempotency does **not** protect the pool invariant. A replayed commit does
`committed += a; leased -= a`, which leaves `committed + leased` unchanged. Measured: 400
interleavings with replay enabled and idempotency off, zero violations.

What it protects is the **books**. Measured, one real spend of ৳30 delivered three times:

| | `committed` | `lease.settled` | `outstanding` |
|---|---|---|---|
| idempotent | 30 (correct) | 30 | 70 |
| not idempotent | **90** | **90** | **10** |

The pool stays safe and the accounting is wrong by 3×: the mandate looks exhausted early, the
PEP loses budget it never used, and the audit ledger records spend that did not happen. For a
system whose pitch is chain of custody, that is not a lesser failure — it is a different one.

Note also that **G2 is what stops G4's absence from becoming a safety bug**: once `outstanding`
reaches zero, an unclamped replay drives `leased` negative on the second delivery. Measured.

So P-12 ("duplicate commit is idempotent") must assert **accounting equality**, not the safety
invariant. A P-12 written against `committed + leased <= total` would pass while the books are
threefold wrong.

---

## 6. Safety argument

**Claim.** `committed + leased ≤ total` holds after every operation, therefore
`Σ spend ≤ total`.

Let `Φ = committed + leased`.

| Operation | Effect on Φ | Why bounded |
|---|---|---|
| `ACQUIRE` | `+grant` | `grant ≤ available = total − Φ`, computed under `FOR UPDATE` (G1), so `Φ′ ≤ total` |
| `RESERVE` | none | PEP-local; touches neither `committed` nor `leased` |
| `COMMIT` | none | PEP-local |
| `LEDGER_COMMIT` | `+a − a = 0` | Φ conserved. `a ≤ outstanding` (G2) keeps `leased ≥ 0`; `state = active` (G3) keeps the decrement matched to a live lease |
| `RELEASE` / `REAP` / `REVOKE` | `−outstanding` | Φ strictly decreases; one-way state transition makes it once-only |

Φ starts at 0, only `ACQUIRE` increases it, and `ACQUIRE` increases it by at most `total − Φ`.
Therefore `Φ ≤ total` always. Since `leased ≥ 0`, `committed ≤ Φ ≤ total`. ∎

The proof rests on three things being true simultaneously, which is exactly why G1–G3 are all
required: the `available` read must be serialized with its write, the decrement must be bounded
by what the lease actually holds, and the decrement must apply to a lease that has not already
been reclaimed.

**A PEP cannot break this.** `remaining_local` bounds what it may reserve, and `granted` was
already deducted from `available` at acquire time. Even a buggy or compromised PEP reporting an
inflated `actual` is clamped by G2 — safety does not depend on PEP correctness. This matters:
the PEP is the component most exposed to a compromised agent.

---

## 7. Liveness argument

**Claim.** Budget held by a crashed PEP returns to the pool within a bounded time.

Every lease carries a ledger-issued absolute `expires_at`. `REAP` runs every `ttl/4` and
reclaims any active lease past `expires_at + S`.

**Worst-case reclaim delay:** `ttl + S + ttl/4`. With the defaults in §12 (`ttl = 60 s`,
`S = 5 s`): **80 seconds**.

**Bound on degradation:** availability is reduced by at most `Σ outstanding` over crashed PEPs'
leases, for at most that window. Measured: a PEP holding 60 of a 100 pool crashes; available
drops to 40, and returns to 100 after the reap.

Progress is otherwise unconditional: `ACQUIRE` either grants or returns `Insufficient` without
blocking, and `RESERVE` never touches the network.

> **"Without blocking" assumed the ledger answers** (CH-6, ADR-095, 2026-12-05). A connection
> that never answers, as from an expired NAT entry or a host gone without a reset, held a
> PEP's `ACQUIRE`, `RELEASE` and audit writes until TCP keepalive noticed, by default after
> hours: in CH-6 at leases of ৳100, 4 of 6 runs stalled. Every statement on a PEP's ledger
> connection now fails after `command_timeout` (5 s, `AGENTIAM_PEP_LEDGER_TIMEOUT_S`), a
> connect after the same bound, and the timed-out connection is aborted rather than closed
> gracefully; the call is retried as an unreachable ledger's is. 8 of 8 runs then passed. A
> **graceful shutdown** under a partition now ends inside it too: 35.1 s in CH-4, most of it
> ADR-094's wait for an owed settlement, after which the lease is left to the reaper.

---

## 8. Partition behaviour

A partitioned PEP:

1. continues to spend its existing lease — bounded by `granted`, therefore safe;
2. cannot top up, because `ACQUIRE` needs the ledger;
3. **fails closed** at `expires_at − S`.

**This is CP, not AP, and that is the correct choice for money.** Say it in exactly those words
— a bank CTO will ask, and the answer they are listening for is that you chose deliberately
rather than inherited it.

The system remains available for pre-authorized spend within the lease, and refuses new
authority it cannot verify. Availability is traded for the guarantee that the mandate ceiling is
never exceeded.

---

## 9. Clock skew

This is the subtlest part of the protocol and the one place where a plausible-looking
implementation overspends.

If the reaper reclaims a lease at `expires_at` while a PEP whose clock lags still believes the
lease is live, the same budget exists in two places: reclaimed into the pool and re-issued to
another PEP, while the lagging PEP is still spending it.

**Measured.** With no skew margin, at `now = 62` against a lease expiring at 60: the lease is
reaped, the full amount is re-issued to another acquirer, and the lagging PEP would still have
spent it. With the margin, the lease stays active and nothing is re-issued.

### 9.1 Rule

Let `S` be the configured skew allowance.

- A PEP MUST stop using a lease at `expires_at − S` — **expire early**.
- The reaper MUST NOT reclaim before `expires_at + S` — **reclaim late**.

The `2S` gap is what guarantees the two views never overlap.

### 9.2 Constraint on configuration

`ttl > 2S` strictly, and `ttl ≥ 4S` in practice — otherwise the usable lease window
`ttl − S` shrinks toward zero and the PEP tops up constantly, reintroducing the network
round-trip the protocol exists to avoid.

Defaults satisfy this comfortably: `ttl = 60 s`, `S = 5 s` on NTP-synced hosts, usable window
55 s.

### 9.3 Honest statement

**Safety under crash and partition depends on actual clock skew staying within `S`.** If skew
exceeds `S`, overspend is possible within the excess window. This is a real assumption, it is
checkable (the ledger can compare a PEP's reported clock at acquire time and refuse a lease to a
badly-skewed PEP), and it must be stated rather than buried. EC-T08 fixes the tolerance test at
±30 s for the token-expiry path, where fail-closed makes a wide tolerance harmless; the lease
path needs the tighter, explicitly configured `S`.

### 9.4 Whose clock a lease runs on (GAP-C, ADR-093, migration `0016`)

§9.1 has two sides, and until `0016` they read three different clocks. `ACQUIRE` stamped
`expires_at = p_now + ttl` from the **PEP's** clock; the PEP stopped at `expires_at − S` on
**its own** clock; the reaper reclaimed past `expires_at + S` on the **control plane's**. A PEP
whose clock lags the ledger's by `Δ` therefore had a lease that, on the reaper's clock, expired
`Δ` early, while the PEP used it for the full `ttl`. Past `Δ > 2S` (10 s by default) the
reaper reclaims and re-issues budget the lagging PEP is still spending. BC-01 refused a clock
*ahead* by more than `S`, which is the harmless direction, and called a lagging one safe
because it "only shortens a lease". It shortens it in the ledger's books, not in the PEP's.
Measured on the development host on 2026-12-04: its Docker VM ran 693 s ahead of the host,
so every lease a host-side PEP took was past `expires_at + S` on arrival.

**Rule, since `0016`:**

1. For a PEP login, `ACQUIRE` stamps `granted_at` and `expires_at = granted_at + ttl` on the
   **ledger's** clock. The caller's `p_now` is not used for either.
2. The PEP counts the lease's life on **its own** clock, from the instant it **sent** the
   `ACQUIRE`: its local expiry is `sent_at + (expires_at − granted_at)`. It stops at that minus
   `S`, as before.
3. The reaper compares `expires_at + S` with the **ledger's** clock.

Then the PEP stops, in true time, no later than `sent + ttl − S`, and the ledger grants no
earlier than `sent`, so the earliest reclaim is at least `sent + ttl + S`: a gap of `2S` that
no clock **offset** can close. What `S` still has to cover is clock **rate**: a PEP clock
running slow by more than `S / ttl` (8 %, against the ~0.01 % of an unsynchronized crystal).
Network delay only ever moves the PEP's local start earlier, which is the safe direction.

So safety no longer assumes skew within `S`, and nothing needs refusing for it. BC-01's
refusal of a clock more than `S` ahead is removed: it existed so a far-ahead clock could not
hold a slice past the TTL, and rule 1 bounds that by construction. An honest PEP whose clock
is ahead is no longer refused every lease. §17 question 1 is answered: no.

The schema owner keeps the caller's clock (`p_now`). That is how tests place a lease in time,
and the owner writes `leases` directly anyway (§18.2).

---

## 10. Idempotency

Reservation ids are **client-generated UUIDs**, created by the PEP at `RESERVE`, and are the
primary key of the `reservations` table. A replayed `LEDGER_COMMIT` collides on that key and is
a no-op.

This matters because the commit path is deliberately asynchronous and batched — retries after a
timeout are normal operation, not an error path. See §5.1 for what breaks without it, and note
that the failure is in the books, not the pool.

---

## 11. Late commits and reconciliation

**This is the gap found by model-checking `PLAN.md` §6.4, and it is not a corner case.**

`RELEASE`, `REAP`, and `REVOKE` each decrement `leased` by the lease's full `outstanding`. If a
commit for that lease arrives afterwards — a buffered batch from a crashed PEP, or a partitioned
PEP reconnecting — and is applied normally, `leased` is decremented a second time for budget
that was already returned. Measured: `leased` goes negative in 55 of 400 random interleavings.

**Rule.** `LEDGER_COMMIT` against a lease that is not `active` MUST be rejected. It MUST NOT
modify `committed` or `leased`. It MUST be recorded as a reconciliation anomaly carrying the
lease id, the amount, and the lease's terminal state.

**The consequence, stated plainly:** a spend that really happened is not recorded in the budget.
The pool invariant is preserved by construction; the divergence is surfaced loudly instead of
silently corrupting the ledger. This is the correct trade — AgentIAM emits settlement
instructions rather than moving money (`PLAN.md` §1.4), so an anomaly is a reconciliation item,
not a lost payment.

The anomaly count MUST appear on the Grafana budget dashboard (T-047) and MUST be zero in a
clean chaos run. A non-zero count is a signal, not noise.

---

## 12. Lease sizing

Two halves, in two places, since BC-03 (T-015, ADR-087). **The PEP asks** for what its observed
spend needs; **the ledger caps** what any one login may draw, whatever it asks.

```
PEP:     request = max(clamp(EWMA(spend_rate) × target_horizon, min_lease, max_lease), wanted)
ledger:  grant   = min(request, available, max_fraction × total − draw(login, share_window))
```

`wanted` is §4.1a's waiting request. `draw` is §18.3's. The cap is the ledger's, not the
PEP's, so a PEP that asks around it is still clamped. An earlier draft put
`max_fraction × available` in the PEP's formula, where a compromised PEP would simply skip it.

| Parameter | Default | Where | Rationale |
|---|---|---|---|
| `target_horizon` | 30 s | PEP | A lease covers ~30 s of observed spend |
| `min_lease` | `lease_size` | PEP | Below this, every call is a network round-trip |
| `max_lease` | none | PEP | An operator's ceiling on any one request |
| EWMA `alpha` | 0.5 | PEP | Weight of the newest lease's rate |
| `max_fraction` | 0.25 | `budgets` row | No one login may draw more than a quarter of the pool per window |
| `share_window` | 1 hour | `budgets` row | The window `draw` is counted over (§18.3) |
| `ttl` | 60 s | PEP | With `S = 5 s`, a 55 s usable window |
| `S` (skew allowance) | 5 s | both | NTP-synced hosts; see §9.2 |
| reap interval | `ttl / 4` = 15 s | control plane | Bounds reclaim latency |

All MUST be configurable. **Fixed sizing is the default (`adaptive = false`), because BC-03's
measurement says so** (`docs/benchmarks/lease-sizing.md`, three PEPs on one pool). Against
fixed 5,000 under steady load, these defaults make 6 round trips instead of 33 and strand
11.3× the budget; under bursts, 8 instead of 90 and 57.6×. A 5 s horizon strands 1.9× and
8.8×. None refused more, and none was better on all three measures. On loopback an
`ACQUIRE` costs milliseconds, so the round trips saved are worth less than the budget
stranded; over a slow network the trade may differ, and that is not measured. `max_fraction` is the parameter that bounds the blast radius of a
crash *and* of a compromise; §18.3 states what it bounds.

**The cap's cost.** A login is never granted more than `max_fraction × total` at once, so a
single payment larger than that cannot pass through a capped PEP. An operator sets
`max_fraction` at least as large as the biggest single payment the mandate must allow, and no
larger than that needs: BC-05 measured a 10% share losing less than a static split and refusing
nothing under steady demand, where 25% loses more than the static split in the first hour
(`docs/benchmarks/exposure.md`, ADR-087's revisit). The default stays at 0.25.

---

## 13. Sibling budget semantics

Two modes, both implemented (T-017), resolving INV-5.

**Shared pool — the default.** Children reference the same pool row and draw from it. A pool
row is one with `parent_budget_id IS NULL`, one per `(mandate_id, dimension)`. Enforced
dynamically by leases and `SELECT ... FOR UPDATE`.

Measured: three children each requesting 100 against a total of 150 are granted amounts summing
to exactly 150 — the pool refuses rather than over-issuing. **The individual grants are not
`100 / 50 / 0` in any fixed order**; earlier drafts of this section and of §15 stated them that
way, which reads like a guarantee and is not one. Which caller gets the full 100 depends on
which transaction takes the row lock first. What is guaranteed, and what T-017's tests assert,
is `Σ granted = min(Σ requested, available)` and never more.

**Proportional split.** The parent divides the budget explicitly at mint time; each child gets
its own budget row. Enforced statically. Predictable, and wasteful when one child needs more
than its share.

An allocation row carries `parent_budget_id` and `agent_id` — both, or neither, enforced by
`ck_budgets_split_shape`. It shares its parent's `(mandate_id, dimension)`, so the uniqueness
guarantee on that pair is **partial**, scoped to pool rows.

The parent tracks what it has given away in `allocated`, and that column joins the pool
invariant:

    committed + leased + allocated <= total

Budget promised to a child is spoken for. Without the third term a parent could allocate its
whole pool and then lease the same money out again. `allocated` is a separate column rather than
an increment of `leased` because `leased` has a second meaning the invariant checker relies on —
it must equal the outstanding total of *active leases* — and overloading it would break that
check the moment a split happened.

`SPLIT` runs the whole division under the parent's row lock in one transaction: sum, compare
against `total - committed - leased - allocated`, create every child row, raise `allocated`. A
split that does not fit is refused before any row is created.

Shared pool is the default because it is what real workflows want. Both are offered because the
distinction — that classic capability systems do not address quantitative resources shared
across siblings — is the publishable observation.

---

## 14. Known limitations

State these voluntarily. Each has a bound.

1. **Stranded budget on PEP crash.** Real. Bounded by `max_fraction × available` per PEP — or,
   until that clamp exists, by the larger of `lease_size` and the largest single request the PEP
   was holding a lease for (§4.1a) — for at most `ttl + S + ttl/4` (80 s with defaults). Mitigations: short TTL, graceful-shutdown
   `RELEASE`, and heartbeat-based early reclaim. Do not pretend it does not exist.
2. ~~**Safety depends on bounded clock skew** (§9.3).~~ Since §9.4 (ADR-093) it depends only on
   clock *rate* over one TTL; offset is no longer assumed. As first written: Beyond `S`, overspend is possible within the
   excess.
3. **Late commits are dropped from the budget** (§11). The pool stays correct; a real spend goes
   unrecorded and is flagged for reconciliation.
4. **Agent-reported `actual`.** Where the PEP cannot independently determine the true amount, it
   relies on the agent's report. Under-reporting to hide spend is red-team case A-19 and is an
   **accepted risk**, not a mitigated one. Over-reporting is bounded by G2.
5. **Single region.** Multi-region active-active is out of scope (`PLAN.md` §1.4).

---

## 15. Model-check results

A model of §4 was executed before this document was written. Reproduce by re-running the
protocol model against these scenarios; T-013 and T-016 turn them into real tests.

> **Reproducible since 2026-12-05.** The model is committed (`scripts/lease_model.py`) and
> `make bench-lease-model` explores it exhaustively within bounds and by random walk, as built
> and with each guard removed: every guard below breaks what this table says, and the as-built
> protocol breaks nothing (`docs/benchmarks/lease-model.md`). `tests/integration/test_lease_model.py`
> checks the model against the real SQL functions step by step. The frequencies below came from
> the original, uncommitted run; the committed ones differ in their bounds and are in that file.

| Scenario | Result |
|---|---|
| Protocol as specified, 400 random interleavings | invariant holds |
| G1 removed (stale `available` read) | overspend: `leased` 160 vs `total` 100 |
| G2 removed (trust PEP's `actual`) | `leased` negative, 12/400 |
| G3 removed (accept late commits) | `leased` negative, 55/400 |
| G4 removed (replay) | pool safe; `committed` overstated 3× |
| Skew margin removed | budget re-issued while a lagging PEP still holds it |
| Three siblings, shared pool of 150, each requesting 100 | grants sum to exactly 150; the split between them is whichever order the row lock serializes |
| Crash with 60 of 100 outstanding, then reap | available 40 → 100 |

**The value of this table is the failures, not the pass.** A guard whose removal changes nothing
is not protecting anything, and two of the five turned out to protect something other than what
their name suggests (§5.1).

---

## 16. Test mapping

| Test | Statement | Ticket |
|---|---|---|
| P-10 | `Σ committed ≤ total` for any interleaving — stateful `hypothesis` machine | T-013 |
| P-11 | reserve → commit → refund conserves budget exactly (`Decimal`) | T-014 |
| P-12 | duplicate commit is idempotent — **assert accounting, not the pool** (§5.1) | T-014 |
| P-20 | lease expiry never over-releases (`leased ≥ 0` always) | T-013 |
| — | 50 concurrent acquires serialize correctly (G1) | T-013 |
| — | commit exceeding `outstanding` is clamped (G2) | T-014 |
| — | commit against a reaped lease is rejected and recorded (G3, §11) | T-014 |
| — | invariant checker detects a deliberately corrupted budget row | T-016 |
| — | three siblings, concurrent, three PEP instances, `Σ ≤ mandate` (INV-5) | T-017 |
| CH-3 | SIGKILL one PEP of three; its lease strands ≤ TTL then reclaims | T-052 |

P-10's `RuleBasedStateMachine` rules MUST include: acquire, reserve, commit, refund, release,
expire, crash, revoke — and **late commit**, which §11 shows is where the protocol actually
broke.

---

## 17. Open questions

| # | Question | Owner |
|---|---|---|
| ~~1~~ | ~~Should the ledger refuse a lease to a PEP whose reported clock is skewed beyond `S` (§9.3)~~ — **resolved in ADR-093: no.** The ledger stamps a PEP login's lease on its own clock and the PEP counts from when it asked, so offset no longer matters (§9.4) | done |
| ~~2~~ | ~~Heartbeat-based early reclaim: worth it, or is TTL sufficient for the demo~~ — **resolved in T-021: TTL is sufficient, and a heartbeat would make things worse.** See below | done |
| ~~3~~ | ~~Batching window for `LEDGER_COMMIT` — latency against ledger write load~~ — **resolved in T-022: 64 records or 500 ms, whichever comes first.** See §17.2 | done |
| 4 | Should reconciliation anomalies block a mandate from being marked complete | T-014 |

### 17.1 Why not heartbeats (Q2, T-021)

A heartbeat would let the ledger reclaim a dead PEP's lease in seconds instead of the 80 s
§7 bounds. It is rejected, and not only on effort.

**It replaces a bounded failure with an unbounded one.** Today the reclaim rule is a function
of the lease's own `expires_at` — a fact issued once, by the ledger, that no later event can
move. A heartbeat makes reclaim a function of *message arrival*, so a PEP that is alive and
spending but whose heartbeat is delayed — GC pause, a saturated NIC, a slow control plane —
has its lease reclaimed underneath it. That is exactly the double-issue TM-22 describes,
reintroduced through a channel with no bound on its lateness. The clock-skew margin `S` bounds
clock disagreement; nothing bounds queueing delay.

So a heartbeat would need its own grace period, which is a TTL by another name, and the
question becomes why there are two.

**And the bound it improves is already stated and small.** 80 s of at most `max_fraction ×
available` (a quarter of the pool by default), only when a PEP dies without `RELEASE`.
Graceful shutdown already covers every planned exit; this is the unplanned-death path only.

**Resumption trigger:** a deployment where PEP crashes are frequent enough that 80 s of
reduced availability is felt, *and* the heartbeat channel has a bounded delivery latency to
size the grace period against. Neither is true of the demo or of a single-region deployment.

### 17.2 The batching window (Q3, T-022)

**64 records or 500 ms, whichever comes first.** Both configurable.

The window is bounded from both ends, and the upper bound is the interesting one.

**Upper bound — a batch must land before its lease can be reaped.** A commit arriving after
the lease has been reclaimed is a *late commit* (§11): the ledger rejects it, records a
reconciliation anomaly, and a real spend goes unrecorded in the budget. The reap cutoff is
`expires_at + S`, so the batching window must be small against `ttl` — 500 ms against a 60 s
TTL is a margin of 120×, which leaves the failure entirely dominated by process death rather
than by the batching choice.

**Lower bound — below about 10 ms the batching buys nothing.** The wakeups start costing more
than the writes they combine, and a ledger round trip is already off the hot path, so the
latency saved is latency nobody is waiting on.

**What the window actually costs.** A commit delayed by up to 500 ms leaves `leased` high for
that much longer, so a concurrent sibling sees marginally less `available` and may take a
smaller grant. That is a fairness effect, not a safety one — `Σ committed ≤ total` holds
throughout, because the budget is already deducted at `ACQUIRE`.

**What it buys.** Up to 64 commits become one transaction on the budget row, and that row is
the serialization point for every `ACQUIRE` in the mandate (§4.1's `FOR UPDATE`). Reducing
write transactions against it is the difference between the ledger being a bottleneck under
concurrent siblings and not.

The same window governs the decision-record emitter (T-022), for the same reasons and with a
looser constraint — an audit record has no reap deadline. Sharing the numbers means one thing
to tune rather than two.

---

## 18. Where the guards run: the PEP's database boundary (BC-01, ADR-085)

§6 proves safety for a PEP that follows the protocol and lies about amounts. That proof binds
the deployment only if the PEP **cannot do anything else** to the ledger. Until BC-01 every PEP
connected as the schema owner, so G1–G4 ran in the PEP's own process and a compromised PEP
could skip them: raise `total`, set `committed = 0`, or delete the audit chain.

### 18.1 Rule

1. **`ACQUIRE`, `RELEASE` and `LEDGER_COMMIT` run inside Postgres**, as `SECURITY DEFINER`
   functions owned by the schema owner: `ledger_acquire`, `ledger_release`,
   `ledger_commit_batch`. They are the §4.1, §4.5 and §4.4 pseudocode, guards included, and
   the only route a PEP has to `budgets`, `leases`, `reservations` and
   `reconciliation_anomalies`. `REAP` and `REVOKE` share `ledger_retire`, which no PEP may call.
2. **A PEP is a database login.** Each PEP instance connects as its own login, a member of the
   group role `agentiam_pep`. The group holds `EXECUTE` on the three functions and no
   `INSERT`, `UPDATE` or `DELETE` on the ledger tables.
3. **A lease belongs to the login that acquired it.** `ACQUIRE` records `leases.holder =
   session_user`. `RELEASE` and `LEDGER_COMMIT` refuse a lease another login holds
   (`insufficient_privilege`). The schema owner and superusers are exempt: they run the
   reaper, revocation and tests.
4. **A slice is bounded in time.** `ACQUIRE` refuses a `ttl` outside `(0, max_ttl]`
   (`max_ttl` = 1 hour), and stamps a PEP login's `expires_at` on the ledger's own clock
   (§9.4, since `0016`; before it, a caller clock more than `S` ahead was refused). So a
   lease's `expires_at` is never more than `max_ttl` past the ledger's clock, and the reaper
   (§4.6) bounds how long a compromised PEP can hold budget away from the pool.
5. **`pep_id` is a label, `holder` is the identity.** `pep_id` stays what the PEP calls itself
   on metrics and the console; only `holder` is authenticated.

The rest of what a PEP writes: `audit_records` is insert-only and `audit_chain_head` is
updatable (spec 08); `escalations` takes an `INSERT` only of a pending row with no grant
(row-level security), and the PEP cannot read the `grant` column, which holds elevated tokens
(TM-28). Nothing else is granted.

### 18.2 What a compromised PEP can do — stated exactly

| It can | Bounded by |
|---|---|
| Hold budget away from the pool by acquiring | its share (§18.3), and the reaper after `expires_at + S` |
| Under-report what it spent within a lease it holds (TM-23) | that lease's `outstanding` |
| Report spend it did not make, within its leases | that lease's `outstanding`, and over time its share (§18.3): the money is lost to the mandate, never created |
| Break the audit chain via the head row, or append records | detected by `verify_chain`; earlier records cannot be changed |
| Open escalations | a human still decides |
| **Call its own upstream tool directly**, with the tool's credentials | **not bounded by the ledger** — needs the tool to verify a ledger-issued authorization (future work) |

| It cannot | Because |
|---|---|
| Change a ceiling (`total`, `allocated`) or erase spend (`committed`) | no write on `budgets` |
| Fabricate a lease or resize one | no write on `leases`; `ACQUIRE` is the only insert |
| Release or settle another PEP's lease | §18.1 rule 3 |
| Rewrite or delete audit history | no `UPDATE`/`DELETE` on `audit_records` |
| Approve an escalation, or read an elevated token | row-level security; no `SELECT` on `grant` |

So the ledger's half of §1's claim — *safety does not depend on PEP correctness* — holds for
the deployment and not only the protocol: a compromised PEP's damage to the books every other
PEP relies on is bounded by the leases it holds, and §18.3 bounds those.

### 18.3 A login's share is capped (BC-03, ADR-087)

Rules 1–3 confine a PEP to its own leases. They do not bound how many it takes: `ACQUIRE`
granted `min(requested, available)`, so a compromised login could keep acquiring until the
pool was empty, or lease, settle, release and lease again. Capping each *grant* does not help,
for the same reason. The cap is on what a login has **drawn**.

**Definitions.** For a budget row `b` and a login `L`, at ledger instant `t`:

- A lease is *closed* when it leaves `active`. `ledger_retire` stamps `closed_at` with the
  ledger's clock; release, reap and revoke all pass through it.
- `draw(L, b, t)` = Σ over `L`'s leases on `b` of: `granted` for each lease still active, and
  `settled` for each lease closed after `t − share_window`.
- `cap(b)` = `b.max_fraction × b.total`.

**Rule.** For a login that is not the schema owner or a superuser, `ACQUIRE` grants
`min(requested, available, cap(b) − draw(L, b, t))`, under G1's row lock. If the pool still has
budget but `cap − draw ≤ 0`, the answer is `capped`. That is distinct from `unavailable`: the
pool is not spent, and another login may still draw from it. The PEP answers its request
`LEASE_UNAVAILABLE` (retryable) and does not mark the mandate exhausted.

**What it bounds — the claim, stated exactly.**

1. *Between acquires, `draw` never rises.* `LEDGER_COMMIT` moves money from `outstanding` to
   `settled` inside an active lease, which counts `granted` either way. Closing a lease
   replaces `granted` by `settled ≤ granted`. A closed lease ages out of the window. Only
   `ACQUIRE` raises `draw`, and it refuses past `cap`. So `draw(L, b, t) ≤ cap(b)` at every `t`.
2. *What `L` holds at any instant* — the outstanding of its active leases — is at most `cap(b)`.
3. *What `L` commits in any window of length `share_window`* is at most `cap(b)`. A commit
   lands only on an active lease. Every lease active at any point in `(t − share_window, t]`
   is either still active or closed inside that window, and is counted with at least its full
   `settled`.
4. So a compromised PEP that is cut off (its login disabled, its leases revoked) within one
   `share_window` of the compromise draws at most **one slice, `max_fraction × total`, of each
   pool**. That slice includes what the honest PEP had already drawn in the window, which only
   lowers the attacker's room. *Each pool* means every `spend_bdt` row on the ledger, not only
   the ones its agents' mandates fund: `ACQUIRE` takes any mandate id that has not expired
   (§18.5). Spec 11 §4.1 sums the slices into one figure per login, and §4.2 measures it as
   tight. (This claim first said "of each pool it serves"; BC-04 found that too narrow, and
   that expired mandates were reachable too, which §18.5 closed.)

`closed_at` and the window are on the ledger's clock, never the caller's `now`. A caller that
back-dated its `now` would otherwise age its own leases out of the window. The owner and
superusers are exempt, as in rule 3: they can already write `budgets` directly, so a cap on
them would bound nothing.

**What it does not bound.** Calls the PEP makes to its own upstream directly (§18.2), and a
login that is never cut off: over `k` windows it draws up to `k` slices. The bound is per
window by design, because a legitimate PEP is held to the same rate.

### 18.4 What did not change

The protocol: every operation, guard, state transition and return value in §3–§5 is the same,
and `agentiam_controlplane.db.ledger` keeps its Python signatures, so every existing caller and
test now exercises the SQL. The hot path: these calls were already off it (top-ups, the
settlement queue, the audit emitter).

### 18.5 An expired mandate is not leased (ADR-090, migration `0013`)

`ACQUIRE` answers `expired`, and grants nothing, when the mandate's `expires_at` is at or before
the ledger's clock, whoever the caller. Nothing honest leases from such a mandate: every token
issued under it has expired with it. `LEDGER_COMMIT` and `RELEASE` do not look at the mandate,
so reservations made before expiry still settle and their leases still return their
remainder. The PEP reads `expired` as an empty pool (`LeaseUnavailableError`), which for
leasing it now is. A mandate with no recorded expiry (rows from before migration `0010`, and
the demo's seeded mandate) is not affected.

What it bounds: a hijacked PEP's login no longer reaches the pools of expired mandates
(spec 11 §4.1). It still reaches every live one; pinning a login to the pools it serves is
spec 11 §6.
