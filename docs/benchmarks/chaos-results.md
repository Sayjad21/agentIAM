<!--
  GENERATED FILE — do not edit.

  Regenerate with:  uv run python scripts/generate_chaos_results.py
  Source of truth:  docs/benchmarks/chaos/*.json, written by tests/chaos/ (T-052)
  Verify in CI:     uv run python scripts/generate_chaos_results.py --check
-->

# Chaos results

`PLAN.md` §13.2 defines twelve scenarios. T-052 built five (CH-1, CH-3, CH-4, CH-8, CH-10);
the research sprint of 2026-12-05 built the other seven (`research/lease-plan.md` GAP-F). CH-7
also runs against migration `0015`, the clock rule it found wrong, as `CH-07-before`, and
CH-6 without the fix it prompted (ADR-094) as `CH-06-before`, so each fix is a measurement and
not an assertion. CH-9's expectation is **not met by design**: drift
fails open while the embedding service is down (spec 09 §5), and its notes say so.

The **invariant checker (T-016) runs as a sidecar throughout every scenario**, sweeping the
ledger on a timer. It records three outcomes per sweep, not two: *held*, *violated*, and
*unavailable* — the last being a sweep that could not run at all, which is the honest state
during CH-1, when Postgres is genuinely stopped. Folding "unavailable" into "held" would
report a green run for a database that was not there.

Every scenario runs against real Postgres in a container, a real biscuit chain, the real
Cedar engine, the real lease ledger and the real audit chain. Where a mechanism stands in
for the one `PLAN.md` names, or an expectation is not met, it says so in that scenario's
notes rather than in a footnote.


## Summary

| ID | Scenario | Expected | Invariant sweeps | Verdict |
|---|---|---|---|---|
| CH-1 | Kill Postgres for 30 s | PEPs spend leases, then fail closed; recovery is clean; invariant holds | 3 held / 0 violated / 10 unavailable | held |
| CH-2 | Kill Redis for 30 s | revocation falls back to pull; leases unaffected | 142 held / 0 violated | held |
| CH-3 | SIGKILL one PEP of three | its lease strands <= TTL then reclaims; others unaffected | 11 held / 0 violated | held |
| CH-4 | Partition PEP<->ledger | bounded spend, then fail closed | 3 held / 0 violated | held |
| CH-5 | 500 ms latency on the ledger | top-ups slow, decisions unaffected | 64 held / 0 violated | held |
| CH-6 | Packet loss 10% | retries with backoff; no double-spend | 46 held / 0 violated | held |
| CH-7 | Clock skew +60 s on one PEP | tolerance honoured; no spurious denials or expiries | 100 held / 0 violated | held |
| CH-8 | Ollama down | template fallback; no hot-path impact | 3 held / 0 violated | held |
| CH-9 | Embedding service down | strict scopes escalate, log-only allows | 5 held / 0 violated | held |
| CH-10 | Rolling restart under load | zero dropped requests; invariant holds | 15 held / 0 violated | held |
| CH-11 | Postgres connection-pool exhaustion | graceful 503; fail closed | 26 held / 0 violated | held |
| CH-12 | Disk full on the audit ledger | requests denied; alert raised | 17 held / 0 violated | held |

Sub-scenarios — additional runs that probe one aspect of a scenario above:

| Run | Title | Invariant sweeps | Verdict |
|---|---|---|---|
| CH-01-audit | Kill Postgres for 30 s — the audit path | 3 held / 0 violated / 10 unavailable | held |
| CH-04-shutdown | Partition PEP <-> ledger — graceful shutdown | 135 held / 0 violated | held |
| CH-06-before | Packet loss 10% — before ADR-094 | 47 held / 0 violated | held |
| CH-07-before | Clock skew +60 s on one PEP — before 0016 | 100 held / 0 violated | held |
| CH-08-blackhole | Ollama black-holed (accepts, never answers) | 3 held / 0 violated | held |
| CH-08-compiler | Ollama down — the NL compiler | 25 held / 0 violated | held |
| CH-10-settlement | Rolling restart under load — where the spent budget goes | 13 held / 0 violated | held |

---

## CH-01 — Kill Postgres for 30 s

**Expected:** PEPs spend leases, then fail closed; recovery is clean; invariant holds

Run `2144e649-1c68-4329-8b73-1207acf2ce42` at `2026-12-05T10:00:15.587411+00:00`, 31.843 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **13 sweeps** — 3 held, 0 violated, 10 unavailable.

Sweeps that could not run:

- `InterfaceError: (sqlalchemy.dialects.postgresql.asyncpg.InterfaceError) <class 'asyncpg.exceptions._base.InterfaceError'>: connection is closed
[SQL: 
    SELECT
        b.id  `
- `ConnectionError: unexpected connection_lost() call`
- `ConnectionRefusedError: [WinError 1225] The remote computer refused the network connection`
- `CannotConnectNowError: the database system is starting up`

| Measurement | Value |
|---|---|
| `leased_before_outage` | `300.0000` |
| `local_remaining_at_cut` | `200.0000` |
| `committed_before_outage` | `0.0000` |
| `outage_s` | `30.38` |
| `spent_during_outage` | `200.0000` |
| `served_during_outage` | `8` |
| `refused_during_outage` | `6` |
| `recovery_s` | `0.55` |
| `leased_after_recovery` | `300.0000` |
| `acquire_failures` | `1` |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| healthy | 4 | 4 | 0 | `200`: 4 | — | 7.663 | 11.686 |
| during outage | 14 | 8 | 0 | `200`: 8, `429`: 6 | `LEASE_UNAVAILABLE`: 6 | 3.588 | 5.918 |
| after recovery | 4 | 4 | 0 | `200`: 4 | — | 3.503 | 4.846 |

Timeline:

- `  0.000 s`  scenario started
- `  0.059 s`  stopping postgres
- `  0.643 s`  postgres stopped
- ` 31.024 s`  starting postgres
- ` 31.776 s`  postgres accepting connections after 0.5 s
- ` 31.840 s`  scenario ended
- ` 31.840 s`  final sweep

**Notes:**

- The clock is frozen, so no lease expired during the outage. CH-1 is about an unreachable ledger; expiry is CH-3's subject.


---

## CH-01-audit — Kill Postgres for 30 s — the audit path

**Expected:** every record buffered during the outage reaches the chain afterwards

Run `61f1d877-89a8-42ea-9ad6-21d1d34f9576` at `2026-12-05T10:00:48.194197+00:00`, 31.68 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **13 sweeps** — 3 held, 0 violated, 10 unavailable.

Sweeps that could not run:

- `InterfaceError: (sqlalchemy.dialects.postgresql.asyncpg.InterfaceError) <class 'asyncpg.exceptions._base.InterfaceError'>: connection is closed
[SQL: 
    SELECT
        b.id  `
- `ConnectionError: unexpected connection_lost() call`
- `ConnectionRefusedError: [WinError 1225] The remote computer refused the network connection`

| Measurement | Value |
|---|---|
| `records_before_outage` | `1` |
| `allowed_while_unrecordable` | `143` |
| `records_landed` | `143` |
| `emitter_failed_batches` | `7` |
| `emitter_lost_records` | `0` |
| `emitter_dropped` | `0` |
| `final_sweep_readable` | yes |

Timeline:

- `  0.000 s`  scenario started
- `  0.058 s`  stopping postgres
- ` 30.815 s`  starting postgres
- ` 31.677 s`  scenario ended
- ` 31.677 s`  final sweep

**Notes:**

- Every one of the 143 records written while Postgres was stopped reached the chain after it came back (143 landed, 0 lost, 7 failed write attempts along the way). Before the fix this scenario measured the opposite: the emitter bounded every failure by max_retries and discarded the batch, so an outage was indistinguishable from a poison batch and the PEP kept authorizing requests it could no longer record. STATUS.md gap 20, now closed.


---

## CH-02 — Kill Redis for 30 s

**Expected:** revocation falls back to pull; leases unaffected

Run `dade3f05-fe4b-476c-97e3-3931c53321b4` at `2026-12-05T10:01:24.238195+00:00`, 36.31 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **142 sweeps** — 142 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `child_paid_before_the_pull` | `3` |
| `child_refused_after_s` | `0.8270502999948803` |
| `root_served_during_outage` | `116` |
| `root_refused_during_outage` | `0` |
| `served` | `129` |
| `committed` | `1290.0000` |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| before | 4 | 4 | 0 | `200`: 4 | — | 5.026 | 6.405 |
| root during the outage | 116 | 116 | 0 | `200`: 116 | — | 4.387 | 8.323 |
| after | 4 | 4 | 0 | `200`: 4 | — | 4.167 | 7.414 |

Timeline:

- `  0.000 s`  scenario started
- `  1.566 s`  stopping Redis
- `  2.227 s`  child revoked in the database
- ` 33.033 s`  starting Redis
- ` 36.308 s`  scenario ended
- ` 36.308 s`  final sweep

**Notes:**

- RedisRevocationSet as deployed, pulling GET /v1/revocations every 1 s with a 3 s staleness limit. A child token revoked in the database during the outage, with no publisher: only the pull can carry it.


---

## CH-03 — SIGKILL one PEP of three

**Expected:** its lease strands <= TTL then reclaims; others unaffected

Run `7ff549d2-0fe9-4949-9ad5-46acd1ba0c81` at `2026-12-05T10:02:05.413878+00:00`, 2.244 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **11 sweeps** — 11 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `lease_size` | `200.0000` |
| `leased_with_three_holders` | `600.0000` |
| `survivor_heartbeats_after_kill` | `8` |
| `leased_while_stranded` | `600.0000` |
| `invariant_held_while_stranded` | yes |
| `leased_after_reap` | `400.0000` |
| `documented_worst_case_strand_s` | `80.0` |
| `final_sweep_readable` | yes |

Timeline:

- `  0.000 s`  scenario started
- `  0.929 s`  three leases held
- `  0.938 s`  killing pep-doomed
- `  0.940 s`  pep-doomed exited 1
- `  1.728 s`  reaped one second inside the skew margin
- `  1.736 s`  reaped past the skew margin
- `  2.242 s`  scenario ended
- `  2.242 s`  final sweep

**Notes:**

- Reclamation is observed by advancing an injected `now` into `reap()`, not by sleeping for the TTL. The bound under test is the ledger's `expires_at + S`, which is a value, not a wall-clock wait.


---

## CH-04 — Partition PEP <-> ledger

**Expected:** bounded spend, then fail closed

Run `8d33624c-7cbd-4afb-9854-e5975b6894bc` at `2026-12-05T10:02:11.586412+00:00`, 0.194 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **3 sweeps** — 3 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `leased_at_cut` | `120.0000` |
| `committed_at_cut` | `80.0000` |
| `local_remaining_at_cut` | `120.0000` |
| `served_during_partition` | `6` |
| `spent_during_partition` | `120.0000` |
| `hot_path_p99_ms_partitioned` | `3.805` |
| `hot_path_p99_ms_healthy` | `8.046` |
| `committed_during_partition` | `80.0000` |
| `invariant_held_during_partition` | yes |
| `blackholed_connections` | `0` |
| `frozen_chunks` | `2` |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| healthy | 4 | 4 | 0 | `200`: 4 | — | 7.606 | 8.046 |
| during partition | 11 | 6 | 0 | `200`: 6, `429`: 5 | `LEASE_UNAVAILABLE`: 5 | 3.066 | 3.805 |
| after heal | 4 | 4 | 0 | `200`: 4 | — | 3.284 | 3.834 |

Timeline:

- `  0.000 s`  scenario started
- `  0.045 s`  cutting PEP -> ledger (blackhole)
- `  0.079 s`  healing the partition
- `  0.186 s`  scenario ended
- `  0.186 s`  final sweep


---

## CH-04-shutdown — Partition PEP <-> ledger — graceful shutdown

**Expected:** a partitioned PEP's `LeasePool.aclose()` completes within a bound, without the partition healing

Run `62d6b177-6240-4ba8-a069-d34f4a4e9ceb` at `2026-12-05T10:02:12.596589+00:00`, 35.349 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **135 sweeps** — 135 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `graceful_close_completed_while_partitioned` | yes |
| `graceful_close_seconds` | `35.1` |
| `leases_kept_owing` | `1` |
| `graceful_close_raised` | `None` |
| `final_sweep_readable` | yes |

Timeline:

- `  0.000 s`  scenario started
- `  0.133 s`  cutting, then asking the pool to close
- ` 35.260 s`  healing
- ` 35.260 s`  scenario ended
- ` 35.264 s`  final sweep

**Notes:**

- Until ADR-095 a partitioned PEP could not complete a graceful shutdown: `aclose()` drains in-flight top-ups and then RELEASEs, both need the ledger, and nothing bounded a ledger call; only healing the partition released it. Every ledger statement and connect is now bounded at 5 s, and a connection whose statement timed out is aborted rather than closed gracefully, because asyncpg's graceful close waits for a cancel request that a black hole never answers. The shutdown now ends inside the partition, mostly spent in ADR-094's wait for the owed settlement; the pool then keeps the lease for the reaper, so it strands for at most TTL + S, as in CH-3.


---

## CH-05 — 500 ms latency on the ledger

**Expected:** top-ups slow, decisions unaffected

Run `69901314-bc2a-4611-b5ac-d261a8c266f2` at `2026-12-05T10:02:51.927233+00:00`, 15.984 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **64 sweeps** — 64 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `decision_p99_ms_healthy` | `9.795` |
| `decision_p99_ms_slow_ledger` | `6.682` |
| `served_with_a_slow_ledger` | `128` |
| `refused_waiting_for_a_top_up` | `72` |
| `chunks_delayed` | `132` |
| `paid` | `1880.0000` |
| `committed` | `1880.0000` |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| healthy | 60 | 60 | 0 | `200`: 60 | — | 4.784 | 9.795 |
| 500 ms ledger | 200 | 128 | 0 | `200`: 128, `429`: 72 | `LEASE_UNAVAILABLE`: 72 | 4.105 | 6.682 |

Timeline:

- `  0.000 s`  scenario started
- `  3.599 s`  latency on
- ` 15.748 s`  latency off
- ` 15.981 s`  scenario ended
- ` 15.981 s`  final sweep

**Notes:**

- The fault proxy's LATENCY mode, 250 ms each way on every chunk of the PEP's ledger connection (a TCP proxy, not netem: ADR-049). Payments of 10 at 20 a second against leases of 500, so a top-up is due every 2.5 s.


---

## CH-06 — Packet loss 10%

**Expected:** retries with backoff; no double-spend

Run `6b39b34a-5e17-4e85-9def-5df38a791239` at `2026-12-05T10:03:24.486354+00:00`, 11.534 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **46 sweeps** — 46 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `reconciliation_anomalies` | `0` |
| `anomaly_amount` | `0` |
| `settlements_applied` | `241` |
| `settlements_declined` | `0` |
| `settlements_dropped` | `0` |
| `released_with_open_reservations` | `0` |
| `owed_at_release` | `3` |
| `leases_kept_owing` | `0` |
| `paid_but_not_in_the_books` | `0.0000` |
| `responses_dropped` | `57` |
| `settlement_attempts_failed` | `16` |
| `audit_batches_failed` | `39` |
| `served` | `241` |
| `refused` | `59` |
| `paid` | `2410.0000` |
| `committed` | `2410.0000` |
| `audit_records` | `300` |
| `audit_records_distinct` | `300` |
| `audit_chain_ok` | yes |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| lossy ledger | 300 | 241 | 0 | `200`: 241, `429`: 59 | `LEASE_UNAVAILABLE`: 59 | 4.455 | 10.3 |

Timeline:

- `  0.000 s`  scenario started
- `  0.000 s`  10% of ledger responses dropped
- `  9.905 s`  loss off
- ` 11.523 s`  scenario ended
- ` 11.532 s`  final sweep

**Notes:**

- TCP shows a client packet loss as stalls and resets, not missing bytes. The fault proxy's LOSSY mode resets the connection in place of one response in ten (seeded), after the request reached Postgres: the commit or grant applied, the acknowledgement lost. A TCP proxy, not netem (ADR-049).


---

## CH-06-before — Packet loss 10% — before ADR-094

**Expected:** retries with backoff; no double-spend

Run `33e39e48-c1d1-47e5-99e4-07ce03baf6af` at `2026-12-05T10:03:11.827557+00:00`, 11.886 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **47 sweeps** — 47 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `reconciliation_anomalies` | `43` |
| `anomaly_amount` | `430.0000` |
| `settlements_applied` | `211` |
| `settlements_declined` | `88` |
| `settlements_dropped` | `0` |
| `released_with_open_reservations` | `0` |
| `owed_at_release` | `0` |
| `leases_kept_owing` | `0` |
| `paid_but_not_in_the_books` | `430.0000` |
| `responses_dropped` | `60` |
| `settlement_attempts_failed` | `18` |
| `audit_batches_failed` | `28` |
| `served` | `299` |
| `refused` | `1` |
| `paid` | `2990.0000` |
| `committed` | `2560.0000` |
| `audit_records` | `300` |
| `audit_records_distinct` | `300` |
| `audit_chain_ok` | yes |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| lossy ledger | 300 | 299 | 0 | `200`: 299, `429`: 1 | `LEASE_UNAVAILABLE`: 1 | 4.45 | 8.684 |

Timeline:

- `  0.000 s`  scenario started
- `  0.000 s`  10% of ledger responses dropped
- ` 10.524 s`  loss off
- ` 11.884 s`  scenario ended
- ` 11.884 s`  final sweep

**Notes:**

- TCP shows a client packet loss as stalls and resets, not missing bytes. The fault proxy's LOSSY mode resets the connection in place of one response in ten (seeded), after the request reached Postgres: the commit or grant applied, the acknowledgement lost. A TCP proxy, not netem (ADR-049).
- Run without ADR-094: the pool releases a lease after one drain even if settlements against it are still queued. What that loses is recorded, not asserted; it varies with which responses the proxy drops.


---

## CH-07 — Clock skew +60 s on one PEP

**Expected:** tolerance honoured; no spurious denials or expiries

Run `a066b08d-bb1d-4d5a-94ac-646621366c2d` at `2026-12-05T10:04:05.651986+00:00`, 25.026 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **100 sweeps** — 100 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `ch7_slow.spent` | `869` |
| `ch7_slow.refused_locally` | `0` |
| `ch7_slow.acquire_failures` | `0` |
| `ch7_true.spent` | `869` |
| `ch7_true.refused_locally` | `0` |
| `ch7_true.acquire_failures` | `0` |
| `ch7_fast.spent` | `867` |
| `ch7_fast.refused_locally` | `0` |
| `ch7_fast.acquire_failures` | `0` |
| `leases_reaped` | `0` |
| `settlements_refused_as_anomalies` | `0` |
| `spent_by_the_peps` | `2605` |
| `committed_in_the_books` | `2605.0000` |
| `final_sweep_readable` | yes |

Timeline:

- `  0.000 s`  scenario started
- `  0.000 s`  traffic started
- ` 25.018 s`  traffic stopped
- ` 25.023 s`  scenario ended
- ` 25.023 s`  final sweep

**Notes:**

- Three PEP logins with clocks -60 s, 0 and +60 s off true time; 12 s leases; the reaper sweeps every 0.5 s on the ledger's clock. Run at head: a PEP login's lease stamped on the ledger's clock (0016).


---

## CH-07-before — Clock skew +60 s on one PEP — before 0016

**Expected:** tolerance honoured; no spurious denials or expiries

Run `d713a8f9-fd90-4928-9af5-b647cb2ed84e` at `2026-12-05T10:03:39.857362+00:00`, 25.034 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **100 sweeps** — 100 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `ch7_slow.spent` | `855` |
| `ch7_slow.refused_locally` | `0` |
| `ch7_slow.acquire_failures` | `0` |
| `ch7_true.spent` | `855` |
| `ch7_true.refused_locally` | `0` |
| `ch7_true.acquire_failures` | `0` |
| `ch7_fast.spent` | `0` |
| `ch7_fast.refused_locally` | `417` |
| `ch7_fast.acquire_failures` | `2` |
| `leases_reaped` | `6` |
| `settlements_refused_as_anomalies` | `810` |
| `spent_by_the_peps` | `1710` |
| `committed_in_the_books` | `900.0000` |
| `final_sweep_readable` | yes |

Timeline:

- `  0.000 s`  scenario started
- `  0.000 s`  traffic started
- ` 25.025 s`  traffic stopped
- ` 25.031 s`  scenario ended
- ` 25.031 s`  final sweep

**Notes:**

- Three PEP logins with clocks -60 s, 0 and +60 s off true time; 12 s leases; the reaper sweeps every 0.5 s on the ledger's clock. Run at migration 0015, the old rule: a lease stamped on the PEP's clock.


---

## CH-08 — Ollama down

**Expected:** template fallback; no hot-path impact

Run `7aa97e71-0b00-4cdd-b44c-f0dbce5bed17` at `2026-12-05T10:04:35.256760+00:00`, 0.555 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **3 sweeps** — 3 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `served_with_ollama_down` | `12` |
| `hot_path_p99_ms` | `151.775` |
| `hot_path_p50_ms` | `131.358` |
| `embedding_timeout_s` | `2.0` |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| ollama refusing connections | 12 | 12 | 0 | `200`: 12 | — | 131.358 | 151.775 |

Timeline:

- `  0.000 s`  scenario started
- `  0.549 s`  scenario ended
- `  0.549 s`  final sweep

**Notes:**

- Both halves of the expectation hold: the template fallback (T-031) answers the compiler when the model is down (CH-08-compiler), and the hot path is unaffected.
- An unreachable Ollama costs the hot path p50 131.358 ms / p99 151.775 ms: each request waits at most 120 ms for the model and then goes on with drift unassessed (spec 09 §5 fails it open). Before APICTA-07 the same scenario measured p99 6,066 ms, because the embedding client was synchronous and called from the event loop (STATUS gap 22, closed). All 12 requests were allowed.
- Measured on the Windows development host, and it invalidated this scenario's first premise: a connect to a *closed* 127.0.0.1 port does not refuse, it raises ConnectTimeout after ~3 s — port 9 included. There is no cheap-failure mode for an unreachable local service on Windows.


---

## CH-08-blackhole — Ollama black-holed (accepts, never answers)

**Expected:** requests still allowed; each waits at most the assess bound

Run `90c7b45b-b72d-435a-9163-e00483363613` at `2026-12-05T10:04:37.076406+00:00`, 0.434 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **3 sweeps** — 3 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `embedding_timeout_s` | `2.0` |
| `assess_timeout_ms` | `120.0` |
| `baseline_p99_ms` | `17.314` |
| `blackholed_p99_ms` | `147.571` |
| `nine_requests_three_at_a_time_wall_s` | `0.4` |
| `blackholed_connections` | `10` |
| `assessments_timed_out` | `9` |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| no intent headers (oracle not consulted) | 6 | 6 | 0 | `200`: 6 | — | 15.005 | 17.314 |
| ollama black-holed | 9 | 9 | 0 | `200`: 9 | — | 123.672 | 147.571 |

Timeline:

- `  0.000 s`  scenario started
- `  0.431 s`  scenario ended
- `  0.431 s`  final sweep

**Notes:**

- A black-holed Ollama now costs a request at most the 120 ms assess bound: p99 147.571 ms against a baseline p99 of 17.314 ms, nine requests three at a time in 0.4 s. Before APICTA-07 each uncached request paid the full 2.0 s embedding timeout on the event loop, and three concurrent requests took over 6 s. Outcomes are unchanged — spec 09 §5 fails drift open.


---

## CH-08-compiler — Ollama down — the NL compiler

**Expected:** typed error inside the timeout; the template compiler answers

Run `35e67c3c-c09a-4f69-94d0-fd8bf4dd9c36` at `2026-12-05T10:04:38.230023+00:00`, 7.527 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **25 sweeps** — 25 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `warm_returned` | no |
| `warm_s` | `2.532` |
| `generate_failed_after_s` | `2.485` |
| `generate_error` | `OllamaError` |
| `compiled_by` | `template` |
| `fallback_compile_s` | `2.507` |
| `final_sweep_readable` | yes |

Timeline:

- `  0.000 s`  scenario started
- `  7.524 s`  scenario ended
- `  7.524 s`  final sweep

**Notes:**

- With Ollama unreachable the compiler fails over to the offline template compiler (APICTA-01 Part D, T-031): a quarantine sentence compiled in 2.51 s, appended to the current policy. DEMO.md drill F-2 now has a recovery for the demo's policy shapes; other sentences get the list of shapes the offline compiler understands.


---

## CH-09 — Embedding service down

**Expected:** strict scopes escalate, log-only allows

Run `68420ded-46e1-49db-ba6b-d030f9d32db6` at `2026-12-05T10:04:50.057929+00:00`, 1.11 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **5 sweeps** — 5 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `strict_allowed` | `8` |
| `strict_escalated` | `0` |
| `log_only_allowed` | `8` |
| `strict_p99_ms` | `147.707` |
| `log_only_p99_ms` | `139.54` |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| strict route (payments) | 8 | 8 | 0 | `200`: 8 | — | 138.888 | 147.707 |
| log_only route (invoices) | 8 | 8 | 0 | `200`: 8 | — | 124.355 | 139.54 |

Timeline:

- `  0.000 s`  scenario started
- `  1.062 s`  scenario ended
- `  1.072 s`  final sweep

**Notes:**

- PLAN.md expected strict scopes to escalate while the embedding service is down. The shipped design fails drift open on every route (spec 09 §5): an outage of an advisory heuristic must not stop payments, and an escalation per payment for the length of an outage would. Measured here: every request on both routes allowed, drift unassessed. Drift work is deferred; this records the gap rather than closing it.


---

## CH-10 — Rolling restart under load

**Expected:** zero dropped requests; invariant holds

Run `12e2e2c3-5c61-4a9d-ac02-6ad7ae218f19` at `2026-12-05T10:04:55.276735+00:00`, 3.594 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **15 sweeps** — 15 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `leased_with_three_instances` | `15000.0000` |
| `restarts` | `3` |
| `requests_sent` | `216` |
| `requests_dropped` | `0` |
| `sweeps_during_restarts` | `12` |
| `settlement_backlog_when_load_stopped` | `2` |
| `settlement_counters` | `applied`: 113, `declined`: 0, `dropped`: 0, `failed_attempts`: 0, `still_pending`: 0, `shutdown_timeouts`: 0 |
| `leased_after_restarts` | `14435.0000` |
| `committed_after_restarts` | `1080.0000` |
| `spent_locally` | `1080.0000` |
| `pool_available_after_restarts` | `184485.0000` |
| `lease_rows_by_state` | `active`: 3, `released`: 3 |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| continuous load across the restart | 216 | 216 | 0 | `200`: 216 | — | 8.432 | 17.991 |

Timeline:

- `  0.000 s`  scenario started
- `  0.535 s`  draining pep-roll-0
- `  0.540 s`  stopping pep-roll-0 (RELEASE)
- `  1.279 s`  starting pep-roll-0 (ACQUIRE)
- `  1.372 s`  pep-roll-0 back in rotation
- `  1.372 s`  draining pep-roll-1
- `  1.372 s`  stopping pep-roll-1 (RELEASE)
- `  2.165 s`  starting pep-roll-1 (ACQUIRE)
- `  2.243 s`  pep-roll-1 back in rotation
- `  2.243 s`  draining pep-roll-2
- `  2.243 s`  stopping pep-roll-2 (RELEASE)
- `  2.990 s`  starting pep-roll-2 (ACQUIRE)
- `  3.069 s`  pep-roll-2 back in rotation
- `  3.583 s`  settlement queues drained
- `  3.592 s`  scenario ended
- `  3.592 s`  final sweep

**Notes:**

- An instance is the whole PEP object graph rebuilt, with a real RELEASE and a real ACQUIRE against Postgres, but not a new OS process. CH-3 is the real-process scenario. The risk a rolling restart carries is in the ledger, which is fully exercised here.
- Two throughput observations from tuning this scenario, both unrelated to restarts and both the PEP correctly failing closed. (1) With the lease at 500 and four workers, the low-water mark leaves 25 payments of headroom and the load spent it before the top-up's ACQUIRE landed — 14 LEASE_UNAVAILABLE in 10,434 requests; that is the case T-015 (adaptive lease sizing, deferred) exists for. (2) Settlement cost one LEDGER_COMMIT per reservation, each taking FOR UPDATE on the same pool row, so three instances serialized; since `LeasePool._release` drains the queue before retiring a lease, a backlog larger than a lease's spending stalled the top-up behind it — 7,053 refusals in 21,006 requests at concurrency=4, pace=5 ms.
- (2) is fixed. T-053 batches settlements sharing a lease into one transaction (`ledger_commit_batch`), so N lock acquisitions became one. Re-measured at the same concurrency=4, pace=5 ms that produced 7,053 refusals in 21,006 requests (33.6%): **22 in 1,083 (2.0%)**, a 17x reduction in refusal rate. At this scenario's committed paced load the settlement backlog when traffic stopped fell from 442 to 10. What remains is (1), which is lease sizing and belongs to T-015.
- 216 requests spent 1080.0000, and the ledger agrees: committed=1080.0000 across 3 restarts. Before T-052 this read committed=0 — no production caller reached LEDGER_COMMIT, so every RELEASE returned spent budget to the pool. Closed by `agentiam_pep.settlement`.


---

## CH-10-settlement — Rolling restart under load — where the spent budget goes

**Expected:** a RELEASE returns only the unspent remainder of the lease

Run `e3a5542b-41b6-4909-91a1-568b3a45b98d` at `2026-12-05T10:04:59.750433+00:00`, 3.132 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **13 sweeps** — 13 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `pool_available_before` | `185000.0000` |
| `spent_by_instance_0` | `3000.0000` |
| `committed_after_release` | `3000.0000` |
| `pool_available_after` | `187000.0000` |
| `returned_to_pool` | `2000.0000` |
| `final_sweep_readable` | yes |

Timeline:

- `  0.000 s`  scenario started
- `  3.024 s`  stopping pep-roll-0 gracefully (settle, then RELEASE)
- `  3.129 s`  scenario ended
- `  3.129 s`  final sweep

**Notes:**

- Instance 0 spent 3000.0000 of a 5000.0000 lease and then released it. The pool got back 2000.0000 — the unspent remainder only — and `committed` moved to 3000.0000. Before T-052 the pool got the whole 5000.0000 back and `committed` stayed at 0, so the 3000.0000 was spendable twice.


---

## CH-11 — Postgres connection-pool exhaustion

**Expected:** graceful 503; fail closed

Run `d935cf45-5166-44e2-a277-de3ba79644b0` at `2026-12-05T10:05:06.851209+00:00`, 6.265 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **26 sweeps** — 26 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `served_while_exhausted` | `10` |
| `refused_503_fail_closed` | `43` |
| `refused_429_lease` | `7` |
| `statuses_while_exhausted` | `200`: 10, `429`: 7, `503`: 43 |
| `p99_ms_while_exhausted` | `7.97` |
| `served_after_recovery` | `10` |
| `paid` | `300.0000` |
| `committed` | `300.0000` |
| `audit_records` | `37` |
| `decisions_recorded_and_served` | `30` |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| healthy | 10 | 10 | 0 | `200`: 10 | — | 6.337 | 6.881 |
| pool exhausted | 60 | 10 | 0 | `200`: 10, `429`: 7, `503`: 43 | `CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED`: 43, `LEASE_UNAVAILABLE`: 7 | 3.23 | 7.97 |
| recovered | 10 | 10 | 0 | `200`: 10 | — | 6.367 | 9.616 |

Timeline:

- `  0.000 s`  scenario started
- `  0.894 s`  pool exhausted
- `  2.715 s`  pool returned
- `  6.262 s`  scenario ended
- `  6.263 s`  final sweep

**Notes:**

- The PEP's own SQLAlchemy pool: 2 connections, no overflow, 1 s checkout timeout, both held by a sleeping statement. Audit buffer of 16.


---

## CH-12 — Disk full on the audit ledger

**Expected:** requests denied; alert raised

Run `9188baf5-2c70-4eab-9894-f236cf862ebc` at `2026-12-05T10:05:16.958261+00:00`, 3.911 s. Verdict: **held**.

Invariant sidecar, sweeping every 0.25 s: **17 sweeps** — 17 held, 0 violated, 0 unavailable.

| Measurement | Value |
|---|---|
| `volume_filled` | yes |
| `metric_audit_write_failures_total` | `46.0` |
| `served_while_full` | `35` |
| `refused_503_fail_closed` | `45` |
| `statuses_while_full` | `200`: 35, `503`: 45 |
| `audit_writes_failed` | `46` |
| `audit_records_lost` | `0` |
| `audit_records` | `55` |
| `served_in_all` | `55` |
| `audit_chain_ok` | yes |
| `paid` | `550.0000` |
| `committed` | `550.0000` |
| `final_sweep_readable` | yes |

| Load | Sent | 2xx | Dropped | Statuses | Reason codes | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| healthy | 10 | 10 | 0 | `200`: 10 | — | 6.258 | 9.343 |
| audit volume full | 80 | 35 | 0 | `200`: 35, `503`: 45 | `CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED`: 45 | 3.576 | 10.465 |
| recovered | 10 | 10 | 0 | `200`: 10 | — | 5.327 | 6.787 |

Timeline:

- `  0.000 s`  scenario started
- `  0.271 s`  filling the audit volume
- `  3.467 s`  freeing the audit volume
- `  3.909 s`  scenario ended
- `  3.909 s`  final sweep

**Notes:**

- audit_records on its own tablespace, an 8 MB tmpfs at /mnt/audit, filled by a filler table until Postgres answers disk_full. WAL and every other table keep their space. Audit buffer of 32.
- filler stopped: DBAPIError: (sqlalchemy.dialects.postgresql.asyncpg.Error) <class 'asyncpg.exceptions.DiskFullError'>: could not extend file "pg_tblspc/16576/PG_16_202307071/16384/16580": 

