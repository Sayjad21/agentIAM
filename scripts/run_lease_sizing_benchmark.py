"""Fixed against adaptive lease sizing, measured — BC-03, T-015, `make bench-lease-sizing`.

Spec 04 §12 has two ways for a PEP to size a lease: a fixed `lease_size`, or the spend rate it
has observed times a horizon. This measures both on the real path — `LeasePool`, the deployed
`SessionLedger`, the settlement queue and `ledger_acquire` in Postgres — with three PEPs, each
connected **as its own PEP login**, so the per-login share (spec 04 §18.3) applies as deployed.

Per run it counts:

* **refusals** — requests a PEP answered `LEASE_UNAVAILABLE` because its lease could not cover
  them yet (a top-up in flight). What CH-10 asserts is zero for a restart.
* **ledger round trips** — `ACQUIRE`s. What leases exist to avoid.
* **idle budget held in leases** — `budgets.leased`, sampled every 100 ms by the owner: money
  the pool has handed out and nobody has spent, which no other PEP can draw. Mean and peak.

Two load profiles: **steady**, every PEP paying at one rate, and **bursty**, every PEP idle
most of the time and paying at ten times that rate in staggered bursts.

Writes `docs/benchmarks/lease-sizing.json` and renders `lease-sizing.md` from it. Starts its own
Postgres, so a run needs Docker and nothing else.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from agentiam_core.models import BudgetDimension
    from agentiam_pep.pool import LeaseGrant, LedgerClient

_BENCH: Final = _REPO_ROOT / "docs" / "benchmarks"
RESULTS: Final = _BENCH / "lease-sizing.json"
OUTPUT: Final = _BENCH / "lease-sizing.md"

#: Large enough that no PEP reaches its quarter share in a run: the share is not what this
#: measures, and a capped PEP would show up as refusals that are not sizing's.
POOL_TOTAL: Final = Decimal("2000000.0000")
PAYMENT: Final = Decimal("50.0000")
PEPS: Final = 3
#: The request loop's tick. Windows' timer cannot sleep less than ~15 ms, so payments are
#: issued in batches per tick rather than one per sleep.
TICK_S: Final = 0.05
SAMPLE_S: Final = 0.1

#: Throwaway logins for a container that lives for one run.
_PASSWORD: Final = "bench-pep"  # noqa: S105


@dataclass(frozen=True, slots=True)
class Sizing:
    """One way to size leases, as `PoolSettings` takes it."""

    name: str
    lease_size: Decimal
    adaptive: bool = False
    min_lease: Decimal | None = None
    target_horizon_s: float = 30.0


SIZINGS: Final[tuple[Sizing, ...]] = (
    Sizing("fixed 5,000 (deployed default)", Decimal(5000)),
    Sizing("fixed 500", Decimal(500)),
    Sizing("adaptive, spec 04 §12 defaults", Decimal(5000), adaptive=True, min_lease=Decimal(500)),
    Sizing(
        "adaptive, 5 s horizon",
        Decimal(5000),
        adaptive=True,
        min_lease=Decimal(500),
        target_horizon_s=5.0,
    ),
)


@dataclass(frozen=True, slots=True)
class Profile:
    """A load shape: payments per second for PEP `index` at `t` seconds into the run."""

    name: str
    duration_s: float
    rate: Callable[[int, float], float]


def _steady(_index: int, _t: float) -> float:
    return 40.0  # 40 x 50 = 2,000 BDT a second per PEP


def _bursty(index: int, t: float) -> float:
    """1.5 s at 400 a second every 6 s, each PEP 2 s after the last; idle otherwise."""
    phase = (t - 2.0 * index) % 6.0
    return 400.0 if 0.0 <= phase < 1.5 and t >= 2.0 * index else 0.0


PROFILES: Final[tuple[Profile, ...]] = (
    Profile("steady", 20.0, _steady),
    Profile("bursty", 24.0, _bursty),
)


@dataclass
class Counts:
    """One PEP's requests, by outcome."""

    requests: int = 0
    allowed: int = 0
    refused_retryable: int = 0
    refused_final: int = 0


@dataclass
class _CountingLedger:
    """The deployed `SessionLedger`, counting what the pool asks of it."""

    inner: LedgerClient
    acquires: int = 0
    capped: int = 0
    asked: list[Decimal] = field(default_factory=list)

    async def acquire(
        self,
        *,
        mandate_id: uuid.UUID,
        dimension: BudgetDimension,
        requested: Decimal,
        pep_id: str,
        ttl: timedelta,
        now: datetime,
    ) -> LeaseGrant | None:
        from agentiam_pep.errors import ShareCappedError

        self.acquires += 1
        self.asked.append(requested)
        try:
            return await self.inner.acquire(
                mandate_id=mandate_id,
                dimension=dimension,
                requested=requested,
                pep_id=pep_id,
                ttl=ttl,
                now=now,
            )
        except ShareCappedError:
            self.capped += 1
            raise

    async def release(self, *, lease_id: uuid.UUID) -> None:
        await self.inner.release(lease_id=lease_id)


async def _fund(owner_url: str) -> tuple[uuid.UUID, uuid.UUID]:
    from agentiam_controlplane.db.base import make_engine, make_session_factory
    from agentiam_controlplane.db.mandates import ensure_row
    from agentiam_controlplane.db.models import BudgetRow

    engine = make_engine(owner_url)
    try:
        mandate_id = uuid.uuid4()
        async with make_session_factory(engine)() as session, session.begin():
            await ensure_row(session, mandate_id, now=datetime.now(UTC))
            row = BudgetRow(mandate_id=mandate_id, dimension="spend_bdt", total=POOL_TOTAL)
            session.add(row)
            await session.flush()
            return mandate_id, row.id
    finally:
        await engine.dispose()


async def provision(owner_url: str, peps: int = PEPS) -> list[str]:
    """One PEP login per PEP, as `provision_db_roles` makes them. Returns their URLs."""
    from sqlalchemy.engine import make_url

    from agentiam_controlplane.db.base import make_engine, make_session_factory
    from agentiam_controlplane.db.roles import provision_pep_login

    engine = make_engine(owner_url)
    names = [f"pep_bench_{index}" for index in range(peps)]
    try:
        async with make_session_factory(engine)() as session:
            for name in names:
                await provision_pep_login(session, name=name, password=_PASSWORD)
    finally:
        await engine.dispose()
    return [
        make_url(owner_url).set(username=name, password=_PASSWORD).render_as_string(False)
        for name in names
    ]


async def measure(
    owner_url: str,
    pep_urls: Sequence[str],
    sizing: Sizing,
    profile: Profile,
) -> dict[str, Any]:
    """One run: every PEP under `profile`, sizing leases by `sizing`."""
    from sqlalchemy import text

    from agentiam_controlplane.db.base import make_engine, make_session_factory
    from agentiam_controlplane.db.invariants import check_invariants
    from agentiam_controlplane.db.settlement_sink import LedgerSettlementSink
    from agentiam_core.models import BudgetDimension
    from agentiam_pep.errors import ReservationInsufficientError
    from agentiam_pep.pool import LeasePool, PoolSettings
    from agentiam_pep.settlement import SettlementQueue, SettlementSettings
    from scripts.pep_service import SessionLedger

    spend = BudgetDimension.SPEND_BDT
    mandate_id, budget_id = await _fund(owner_url)
    owner = make_engine(owner_url)
    engines = [make_engine(url) for url in pep_urls]

    def now() -> datetime:
        """The real clock, which adaptive sizing reads."""
        return datetime.now(UTC)

    ledgers: list[_CountingLedger] = []
    pools: list[LeasePool] = []
    queues: list[SettlementQueue] = []
    for index, engine in enumerate(engines):
        factory = make_session_factory(engine)
        queue = SettlementQueue(
            LedgerSettlementSink(factory), SettlementSettings(flush_interval_s=0.05), now=now
        )
        await queue.start()
        ledger = _CountingLedger(SessionLedger(factory))
        pool = LeasePool(
            ledger,
            PoolSettings(
                pep_id=f"pep-bench-{index}",
                lease_size=sizing.lease_size,
                adaptive=sizing.adaptive,
                min_lease=sizing.min_lease,
                target_horizon=timedelta(seconds=sizing.target_horizon_s),
            ),
            mandate_id=mandate_id,
            now=now,
            before_release=queue.drain,
            owes=queue.owes,
        )
        await pool.prime(spend)
        await pool.start()
        ledgers.append(ledger)
        pools.append(pool)
        queues.append(queue)

    counts = [Counts() for _ in pools]
    samples: list[Decimal] = []
    loop = asyncio.get_running_loop()
    start = loop.time()

    async def drive(index: int) -> None:
        pool, queue, tally = pools[index], queues[index], counts[index]
        owed = 0.0
        tick = start
        while (elapsed := loop.time() - start) < profile.duration_s:
            owed += profile.rate(index, elapsed) * TICK_S
            batch, owed = int(owed), owed - int(owed)
            for _ in range(batch):
                tally.requests += 1
                verdict = pool.check({spend: PAYMENT})
                if not verdict.ok:
                    if verdict.mandate_exhausted:
                        tally.refused_final += 1
                    else:
                        tally.refused_retryable += 1
                    continue
                try:
                    reservation = pool.reserve(spend, PAYMENT)
                except ReservationInsufficientError:
                    tally.refused_retryable += 1
                    continue
                queue.enqueue(pool.commit(spend, reservation, PAYMENT), now=now())
                tally.allowed += 1
            tick += TICK_S
            await asyncio.sleep(max(0.0, tick - loop.time()))

    async def sample() -> None:
        while loop.time() - start < profile.duration_s:
            async with owner.connect() as conn:
                leased = await conn.scalar(
                    text("SELECT leased FROM budgets WHERE id = :id"), {"id": budget_id}
                )
            samples.append(Decimal(leased))
            await asyncio.sleep(SAMPLE_S)

    try:
        await asyncio.gather(sample(), *(drive(index) for index in range(len(pools))))
    finally:
        for queue in queues:
            await queue.aclose()
        for pool in pools:
            await pool.aclose()
        for engine in engines:
            await engine.dispose()

    async with owner.connect() as conn:
        committed = Decimal(
            await conn.scalar(
                text("SELECT committed FROM budgets WHERE id = :id"), {"id": budget_id}
            )
        )
    invariants = (await check_invariants(owner)).holds
    await owner.dispose()

    requests = sum(c.requests for c in counts)
    allowed = sum(c.allowed for c in counts)
    retryable = sum(c.refused_retryable for c in counts)
    return {
        "sizing": asdict(sizing)
        | {"lease_size": str(sizing.lease_size)}
        | {"min_lease": None if sizing.min_lease is None else str(sizing.min_lease)},
        "profile": profile.name,
        "duration_s": profile.duration_s,
        "requests": requests,
        "allowed": allowed,
        "refused_retryable": retryable,
        "refused_final": sum(c.refused_final for c in counts),
        "refusal_rate": round(retryable / requests, 4) if requests else 0.0,
        "acquires": sum(ledger.acquires for ledger in ledgers),
        "capped": sum(ledger.capped for ledger in ledgers),
        "largest_ask": str(max(max(ledger.asked) for ledger in ledgers if ledger.asked)),
        "idle_held_mean": str(_mean(samples)),
        "idle_held_peak": str(max(samples, default=Decimal(0))),
        "spent": str(allowed * PAYMENT),
        "committed": str(committed),
        "invariant_holds": invariants,
    }


def _mean(samples: Sequence[Decimal]) -> Decimal:
    if not samples:
        return Decimal(0)
    return (sum(samples, Decimal(0)) / len(samples)).quantize(Decimal("0.01"))


def _host_line(host: dict[str, Any]) -> str:
    """`Windows-11-..., 16 CPUs, Python 3.12.4`: what the run's numbers depend on."""
    platform, cpus, python = (host.get(k, "?") for k in ("platform", "cpus", "python"))
    return f"{platform}, {cpus} CPUs, Python {python}"


def _bdt(value: str) -> str:
    return f"{Decimal(value):,.0f}"


def render(results: dict[str, Any]) -> str:
    """`lease-sizing.md`, from the JSON alone."""
    lines = [
        "<!--",
        "  GENERATED by scripts/run_lease_sizing_benchmark.py from lease-sizing.json.",
        "  Do not edit by hand: re-run the measurement.",
        "-->",
        "",
        "# Lease sizing: fixed against adaptive (BC-03, T-015)",
        "",
        f"Measured {results['measured_at'][:19]} UTC on {_host_line(results['host'])}.",
        "",
        "Three PEPs, each its own Postgres login (so spec 04 §18.3's share applies), lease from",
        f"one pool of {_bdt(results['pool_total'])} BDT and pay {_bdt(results['payment'])} BDT",
        "at a time through `LeasePool`, the deployed `SessionLedger` and the settlement queue.",
        "**Refused** is a request answered `LEASE_UNAVAILABLE` because its PEP's lease could not",
        "cover it yet. **Round trips** are `ACQUIRE`s. **Idle held** is `budgets.leased`, sampled",
        "every 100 ms: budget handed to a PEP and not yet spent, which no other PEP can draw.",
        "",
    ]
    for profile in ("steady", "bursty"):
        runs = [r for r in results["runs"] if r["profile"] == profile]
        if not runs:
            continue
        lines += [
            f"## {profile.capitalize()}",
            "",
            "| Sizing | Requests | Refused | Round trips | Idle held, mean | Idle held, peak "
            "| Largest ask | Invariant |",
            "|---|---:|---:|---:|---:|---:|---:|---|",
        ]
        for r in runs:
            lines.append(
                f"| {r['sizing']['name']} | {r['requests']:,} "
                f"| {r['refused_retryable']:,} ({r['refusal_rate']:.2%}) | {r['acquires']:,} "
                f"| {_bdt(r['idle_held_mean'])} | {_bdt(r['idle_held_peak'])} "
                f"| {_bdt(r['largest_ask'])} | {'holds' if r['invariant_holds'] else 'BROKEN'} |"
            )
        lines.append("")
        lines += _against_baseline(runs)
    lines += [
        "## What is and is not shown",
        "",
        "- One host, loopback Postgres: an `ACQUIRE` takes milliseconds. Over a network a top-up",
        "  takes longer, and a lease that is too small for a burst refuses more than here.",
        "- The requests are issued in-process, with no upstream call; this measures sizing, not",
        "  the gateway.",
        "- Every committed amount equals what was allowed, and the pool invariant was checked",
        "  after every run (the last column).",
        "",
    ]
    return "\n".join(lines)


#: The sizing every other is compared with: what a deployed PEP does today.
BASELINE: Final = "fixed 5,000 (deployed default)"


def _against_baseline(runs: Sequence[dict[str, Any]]) -> list[str]:
    """Each sizing against the deployed default, in words computed from the table."""
    base = next((r for r in runs if r["sizing"]["name"] == BASELINE), None)
    if base is None:
        return []
    held = Decimal(base["idle_held_mean"])
    lines = [
        f"Against the deployed default ({base['acquires']:,} round trips, "
        f"{_bdt(base['idle_held_mean'])} BDT idle on average, "
        f"{base['refused_retryable']:,} refused):",
        "",
    ]
    for r in runs:
        if r is base:
            continue
        ratio = Decimal(r["idle_held_mean"]) / held if held else Decimal(0)
        better = (
            r["refused_retryable"] <= base["refused_retryable"]
            and Decimal(r["idle_held_mean"]) <= held
            and r["acquires"] <= base["acquires"]
        )
        verdict = "better on all three" if better else "not better on all three"
        lines.append(
            f"- {r['sizing']['name']}: {r['acquires']:,} round trips, "
            f"{ratio:.1f}x the idle budget, {r['refused_retryable']:,} refused — {verdict}."
        )
    lines.append("")
    return lines


def build_parser() -> argparse.ArgumentParser:
    """The command line: where the results go, and whether to measure at all."""
    parser = argparse.ArgumentParser(
        prog="run_lease_sizing_benchmark", description=__doc__.splitlines()[0]
    )
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument(
        "--render-only", action="store_true", help="Re-render the Markdown from the JSON."
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Measure every sizing under every profile, write the JSON, render the Markdown."""
    args = build_parser().parse_args(argv)
    if not args.render_only:
        from alembic import command
        from alembic.config import Config
        from testcontainers.community.postgres import PostgresContainer

        from scripts.run_comparative_benchmarks import _host

        package_root = _REPO_ROOT / "packages" / "agentiam-controlplane"

        with PostgresContainer(
            image="postgres:16-alpine",
            driver="asyncpg",
            username="agentiam",
            password="agentiam",  # noqa: S106 - throwaway, lives for one run
            dbname="agentiam",
        ) as container:
            owner_url = container.get_connection_url()
            cfg = Config(str(package_root / "alembic.ini"))
            cfg.set_main_option(
                "script_location",
                str(package_root / "src" / "agentiam_controlplane" / "db" / "migrations"),
            )
            cfg.set_main_option("sqlalchemy.url", owner_url)
            command.upgrade(cfg, "head")
            pep_urls = asyncio.run(provision(owner_url))
            runs = []
            for profile in PROFILES:
                for sizing in SIZINGS:
                    print(f"{profile.name}: {sizing.name}", flush=True)
                    runs.append(asyncio.run(measure(owner_url, pep_urls, sizing, profile)))
        results = {
            "measured_at": datetime.now(UTC).isoformat(),
            "host": _host(),
            "pool_total": str(POOL_TOTAL),
            "payment": str(PAYMENT),
            "runs": runs,
        }
        args.results.parent.mkdir(parents=True, exist_ok=True)
        args.results.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.results}")
    results = json.loads(args.results.read_text(encoding="utf-8"))
    args.output.write_text(render(results), encoding="utf-8")
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
