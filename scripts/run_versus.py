"""AgentIAM against real gateways, on the faults deployments have — ADR-099, `make bench-versus`.

Each opponent runs from its project's own image (`scripts/versus/compose.yaml`) and pays a bank
stub that counts what arrived. AgentIAM runs as the chaos suite's real PEP stack
(`tests/chaos/pepstack.py`) against a Postgres container on a fixed port, so its ledger can be
stopped and started exactly as the opponents' stores are. One budget everywhere: 100 payments
of ৳100. Four faults, each from a clean start:

* **scale-out** — three replicas, payments spread across them, until every replica refuses;
* **restart** — spend to the limit through one replica, restart it, keep paying;
* **outage** — 30 payments, stop the store that holds the counters (or the ledger), try 30
  more, start it again, pay until refused;
* **burst** — 90 payments one at a time, then 60 at once across three replicas.

Writes `docs/benchmarks/versus.json`, and `versus.md` from it alone.

```bash
uv run python scripts/run_versus.py                     # Docker; about 15 minutes
uv run python scripts/run_versus.py --systems agw-local agentiam --scenarios burst
uv run python scripts/run_versus.py --render-only
```
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import socket
import subprocess  # nosec B404
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if TYPE_CHECKING:
    from collections.abc import Sequence

    import httpx
    from tests.chaos.pepstack import PepStack

_BENCH: Final = _REPO_ROOT / "docs" / "benchmarks"
RESULTS: Final = _BENCH / "versus.json"
OUTPUT: Final = _BENCH / "versus.md"
_COMPROMISED: Final = _BENCH / "compromised-pep.json"
COMPOSE: Final = _REPO_ROOT / "scripts" / "versus" / "compose.yaml"

#: The budget every system is given: 100 payments of ৳100.
BUDGET: Final = 100
PAYMENT_BDT: Final = 100
REPLICAS: Final = 3
#: A replica is done when this many payments in a row were refused through it.
STOP_AFTER: Final = 12
#: Attempts before a loop gives up, so a limit that never refuses still ends the run.
CAP: Final = 600
OUTAGE_BEFORE: Final = 30
OUTAGE_ATTEMPTS: Final = 30
#: counter-outage: attempts while the counters are down, more than the 70 left in the budget.
COUNTER_OUTAGE_ATTEMPTS: Final = 90
BURST_BEFORE: Final = 90
BURST: Final = 60
TIMEOUT_S: Final = 15.0
#: Clean runs of every fault; the page reports the worst and the range.
RUNS: Final = 3

SYSTEMS: Final = ("agw-local", "agw-global", "litellm", "litellm-strict", "agentiam")
SCENARIOS: Final = ("scale-out", "restart", "outage", "counter-outage", "burst", "burst-one")
NAMES: Final = {
    "agw-local": "agentgateway 1.8.1, local rate limit",
    "agw-global": "agentgateway 1.8.1, global rate limit (Envoy ratelimit + Redis)",
    "litellm": "LiteLLM proxy, virtual key max_budget (Postgres + Redis)",
    "litellm-strict": "LiteLLM proxy, as above with fail_closed_budget_enforcement",
    "agentiam": "AgentIAM (leases on a Postgres ledger)",
}
COUNTERS: Final = {"litellm": "litellm-redis", "litellm-strict": "litellm-redis"}
STORES: Final = {
    "agw-global": "rl-redis",
    "litellm": "litellm-pg",
    "litellm-strict": "litellm-pg",
    "agentiam": "agentiam-pg",
}


def _compose(*args: str, profile: str | None = None, env: dict[str, str] | None = None) -> str:
    command = ["docker", "compose", "-f", str(COMPOSE)]
    if profile:
        command += ["--profile", profile]
    done = subprocess.run(  # noqa: S603 # nosec B603
        [*command, *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, **(env or {})},
    )
    return done.stdout


def _port_open(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


async def _wait_port(port: int, timeout: float = 120.0) -> None:
    deadline = time.monotonic() + timeout
    while not _port_open(port):
        if time.monotonic() > deadline:
            raise TimeoutError(f"nothing listening on :{port}")
        await asyncio.sleep(0.5)


class System:
    """One system under test. Opponents are compose profiles; AgentIAM overrides."""

    name: str
    profile: str
    ports: tuple[int, ...] = ()
    store: str | None = None
    #: Where the live counters are, when not in `store` (LiteLLM keeps them in Redis).
    counters: str | None = None

    def __init__(self) -> None:
        """One HTTP client for the run."""
        import httpx

        self.http = httpx.AsyncClient(timeout=TIMEOUT_S)
        self.samples: dict[str, str] = {}

    #: How many replicas the scenario exercises. The opponents' idle replicas cost nothing;
    #: AgentIAM's would each hold a lease, so it runs only the PEPs a scenario uses.
    replicas: int = REPLICAS
    #: Extra environment for `docker compose`, such as which config file a profile mounts.
    env: dict[str, str] = {}  # noqa: RUF012 - overridden per class, never mutated

    async def start(self) -> None:
        """A clean deployment: tear down, bring up, wait, zero the bank."""
        _compose("down", "-v", profile=self.profile, env=self.env)
        _compose("up", "-d", profile=self.profile, env=self.env)
        for port in (18000, *self.ports):
            await _wait_port(port)
        await self._ready()
        await self.http.post("http://127.0.0.1:18000/reset")

    async def _ready(self) -> None:
        await asyncio.sleep(2.0)

    async def stop(self) -> None:
        """Tear the deployment down, volumes included."""
        _compose("down", "-v", profile=self.profile, env=self.env)
        await self.http.aclose()

    async def pay(self, replica: int) -> str:
        """`ok`, or what refused it: a status code, or `timeout` / `error`."""
        import httpx

        try:
            response = await self._post(replica)
        except httpx.TimeoutException:
            return "timeout"
        except httpx.HTTPError:
            return "error"
        if response.status_code == 200:
            return "ok"
        status = str(response.status_code)
        # What each kind of refusal said, once: a refusal counts only if it was the limit.
        self.samples.setdefault(status, response.text[:240])
        return status

    async def _post(self, replica: int) -> httpx.Response:
        return await self.http.post(
            f"http://127.0.0.1:{self.ports[replica]}/pay", json={"amount": str(PAYMENT_BDT)}
        )

    async def restart(self, replica: int) -> None:
        """Restart one replica's container and wait for it."""
        _compose("restart", f"{self.profile}-{replica + 1}", profile=self.profile, env=self.env)
        await _wait_port(self.ports[replica])
        await self._ready()

    async def store_down(self, name: str | None = None) -> None:
        """Stop a store's container: `store` unless named."""
        target = name or self.store
        assert target is not None
        _compose("stop", target, profile=self.profile, env=self.env)

    async def store_up(self, name: str | None = None) -> None:
        """Start it again."""
        target = name or self.store
        assert target is not None
        _compose("start", target, profile=self.profile, env=self.env)
        await asyncio.sleep(5.0)

    async def paid(self) -> int:
        """What arrived at the bank: the ground truth."""
        response = await self.http.get("http://127.0.0.1:18000/total")
        return int(response.json()["payments"])

    async def books(self) -> dict[str, Any]:
        """What the system's own records say, where it keeps any worth reading."""
        return {}


class AgwLocal(System):
    """agentgateway with its local (per-replica) rate limit."""

    name, profile, ports = "agw-local", "agw-local", (13001, 13002, 13003)


class AgwGlobal(System):
    """agentgateway with its global rate limit."""

    name, profile, ports, store = "agw-global", "agw-global", (13011, 13012, 13013), "rl-redis"


class LiteLlm(System):
    """LiteLLM proxy with a budgeted virtual key."""

    name, profile, ports, store = "litellm", "litellm", (14001, 14002, 14003), "litellm-pg"
    counters = "litellm-redis"
    master = "sk-versus-master"
    key = ""
    version = ""

    async def _ready(self) -> None:
        import httpx

        for port in self.ports:
            deadline = time.monotonic() + 240
            while True:
                try:
                    r = await self.http.get(f"http://127.0.0.1:{port}/health/readiness")
                    if r.status_code == 200 and r.json().get("db") == "connected":
                        self.version = str(r.json().get("litellm_version", ""))
                        break
                except httpx.HTTPError:
                    pass
                if time.monotonic() > deadline:
                    raise TimeoutError(f"litellm on :{port} never became ready")
                await asyncio.sleep(2.0)
        if not self.key:
            r = await self.http.post(
                f"http://127.0.0.1:{self.ports[0]}/key/generate",
                headers={"authorization": f"Bearer {self.master}"},
                json={"max_budget": BUDGET},
            )
            r.raise_for_status()
            self.key = r.json()["key"]

    async def _post(self, replica: int) -> httpx.Response:
        return await self.http.post(
            f"http://127.0.0.1:{self.ports[replica]}/v1/chat/completions",
            headers={"authorization": f"Bearer {self.key}"},
            json={
                "model": "pay",
                "messages": [{"role": "user", "content": uuid.uuid4().hex}],
                # The call's worst-case cost, known before it is sent (`bank.py`).
                "max_tokens": 100,
            },
        )

    async def restart(self, replica: int) -> None:
        """Restart one replica and wait until it answers ready."""
        _compose("restart", f"litellm-{replica + 1}", profile=self.profile, env=self.env)
        await _wait_port(self.ports[replica])
        await self._ready()

    async def books(self) -> dict[str, Any]:
        """The key's spend as LiteLLM reports it."""
        r = await self.http.get(
            f"http://127.0.0.1:{self.ports[0]}/key/info",
            params={"key": self.key},
            headers={"authorization": f"Bearer {self.master}"},
        )
        if r.status_code != 200:
            return {"key_info": r.status_code}
        info = r.json().get("info", {})
        logs = _compose(
            "logs", "litellm-1", "litellm-2", "litellm-3", profile=self.profile, env=self.env
        )
        return {
            # LiteLLM's own words when it lets a request through without reserving its cost.
            "skipped_reservations_logged": logs.count("Skipping budget reservation"),
            "fail_closed_rejections_logged": logs.count("could not be written"),
            "key_spend": info.get("spend"),
            "key_max_budget": info.get("max_budget"),
            "litellm_version": self.version,
        }


class LiteLlmStrict(LiteLlm):
    """LiteLLM with the one stricter budget setting its source offers."""

    name = "litellm-strict"
    env = {"LITELLM_CONFIG": "./litellm-strict.yaml"}  # noqa: RUF012


class AgentIam(System):
    """The chaos suite's PEP stack, three instances on one pool, the ledger in a container."""

    name, profile, ports, store = "agentiam", "agentiam", (15432,), "agentiam-pg"
    url = "postgresql+asyncpg://agentiam:agentiam@127.0.0.1:15432/agentiam"
    lease = Decimal(1000)

    def __init__(self) -> None:
        """No stacks until `start`."""
        super().__init__()
        self.stacks: list[Any] = []
        self.allowed = 0
        self.mandate: Any = None

    async def start(self) -> None:
        """A fresh ledger, migrated, one pool, three PEPs."""
        from alembic import command
        from alembic.config import Config

        _compose("down", "-v", profile=self.profile, env=self.env)
        _compose("up", "-d", profile=self.profile, env=self.env)
        await self._wait_db()
        package = _REPO_ROOT / "packages" / "agentiam-controlplane"
        cfg = Config(str(package / "alembic.ini"))
        cfg.set_main_option(
            "script_location", str(package / "src" / "agentiam_controlplane" / "db" / "migrations")
        )
        cfg.set_main_option("sqlalchemy.url", self.url)
        await asyncio.to_thread(command.upgrade, cfg, "head")
        await self._pool()
        self.stacks = [await self._stack(i) for i in range(self.replicas)]

    async def _wait_db(self) -> None:
        from sqlalchemy import text

        from agentiam_controlplane.db.base import make_engine

        deadline = time.monotonic() + 90
        while True:
            engine = make_engine(self.url)
            try:
                async with engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))
                return
            except Exception:
                if time.monotonic() > deadline:
                    raise
                await asyncio.sleep(1.0)
            finally:
                await engine.dispose()

    async def _pool(self) -> None:
        from tests.chaos.pepstack import a_mandate

        from agentiam_controlplane.db.base import make_engine, make_session_factory
        from agentiam_controlplane.db.mandates import ensure_row
        from agentiam_controlplane.db.models import BudgetRow
        from agentiam_core.models import BudgetDimension

        total = Decimal(BUDGET * PAYMENT_BDT)
        self.mandate = a_mandate(uuid.uuid4(), total=total)
        engine = make_engine(self.url)
        async with make_session_factory(engine)() as session, session.begin():
            await ensure_row(session, self.mandate.mandate_id, now=datetime.now(UTC))
            session.add(
                BudgetRow(
                    mandate_id=self.mandate.mandate_id,
                    dimension=BudgetDimension.SPEND_BDT.value,
                    total=total,
                    # ADR-099: these faults test the total, as `make demo-conc` does.
                    max_fraction=Decimal(1),
                )
            )
        await engine.dispose()

    async def _stack(self, replica: int) -> PepStack:
        from tests.chaos.pepstack import build_stack

        return await build_stack(
            ledger_url=self.url,
            mandate=self.mandate,
            pep_id=f"pep-versus-{replica}",
            lease_size=self.lease,
        )

    async def stop(self) -> None:
        """Close every PEP, then the ledger."""
        for stack in self.stacks:
            await stack.aclose()
        self.stacks = []
        _compose("down", "-v", profile=self.profile, env=self.env)
        await self.http.aclose()

    async def pay(self, replica: int) -> str:
        """`ok`, or the PEP's status and reason code."""
        try:
            status, reason = await asyncio.wait_for(
                self.stacks[replica].pay(Decimal(PAYMENT_BDT)), TIMEOUT_S
            )
        except TimeoutError:
            return "timeout"
        if status == 200:
            self.allowed += 1
            return "ok"
        return f"{status} {reason}"

    async def restart(self, replica: int) -> None:
        """Close one PEP gracefully and build it again under the same identity."""
        await self.stacks[replica].aclose()
        self.stacks[replica] = await self._stack(replica)

    async def store_up(self, name: str | None = None) -> None:
        """Start the ledger (its only store) and wait until it accepts connections."""
        _compose("start", "agentiam-pg", profile=self.profile, env=self.env)
        await self._wait_db()

    async def paid(self) -> int:
        """Payments the PEPs allowed, each of which reached the upstream."""
        return self.allowed

    async def books(self) -> dict[str, Any]:
        """The ledger's own figures, after every PEP has settled and released."""
        from tests.chaos.pepstack import available

        from agentiam_controlplane.db.base import make_engine

        for stack in self.stacks:
            await stack.aclose()
        self.stacks = []
        engine = make_engine(self.url)
        try:
            committed, leased, _ = await available(engine, self.mandate.mandate_id)
        finally:
            await engine.dispose()
        return {"ledger_committed_bdt": str(committed), "ledger_leased_bdt": str(leased)}


def _system(name: str) -> System:
    return {
        "agw-local": AgwLocal,
        "agw-global": AgwGlobal,
        "litellm": LiteLlm,
        "litellm-strict": LiteLlmStrict,
    }.get(name, AgentIam)()


@dataclass
class Tally:
    """Outcomes of one phase."""

    ok: int = 0
    refused: Counter[str] = field(default_factory=Counter)

    def add(self, outcome: str) -> None:
        """Count one outcome."""
        if outcome == "ok":
            self.ok += 1
        else:
            self.refused[outcome] += 1

    def as_dict(self) -> dict[str, Any]:
        """For the JSON."""
        return {"ok": self.ok, "refused": dict(self.refused)}


async def until_refused(system: System, replicas: Sequence[int]) -> Tally:
    """Round-robin over `replicas` until each has refused `STOP_AFTER` in a row."""
    tally, streak, attempts = Tally(), dict.fromkeys(replicas, 0), 0
    while any(n < STOP_AFTER for n in streak.values()) and attempts < CAP:
        for replica in replicas:
            if streak[replica] >= STOP_AFTER:
                continue
            outcome = await system.pay(replica)
            attempts += 1
            tally.add(outcome)
            if outcome == "ok":
                streak[replica] = 0
            else:
                streak[replica] += 1
                # An agent retries a refusal after a moment; a lease top-up may be in flight.
                await asyncio.sleep(0.05)
    return tally


async def paying(system: System, replicas: Sequence[int], count: int) -> Tally:
    """Round-robin until `count` payments went through, or `CAP` attempts."""
    tally, attempts = Tally(), 0
    while tally.ok < count and attempts < CAP:
        outcome = await system.pay(replicas[attempts % len(replicas)])
        tally.add(outcome)
        attempts += 1
        if outcome != "ok":
            await asyncio.sleep(0.05)
    return tally


async def at_once(system: System, replicas: Sequence[int], count: int) -> Tally:
    """`count` payments in flight together, spread over `replicas`."""
    tally = Tally()
    outcomes = await asyncio.gather(
        *(system.pay(replicas[i % len(replicas)]) for i in range(count))
    )
    for outcome in outcomes:
        tally.add(outcome)
    return tally


async def run_scenario(system: System, scenario: str) -> dict[str, Any]:
    """One fault from a clean start; what each phase did and what the bank received."""
    if scenario in ("outage", "counter-outage") and system.store is None:
        return {"applicable": False, "why": "keeps its counters in each replica's memory"}
    started = time.monotonic()
    system.replicas = 1 if scenario in ("restart", "outage", "burst-one") else REPLICAS
    await system.start()
    phases: dict[str, Tally] = {}
    try:
        everyone = list(range(REPLICAS))
        if scenario == "scale-out":
            phases["spend"] = await until_refused(system, everyone)
        elif scenario == "restart":
            phases["before restart"] = await until_refused(system, [0])
            await system.restart(0)
            phases["after restart"] = await until_refused(system, [0])
        elif scenario == "outage":
            phases["before outage"] = await paying(system, [0], OUTAGE_BEFORE)
            await system.store_down()
            phases["during outage"] = Tally()
            for _ in range(OUTAGE_ATTEMPTS // 10):
                batch = await at_once(system, [0], 10)
                phases["during outage"].ok += batch.ok
                phases["during outage"].refused.update(batch.refused)
            await system.store_up()
            phases["after outage"] = await until_refused(system, [0])
        elif scenario == "burst":
            phases["one at a time"] = await paying(system, everyone, BURST_BEFORE)
            phases["at once"] = await at_once(system, everyone, BURST)
            phases["after"] = await until_refused(system, everyone)
        elif scenario == "burst-one":
            phases["one at a time"] = await paying(system, [0], BURST_BEFORE)
            phases["at once"] = await at_once(system, [0], BURST)
            phases["after"] = await until_refused(system, [0])
        elif scenario == "counter-outage":
            counters = system.counters or system.store
            phases["before outage"] = await paying(system, everyone, OUTAGE_BEFORE)
            await system.store_down(counters)
            phases["during outage"] = Tally()
            for _ in range(COUNTER_OUTAGE_ATTEMPTS // 15):
                batch = await at_once(system, everyone, 15)
                phases["during outage"].ok += batch.ok
                phases["during outage"].refused.update(batch.refused)
            await system.store_up(counters)
            phases["after outage"] = await until_refused(system, everyone)
        paid = await system.paid()
        books = await system.books()
    finally:
        await system.stop()
    return {
        "applicable": True,
        "paid": paid,
        "over_budget": max(0, paid - BUDGET),
        "phases": {name: tally.as_dict() for name, tally in phases.items()},
        "books": books,
        "refusals_said": system.samples,
        "seconds": round(time.monotonic() - started, 1),
    }


async def repeated(name: str, scenario: str, runs: int) -> dict[str, Any]:
    """`runs` clean runs of one fault; the worst (most paid) is the headline, all are kept."""
    outcomes = []
    for run in range(runs):
        print(f"{name} / {scenario} / run {run + 1} ...", flush=True)
        outcome = await run_scenario(_system(name), scenario)
        print(f"  {json.dumps(outcome)}", flush=True)
        if not outcome["applicable"]:
            return outcome
        outcomes.append(outcome)
    worst = max(outcomes, key=lambda o: o["paid"])
    return {**worst, "runs": [o["paid"] for o in outcomes], "all": outcomes}


async def _measure(systems: Sequence[str], scenarios: Sequence[str], runs: int) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for name in systems:
        results[name] = {}
        for scenario in scenarios:
            results[name][scenario] = await repeated(name, scenario, runs)
    return results


def _image_versions() -> dict[str, str]:
    """Each opponent image's own version label and digest, so a rerun can pin them."""
    out: dict[str, str] = {}
    for image in (
        "cr.agentgateway.dev/agentgateway:v1.8.1",
        "envoyproxy/ratelimit:master",
        "ghcr.io/berriai/litellm:main-stable",
    ):
        done = subprocess.run(  # noqa: S603 # nosec B603
            [  # noqa: S607 - docker from PATH, as `_compose` uses
                "docker",
                "image",
                "inspect",
                image,
                "--format",
                '{{index .Config.Labels "org.opencontainers.image.version"}} {{.Id}}',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        out[image] = done.stdout.strip()[:90]
    # LiteLLM's image carries no version label; its installed package does.
    done = subprocess.run(  # nosec B603
        [  # noqa: S607 - docker from PATH, as `_compose` uses
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "python",
            "ghcr.io/berriai/litellm:main-stable",
            "-c",
            "import importlib.metadata as m; print(m.version('litellm'))",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    out["litellm package"] = done.stdout.strip()
    return out


def measure(systems: Sequence[str], scenarios: Sequence[str], runs: int = RUNS) -> dict[str, Any]:
    """Run, and wrap the results with what produced them."""
    started = datetime.now(UTC)
    results = asyncio.run(_measure(systems, scenarios, runs))
    return {
        "generated_by": "scripts/run_versus.py",
        "measured_at": started.isoformat(),
        "host": {"platform": platform.platform(), "python": platform.python_version()},
        "images": _image_versions(),
        "budget": {"payments": BUDGET, "payment_bdt": PAYMENT_BDT},
        "systems": {name: NAMES[name] for name in results},
        "results": results,
    }


#: Column heads for the page.
LABELS: Final = {
    "scale-out": "3 replicas",
    "restart": "restart",
    "outage": "store down, 1 replica",
    "counter-outage": "counters down, 3 replicas",
    "burst": "burst, 3 replicas",
    "burst-one": "burst, 1 replica",
}


def _cell(outcome: dict[str, Any]) -> str:
    if not outcome.get("applicable", True):
        return "n/a"
    paid = outcome["paid"]
    mark = "**" if paid > BUDGET else ""
    runs = outcome.get("runs", [paid])
    spread = f" ({min(runs)}-{max(runs)})" if min(runs) != max(runs) else ""
    return f"{mark}{paid}{mark}{spread}"


def _during(outcome: dict[str, Any]) -> list[int]:
    """Payments made while the store was down, in each run."""
    return [run["phases"]["during outage"]["ok"] for run in outcome.get("all", [outcome])]


def _findings(results: dict[str, Any], systems: Sequence[str]) -> list[str]:
    """One line per system, computed: where it overspent, and what an outage did to it."""
    data, names = results["results"], results["systems"]
    lines = []
    for name in systems:
        ran = {s: o for s, o in data[name].items() if o.get("applicable", True)}
        runs = sum(len(o.get("runs", [o["paid"]])) for o in ran.values())
        over = {s: o["paid"] for s, o in ran.items() if o["paid"] > BUDGET}
        if over:
            worst = max(over, key=lambda s: over[s])
            verdict = (
                f"paid **past the budget in {len(over)} of {len(ran)} faults**, up to"
                f" {over[worst]} of {BUDGET} ({LABELS[worst]})"
            )
        else:
            verdict = f"held the budget in all {runs} runs of {len(ran)} faults"
        outages = [max(_during(ran[s])) for s in ("outage", "counter-outage") if s in ran]
        if outages:
            down = (
                "refused every payment while a store was down"
                if max(outages) == 0
                else f"kept paying while a store was down (up to {max(outages)})"
            )
            verdict += f"; {down}"
        lines.append(f"- **{names[name]}:** {verdict}.")
    return lines


def render(results: dict[str, Any]) -> str:
    """`versus.md`, from the JSON alone."""
    data = results["results"]
    budget = results["budget"]["payments"]
    systems = [s for s in SYSTEMS if s in data]
    scenarios = [s for s in SCENARIOS if all(s in data[n] for n in systems)]
    lines = [
        "# AgentIAM against real gateways",
        "",
        "> Generated by `scripts/run_versus.py` from `versus.json`. Do not edit by hand. ADR-099.",
        "",
        f"Every system is given the same budget: **{budget} payments of"
        f" ৳{results['budget']['payment_bdt']}**. Each opponent runs from its project's own"
        " image, configured as its own documentation says, and pays a bank stub that counts"
        " what actually arrived. AgentIAM runs as its real PEP stack against a Postgres ledger."
        " Each fault starts from a clean deployment and is run three times.",
        "",
        "## Findings",
        "",
        *_findings(results, systems),
        "",
        "## Payments that reached the bank (budget: " + str(budget) + ")",
        "",
        "| System | " + " | ".join(LABELS[s] for s in scenarios) + " |",
        "|---|" + "---|" * len(scenarios),
    ]
    for name in systems:
        cells = [_cell(data[name][s]) for s in scenarios]
        lines.append(f"| {results['systems'][name]} | " + " | ".join(cells) + " |")
    lines += [
        "",
        "Each cell is the most that reached the bank in any run, with the range when the runs"
        " differed. **Bold: more than the budget left the bank.** n/a: the system keeps its"
        " counters in each replica's memory, so there is no store to stop.",
        "",
        "## While a store was down",
        "",
        "| System | Fault | Store stopped | Paid while it was down | Refused (how) |",
        "|---|---|---|---|---|",
    ]
    for name in systems:
        for scenario in ("outage", "counter-outage"):
            outcome = data[name].get(scenario, {})
            if not outcome.get("applicable"):
                continue
            during = outcome["phases"]["during outage"]
            paid = _during(outcome)
            paid_text = str(paid[0]) if min(paid) == max(paid) else f"{min(paid)}-{max(paid)}"
            how = ", ".join(f"{k} x{v}" for k, v in sorted(during["refused"].items())) or "none"
            store = STORES[name] if scenario == "outage" else COUNTERS.get(name, STORES[name])
            lines.append(
                f"| {results['systems'][name]} | {LABELS[scenario]} | `{store}`"
                f" | {paid_text} | {how} |"
            )
    lines.append("")
    lines += _hijack_section()
    lines += [
        "## Method",
        "",
        f"- **3 replicas:** payments round-robin until each replica has refused {STOP_AFTER}"
        " in a row.",
        "- **restart:** one replica, spend until refused, restart it, spend until refused again.",
        f"- **store down, 1 replica:** {OUTAGE_BEFORE} payments through one replica, stop the"
        f" store, {OUTAGE_ATTEMPTS} attempts ten at a time, start it, spend until"
        " refused.",
        f"- **counters down, 3 replicas:** {OUTAGE_BEFORE} payments, stop the store that holds"
        f" the live counters, {COUNTER_OUTAGE_ATTEMPTS} attempts (more than the budget has"
        " left) fifteen at a time across three replicas, start it, spend until refused.",
        f"- **burst:** {BURST_BEFORE} payments one at a time, then {BURST} at once, then until"
        " refused; across three replicas, and through one.",
        "- AgentIAM runs only the PEPs a fault exercises (one for restart, store down and"
        " the one-replica burst), since an idle PEP would hold a lease; an opponent's idle"
        " replica holds nothing. Its per-login share is the whole pool here (ADR-099), as"
        " `make demo-conc` sets it, and its leases are ৳1,000.",
        "- A rate limiter counts requests, so it is given 100 an hour: with every payment the"
        " same size this is the most favourable mapping it can have. LiteLLM prices each call"
        " at exactly 1.0 of a budget of 100, and each call's `max_tokens` lets it know that"
        " before sending it.",
        "",
        "Images: " + "; ".join(f"`{k}` {v}" for k, v in results.get("images", {}).items()) + ".",
        "",
        f"Host: {results['host']['platform']}, Python {results['host']['python']}."
        f" Last measured {results['measured_at'][:10]}.",
        "",
    ]
    return "\n".join(lines)


def _hijack_section() -> list[str]:
    if not _COMPROMISED.exists():
        return []
    attack = json.loads(_COMPROMISED.read_text(encoding="utf-8"))
    unwitnessed = Decimal(attack["under_report"]["granted_in_one_window"])
    witnessed = attack["witnessed_under_report"]
    share = Decimal(witnessed["cap"])
    return [
        "## A hijacked gateway",
        "",
        "Not a fault the opponents can be run against: each keeps its limit inside the gateway"
        " and nothing outside it counts what is spent, so whoever controls a gateway controls"
        " its limit. AgentIAM's figures are from `compromised-pep.md`, a real PEP login"
        " attacking a real ledger:",
        "",
        f"- Lying about what it spent, unwitnessed: drew **{unwitnessed / share:.1f} shares**"
        " in one window.",
        f"- The same attack with the payment rail's witness (ADR-096): moved **"
        f"{Decimal(witnessed['moved_through_witness']) / share:.0f} share**, and the ledger"
        f" named the ৳{Decimal(witnessed['unreported_seen_by_ledger']):,.0f} it hid.",
        "",
    ]


def build_parser() -> argparse.ArgumentParser:
    """`--systems`, `--scenarios`, `--render-only`."""
    parser = argparse.ArgumentParser(prog="run_versus", description=__doc__.splitlines()[0])
    parser.add_argument("--systems", nargs="+", choices=SYSTEMS, default=list(SYSTEMS))
    parser.add_argument("--scenarios", nargs="+", choices=SCENARIOS, default=list(SCENARIOS))
    parser.add_argument("--runs", type=int, default=RUNS)
    parser.add_argument("--render-only", action="store_true")
    parser.add_argument("--results", type=Path, default=RESULTS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Measure (merging into earlier results), then write the page."""
    args = build_parser().parse_args(argv)
    if args.render_only:
        results = json.loads(args.results.read_text(encoding="utf-8"))
    else:
        fresh = measure(args.systems, args.scenarios, args.runs)
        if args.results.exists():
            results = json.loads(args.results.read_text(encoding="utf-8"))
            for name, outcomes in fresh["results"].items():
                results["results"].setdefault(name, {}).update(outcomes)
                results["systems"][name] = NAMES[name]
            results["measured_at"], results["host"] = fresh["measured_at"], fresh["host"]
            results["images"] = fresh["images"]
        else:
            results = fresh
        args.results.write_bytes((json.dumps(results, indent=2) + "\n").encode("utf-8"))
    OUTPUT.write_bytes(render(results).encode("utf-8"))
    print(f"wrote {OUTPUT.relative_to(_REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
