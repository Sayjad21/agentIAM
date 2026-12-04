# Spec 11 — Exposure: the worst case if a node is hijacked

**Status:** accepted · **Ticket:** BC-04 · **ADR:** ADR-088
**Depends on:** [`03-attenuation.md`](03-attenuation.md) (scopes only narrow),
[`04-lease-protocol.md`](04-lease-protocol.md) §18 (the PEP's database boundary, the share cap),
[`07-revocation.md`](07-revocation.md) §6, [`10-scope-extraction.md`](10-scope-extraction.md) (routes)
**Consumed by:** BC-04 (`/v1/exposure`, the identity tree's overlay, `make demo-hijack`), BC-05

> A risk team's first question about an agent system is not "is this call allowed?" but "if
> this thing were taken over, how much could we lose?". This spec answers it **before anything
> runs**, from what the system already holds: the scopes in each token, the route table, the
> pools, and the share each PEP login may draw. Every figure is an **upper bound**, it names the
> mechanism that sets it, and it lists the assumptions it rests on. Nothing here is a model's
> estimate; each bound is a short proof over rules the ledger and the PEP already enforce.

---

## 1. The graph

Nodes are read from Postgres and the route table. No graph database: the graph is small (one
task's agents, the PEP logins, the pools) and is rebuilt per request.

| Node | Read from |
|---|---|
| **agent** — one per token chain | the task's decision records (as the identity tree, T-045): its effective scopes, spend ceiling and expiry (`RecordedAuthority`), and whether a block in its chain is revoked |
| **tool** | the route table (spec 10 §3): each rule's `tool`, and whether it **spends** — whether it extracts `payment.amount`, the one argument the PEP turns into a `spend_bdt` request |
| **pool** — a `spend_bdt` budget row | `budgets`: `total`, `committed`, `allocated`, `max_fraction`, `share_window` |
| **PEP login** | members of the `agentiam_pep` group role, and the leases each holds (`leases.holder`) |

| Edge | Meaning |
|---|---|
| agent → agent | delegation: the child's chain extends the parent's |
| agent → tool | one of the agent's effective scopes routes to that tool |
| tool → pool | a spending tool, called with this task's token, draws from the task's mandate pool |
| PEP login → pool | the login may call `ledger_acquire` on that row — **every** `spend_bdt` row of a mandate that has not expired, because the function takes any mandate id (§4). An expired mandate's row is drawn *settles only* |
| PEP login → tool | the PEP proxies to that tool and holds its credentials |

An **attack path** from a node is every edge reachable from it. A path that ends at a pool is a
way to move money in the books; one that ends at a spending tool without passing the ledger is
a way to move money outside them (§4.3).

## 2. Common quantities

For a `spend_bdt` row `b`, at the moment of the query:

- `unspent(b) = b.total − b.committed − b.allocated`: what the row can still pay out. `leased`
  is included, since an honest PEP's lease can still serve a hijacked agent's calls; `allocated`
  is excluded because it is counted on the child rows it moved to, so summing rows never counts
  a taka twice.
- `cap(b) = trunc(b.max_fraction × b.total, 4)` and `w(b) = b.share_window`, spec 04 §18.3.
- For a login `L`: `holding(L, b)`, the outstanding on its active leases, and `draw(L, b)`, as
  §18.3 defines it.
- `capped(b)`: every lease on `b` that is active or closed inside `w(b)` is held by a capped
  login — no schema owner or superuser has drawn from `b` in the window. When an uncapped login
  draws from a pool (a PEP still connected as the owner), the share bounds nothing on it.

## 3. A hijacked agent

The attacker holds agent `A`'s token and can present it to any PEP, as often as it likes, until
the token expires or is revoked. Its calls go through honest PEPs.

Let `S(A)` be its effective scopes, `c(A)` its `spend_bdt` ceiling, `t(A)` its `not_after`, and
`b(A)` its mandate's pool. Then `E(A)`, the most money the attacker can move, is:

| # | Rule | `E(A)` |
|---|---|---|
| A1 | No scope in `S(A)` routes to a spending tool | **0** |
| A2 | `c(A) = 0` | **0** |
| A3 | A block in its chain is revoked | **0**, once the revocation has reached every PEP (spec 07 §6: within `pull_interval`) |
| A4 | `t(A) ≤ now` | **0** |
| A5 | otherwise | `min(unspent(b(A)), R(b(A), t(A) − now))` |

where the **rate bound** `R(b, h) = |K| × cap(b) × ⌈h / w(b)⌉` if `capped(b)` and `t(A)` is set,
and `∞` otherwise; `K` is the set of PEP logins.

**Why each holds.**

- *A1.* A PEP turns a call into a `spend_bdt` request only on a route that extracts
  `payment.amount` (spec 10 §4.3); every other request carries a spend of zero and moves no
  money. Scopes only narrow down a chain (spec 03, INV-1), so every agent `A` can mint has
  `S ⊆ S(A)`: **A1 covers `A`'s whole subtree.** This is the rule that makes a reader that
  ingests untrusted documents worth exactly ৳0 to an attacker.
- *A2, A4.* A request above `c(A)` is refused by the caveat (`BUDGET_EXHAUSTED_CAVEAT`); an
  expired token is refused at verification.
- *A5, the pool.* Every taka a PEP allows is reserved from a lease on `b(A)`, and the ledger
  never lets `committed + leased + allocated` pass `total` (spec 04 §6).
- *A5, the rate.* Fix an honest login `L` and a horizon `(now, now + h]`. Every payment `L`
  allows in it is reserved from a lease that is either still active at `now + h` or closed at
  some `c ∈ (now, now + h]`; an honest PEP settles what it allowed before it releases
  (ADR-049), so a closed lease's `settled` is what it allowed. Cut `(now + h − k·w, now + h]`,
  `k = ⌈h/w⌉`, into `k` windows ending at `t_j = now + h − j·w`. Each closed lease falls in
  exactly one, and is counted at `settled` in `draw(L, b, t_j)`; the active ones are counted at
  `granted` in `draw(L, b, now + h)`. Since `draw ≤ cap` at every instant (§18.3, claim 1),
  what `L` allows in the horizon is at most `k × cap(b)`. Summing over `K` gives `R`.
- *A per-call ceiling does not bound a total.* `c(A)` caps each call (spec 02 §4.2), so a token
  with a ৳5,000 ceiling can make many ৳5,000 calls. A5 deliberately does not use it.

**Assumptions** (each is shown beside the figure): honest PEPs settle what they allow during the
horizon (a PEP that crashes mid-lease leaves what it allowed and did not settle as a late
commit the ledger refuses, spec 04 §11, so that amount is not counted in `draw`); `K`
is the set of logins as provisioned now; the scopes are `RecordedAuthority`'s, which is an
upper bound on the token (an unread caveat only narrows it); the route table is the one the
PEPs load.

## 4. A hijacked PEP

The attacker owns PEP process `P` and the password of its login `L`.

### 4.1 In the books

Through the ledger's functions — the only writes `L` has (§18.1) — `L` can draw from **every**
`spend_bdt` row `b` whose mandate has not expired, including other mandates' pools and
per-agent rows, because `ledger_acquire` takes any mandate id. Spec 04 §18.3's claim 4 said
"each pool it serves"; the login is not limited to those, and this spec counts all of them.
On an expired mandate's row (spec 04 §18.5, migration `0013`) it can only settle what it
already holds there, so that row adds `min(unspent(b), holding(L, b))` and nothing per window.
Until `0013`, expired mandates' rows were reachable too.

- **Now** — before any window rolls: `E_now(L) = Σ_b min(unspent(b), holding(L, b) + max(0, cap(b) − draw(L, b)))`.
  What it holds it can settle; what is left of its share it can lease and settle. When
  `draw ≤ cap`, the two terms sum to `cap(b)` less what it already settled in the window, so the
  term is at most `cap(b)`.
- **Per window it stays undetected:** `Σ_b min(unspent(b), cap(b))` more (§18.3, claim 3).

For a non-capped login (owner or superuser), the bound is `Σ_b unspent(b)`: the share binds only
logins it applies to, and an owner can write `budgets` directly.

### 4.2 Measured against the bound

`make demo-hijack` predicts `E_now` for the attacked pool, then plays the attacker through the
ledger's own API — acquire, settle the whole grant, release, acquire again, until Postgres says
`capped` — and reports what it moved. The bound is **tight**: the attacker reaches it exactly,
and cannot pass it (`tests/integration/test_exposure.py`).

### 4.3 Outside the books — not bounded

`P` holds the credentials of every tool it proxies (§18.2). It can call a spending tool directly,
and the ledger never sees it. **This spec does not bound that**, and the graph draws those edges
as unbounded rather than leaving them out. Closing it needs the tool to accept only payments the
ledger has authorized, which is future work. What §4.1 bounds is the damage to the books every
other PEP and the console rely on.

## 5. What is served

`GET /v1/exposure/{task_id}` returns the task's agents, the tools, the task's pool, every PEP
login, the edges between them, and for each agent and login: `worst_case` (a decimal, or `null`
for unbounded), the bounds that apply with the one that binds, the assumptions, and its attack
path as edge indices. `agentiam_core.exposure` computes all of it from plain facts; the control
plane only reads Postgres and the route table (`AGENTIAM_CONTROLPLANE_ROUTES_PATH`). Without a
route table every scope is treated as spending, which over-states and never under-states.

## 6. Open

- **Pinning logins to pools.** A login may draw from every pool (§4.1). An allow-list per pool
  would bound a hijacked PEP to the mandates it serves. It changes nothing in the demo, where
  every PEP serves every mandate, so it is not built.
- **Non-money dimensions** (`tool_calls`, `rows_read`) follow the same rules in their own units
  and are not yet served.
- **Detection time.** "Per window undetected" is the honest unit until revocation of a login is
  automated; BC-05 measures it.
