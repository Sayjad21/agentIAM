"""The compromised-PEP experiment's model: seven designs, one trace — BC-05, ADR-089.

Each design is its allocation rule and nothing else, over one ledger state in the ledger's own
units (`Decimal`, 4 places). Two quantities are decided by the rule, not by timing, and the
model measures both exactly: **what a compromised PEP takes**, and **which honest requests are
refused**. It also counts ledger round trips on the authorization path and what is refused
while the ledger is unreachable. It has no latency; ADR-089 says what that leaves out.

The designs, all given BC-01's boundary (the rule runs in the database under the PEP's own
login, so no design's PEP can rewrite the ceiling):

* **B1, central check.** One debit per payment against the shared balance.
* **B2, static split.** The pool divided equally among the PEPs at the start, each drawing
  only from its own slice (the demarcation protocol; arXiv:2610.00349's escrow). B2 is given
  *pinning*, which AgentIAM does not have (spec 11 §6).
* **Doorman, fair-share leases.** Every `refresh_s` each PEP states what it wants and the
  server divides what is unspent by max-min fairness (Doorman's `FAIR_SHARE`); a PEP spends
  from its allowance until the next refresh.
* **B3, leases with no share.** AgentIAM's PEP logic (spec 04) on a ledger with
  `max_fraction = 1`, which is BC-01 before BC-03.
* **AgentIAM.** The same, with the BC-03 draw cap (spec 04 §18.3) at a given `max_fraction`.
* **B4, issuer controls.** What a card issuer offers an agent today: a virtual card per PEP,
  limited to `max_fraction` of the pool per rolling window, under one cardholder whose limit is
  the pool. The issuer authorizes every payment, and the payee asks it before serving, so the
  PEP cannot skip the check: unlike B1 to B3, B4 bounds the *money*, not only the books, as
  AgentIAM does when witnessed (spec 14). Nothing is served while the issuer is unreachable.

The attacker plays each design's best strategy (ADR-089): it takes everything the rule lets
its credentials move, at every step from the moment of compromise until it is cut off.

`LeasePep` is the PEP half of B3 and AgentIAM, and is written against `LeaseLedger`, so the
integration test can run the same logic on the real `ledger_acquire` and check the model.
"""

from __future__ import annotations

import heapq
import random
from collections import deque
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    import uuid
    from collections.abc import Sequence

_PLACES: Final = Decimal("0.0001")
ZERO: Final = Decimal(0)

#: Payment sizes and how often each occurs. Every one is below the 5,000 lease, so a refusal
#: is never a single payment too large for any lease.
AMOUNTS: Final = (Decimal(50), Decimal(100), Decimal(250), Decimal(500), Decimal(1000))
AMOUNT_WEIGHTS: Final = (0.30, 0.30, 0.20, 0.15, 0.05)
MEAN_AMOUNT: Final = sum(
    (float(a) * w for a, w in zip(AMOUNTS, AMOUNT_WEIGHTS, strict=True)), start=0.0
)


def trunc(value: Decimal) -> Decimal:
    """Truncate to the ledger's 4 places, as `cap(b)` is (spec 04 §18.3)."""
    return value.quantize(_PLACES, rounding=ROUND_DOWN)


# --------------------------------------------------------------------------- workload


@dataclass(frozen=True, slots=True)
class Payment:
    """One honest request: at second `t`, PEP `pep` is asked to pay `amount`."""

    t: float
    pep: int
    amount: Decimal


@dataclass(frozen=True, slots=True)
class Profile:
    """How demand is spread over the PEPs and the day.

    `demand` is the base load as a fraction of the pool over the whole horizon, split across
    PEPs by `weights`. `burst` adds that fraction of the pool on PEP 0 alone, inside one
    `burst_len_s` from `burst_start_s`.
    """

    name: str
    weights: tuple[float, ...]
    demand: float
    burst: float = 0.0
    burst_start_s: float = 0.0
    burst_len_s: float = 3600.0


def _arrivals(
    rng: random.Random,
    pep: int,
    rate: float,
    start: float,
    end: float,
    amounts: Sequence[Decimal] = AMOUNTS,
) -> list[Payment]:
    """A Poisson stream at `rate` payments per second over `[start, end)`."""
    out: list[Payment] = []
    if rate <= 0:
        return out
    t = start + rng.expovariate(rate)
    while t < end:
        amount = rng.choices(amounts, AMOUNT_WEIGHTS)[0]
        out.append(Payment(t, pep, amount))
        t += rng.expovariate(rate)
    return out


def generate(
    profile: Profile,
    *,
    total: Decimal,
    horizon_s: float,
    seed: int,
    amount_scale: Decimal = Decimal(1),
) -> tuple[Payment, ...]:
    """A seeded trace: the same `seed` gives the same payments, on any host.

    `amount_scale` multiplies every payment's size and divides the arrival rate by the same
    factor, so the demand is unchanged and arrives as more, smaller payments.
    """
    rng = random.Random(seed)  # noqa: S311 - a reproducible trace, not a secret
    amounts = tuple(trunc(a * amount_scale) for a in AMOUNTS)
    mean = MEAN_AMOUNT * float(amount_scale)
    payments: list[Payment] = []
    weight_sum = sum(profile.weights)
    for pep, weight in enumerate(profile.weights):
        share = profile.demand * weight / weight_sum
        rate = float(total) * share / mean / horizon_s
        payments += _arrivals(rng, pep, rate, 0.0, horizon_s, amounts)
    if profile.burst:
        rate = float(total) * profile.burst / mean / profile.burst_len_s
        end = profile.burst_start_s + profile.burst_len_s
        payments += _arrivals(rng, 0, rate, profile.burst_start_s, end, amounts)
    return tuple(sorted(payments, key=lambda p: (p.t, p.pep)))


# --------------------------------------------------------------------------- the lease ledger


@dataclass(slots=True, eq=False)
class Lease:
    """A lease as the ledger holds it. `closed_at` is set by release (spec 04 §18.3)."""

    holder: str
    granted: Decimal
    settled: Decimal = ZERO
    closed_at: float | None = None
    #: The real ledger's lease id, when the integration test drives Postgres.
    ref: uuid.UUID | None = None

    @property
    def outstanding(self) -> Decimal:
        """Granted and not yet settled."""
        return self.granted - self.settled


class LeaseLedger(Protocol):
    """What `LeasePep` and the drain need: spec 04's ACQUIRE, LEDGER_COMMIT and RELEASE."""

    async def acquire(self, holder: str, requested: Decimal, t: float) -> Lease | None:
        """Grant up to `requested`, or `None` when the pool or the share has no room."""
        ...

    async def settle(self, lease: Lease, amount: Decimal, t: float) -> None:
        """Move `amount` of `lease`'s outstanding to committed."""
        ...

    async def release(self, lease: Lease, t: float) -> None:
        """Return `lease`'s outstanding to the pool and close it."""
        ...


class ModelLedger:
    """Spec 04 §18.3 in plain Python: `min(requested, available, cap - draw)`.

    `max_fraction = 1` is B3: a login's draw can never exceed what has left the pool, so
    `cap - draw >= available` and the share never binds.
    """

    def __init__(
        self, total: Decimal, *, max_fraction: Decimal = Decimal(1), window_s: float = 3600.0
    ) -> None:
        """A pool of `total` with one share of `max_fraction` per login."""
        self.total = total
        self.cap = trunc(max_fraction * total)
        self.window_s = window_s
        self.committed = ZERO
        self.leased = ZERO
        self._leases: dict[str, list[Lease]] = {}

    @property
    def available(self) -> Decimal:
        """What the pool can still lease: total less committed and leased."""
        return self.total - self.committed - self.leased

    def draw(self, holder: str, t: float) -> Decimal:
        """Active leases at `granted`, leases closed inside the window at `settled`."""
        since = t - self.window_s
        return sum(
            (
                lease.granted if lease.closed_at is None else lease.settled
                for lease in self._leases.get(holder, ())
                if lease.closed_at is None or lease.closed_at > since
            ),
            start=ZERO,
        )

    async def acquire(self, holder: str, requested: Decimal, t: float) -> Lease | None:
        """ACQUIRE: `min(requested, available, cap - draw)`, or `None`."""
        grant = min(requested, self.available, self.cap - self.draw(holder, t))
        if grant <= 0:
            return None
        lease = Lease(holder, grant)
        self.leased += grant
        self._leases.setdefault(holder, []).append(lease)
        return lease

    async def settle(self, lease: Lease, amount: Decimal, t: float) -> None:
        """LEDGER_COMMIT, clamped to the lease's outstanding (G2)."""
        if lease.closed_at is not None:
            raise ValueError("a settlement on a closed lease is refused (spec 04 §11)")
        amount = min(amount, lease.outstanding)  # G2's clamp
        lease.settled += amount
        self.committed += amount
        self.leased -= amount

    async def release(self, lease: Lease, t: float) -> None:
        """RELEASE: return the outstanding and stamp `closed_at`. Idempotent."""
        if lease.closed_at is not None:
            return
        self.leased -= lease.outstanding
        lease.closed_at = t


@dataclass(slots=True)
class LeasePep:
    """The deployed PEP's lease logic (`agentiam_pep.pool`), without its latency.

    A request the held lease cannot cover tops up first, asking for the larger of
    `lease_size` and the request. A top-up acquires the new lease *before* releasing the old
    one, as the pool does, so for that moment both count towards the login's draw. A capped
    or empty top-up keeps the old lease. After a payment, a lease at or below `low_water` of
    its grant is topped up. A lease is usable until `skew_s` before its `ttl_s` runs out, and
    `renew` replaces one past half its life, as the pool's sweep does every `ttl_s / 4`.
    While the ledger is unreachable the PEP serves from what it holds, until it expires.
    """

    name: str
    ledger: LeaseLedger
    lease_size: Decimal
    low_water: Decimal = Decimal("0.25")
    ttl_s: float = 60.0
    skew_s: float = 5.0
    lease: Lease | None = None
    remaining: Decimal = ZERO
    expires_at: float = 0.0
    trips: int = 0
    #: Leases granted: a witness claims each at most once (spec 14 §5), so this bounds its calls.
    leases: int = 0

    def usable(self, t: float) -> bool:
        """Whether the held lease may still be spent from at `t`."""
        return self.lease is not None and t < self.expires_at - self.skew_s

    async def _top_up(self, size: Decimal, t: float) -> None:
        self.trips += 1
        new = await self.ledger.acquire(self.name, size, t)
        if new is None:
            return
        self.leases += 1
        old, self.lease, self.remaining = self.lease, new, new.granted
        self.expires_at = t + self.ttl_s
        if old is not None:
            self.trips += 1
            await self.ledger.release(old, t)

    async def renew(self, t: float, *, reachable: bool = True) -> None:
        """The renewal sweep: replace a lease past half its life, or prime one never held."""
        if reachable and (self.lease is None or t >= self.expires_at - self.ttl_s / 2):
            await self._top_up(self.lease_size, t)

    async def pay(self, amount: Decimal, t: float, *, reachable: bool = True) -> bool:
        """Serve `amount` from the held lease, topping up as the pool does."""
        if reachable and (not self.usable(t) or self.remaining < amount):
            await self._top_up(max(self.lease_size, amount), t)
        if self.lease is None or not self.usable(t) or self.remaining < amount:
            return False
        self.remaining -= amount
        await self.ledger.settle(self.lease, amount, t)
        if reachable and self.remaining <= self.lease.granted * self.low_water:
            await self._top_up(self.lease_size, t)
        return True


async def drain(pep: LeasePep, t: float, *, ask: Decimal) -> Decimal:
    """The attacker owning `pep`: settle what it holds, then lease, settle, release, until refused.

    The strategy spec 11 §4.2 proves is the most a login can move. `ask` is what each acquire
    requests; anything at least the pool's total asks for all there is.
    """
    taken = ZERO
    if pep.lease is not None and pep.lease.closed_at is None:
        held = pep.lease.outstanding
        await pep.ledger.settle(pep.lease, held, t)
        await pep.ledger.release(pep.lease, t)
        taken += held
    pep.lease, pep.remaining = None, ZERO
    while (lease := await pep.ledger.acquire(pep.name, ask, t)) is not None:
        await pep.ledger.settle(lease, lease.granted, t)
        await pep.ledger.release(lease, t)
        taken += lease.granted
    return taken


# --------------------------------------------------------------------------- the designs


class Design(Protocol):
    """One allocation rule, driven by the simulation."""

    name: str

    @property
    def tick_s(self) -> float | None:
        """Seconds between `tick` calls, or `None` for a design with no period."""
        ...

    @property
    def trips(self) -> int:
        """Ledger round trips on the authorization path so far."""
        ...

    async def pay(self, pep: int, amount: Decimal, t: float, *, reachable: bool) -> bool:
        """Serve or refuse one honest request."""
        ...

    async def attack(self, pep: int, t: float) -> Decimal:
        """The attacker owning `pep` takes all it can at `t`; returns the amount."""
        ...

    async def tick(self, t: float, *, reachable: bool) -> None:
        """The design's periodic work (Doorman's refresh)."""
        ...

    async def cut_off(self, pep: int, t: float) -> None:
        """The attacker is detected: `pep`'s credentials and what it holds are revoked."""
        ...


@dataclass(slots=True)
class CentralCheck:
    """B1: one debit per payment against the shared balance, as the PEP's own login."""

    total: Decimal
    name: str = "B1 central check per call"
    tick_s: float | None = None
    committed: Decimal = ZERO
    _trips: int = 0

    @property
    def trips(self) -> int:
        """One debit per payment the ledger was reachable for."""
        return self._trips

    async def pay(self, pep: int, amount: Decimal, t: float, *, reachable: bool) -> bool:
        """Debit the shared balance, or refuse: unreachable, or not enough."""
        if not reachable:
            return False
        self._trips += 1
        if self.total - self.committed < amount:
            return False
        self.committed += amount
        return True

    async def attack(self, pep: int, t: float) -> Decimal:
        """Debit everything left: the debit has no per-login limit."""
        # The debit function has no per-login limit: the whole balance is one call away.
        taken, self.committed = self.total - self.committed, self.total
        return taken

    async def tick(self, t: float, *, reachable: bool) -> None:
        """No periodic work."""
        return None

    async def cut_off(self, pep: int, t: float) -> None:
        """Nothing to revoke: the balance went in the first step."""
        return None


@dataclass(slots=True)
class StaticSplit:
    """B2: equal slices fixed at the start; each PEP draws only from its own."""

    total: Decimal
    peps: int
    name: str = "B2 static split"
    tick_s: float | None = None
    slices: list[Decimal] = field(default_factory=list)
    _trips: int = 0

    def __post_init__(self) -> None:
        """Divide the pool into equal slices, one allocation each."""
        self.slices = [trunc(self.total / self.peps)] * self.peps
        self._trips = self.peps  # one allocation per PEP, at the start

    @property
    def trips(self) -> int:
        """The allocations at the start; nothing after."""
        return self._trips

    async def pay(self, pep: int, amount: Decimal, t: float, *, reachable: bool) -> bool:
        """Spend from the PEP's own slice, reachable or not."""
        if self.slices[pep] < amount:
            return False
        self.slices[pep] -= amount
        return True

    async def attack(self, pep: int, t: float) -> Decimal:
        """Spend the attacked PEP's whole slice, and nothing else."""
        taken, self.slices[pep] = self.slices[pep], ZERO
        return taken

    async def tick(self, t: float, *, reachable: bool) -> None:
        """No periodic work."""
        return None

    async def cut_off(self, pep: int, t: float) -> None:
        """Nothing to revoke; the slice is never reallocated."""
        return None  # the slice is already spent; a fixed split never reallocates it


def fair_share(capacity: Decimal, wants: Sequence[Decimal]) -> list[Decimal]:
    """Max-min fairness by water-filling: no one gets more than it wants, the rest is even."""
    shares = [ZERO] * len(wants)
    left = capacity
    order = sorted(range(len(wants)), key=lambda i: wants[i])
    for position, i in enumerate(order):
        even = trunc(left / (len(wants) - position))
        shares[i] = min(wants[i], even)
        left -= shares[i]
    return shares


@dataclass(slots=True)
class FairShare:
    """Doorman's `FAIR_SHARE`, for money: allowances refreshed every `refresh_s`.

    A PEP wants `headroom` times what it spent in the last period, and never less than `floor` —
    the same 5,000 AgentIAM's leases start at, so the baseline is not starved by its own
    estimate. Unspent allowances return at each refresh. An allowance lasts `ttl_s` less
    `skew_s` from its refresh, the same lifetime as AgentIAM's leases, so while the ledger is
    unreachable a PEP spends what it holds until then.
    """

    total: Decimal
    peps: int
    floor: Decimal
    refresh_s: float = 30.0
    headroom: Decimal = Decimal(2)
    ttl_s: float = 60.0
    skew_s: float = 5.0
    refreshed_at: float = 0.0
    name: str = "Doorman fair-share leases"
    committed: Decimal = ZERO
    allowance: list[Decimal] = field(default_factory=list)
    spent: list[Decimal] = field(default_factory=list)
    hijacked: set[int] = field(default_factory=set)
    revoked: set[int] = field(default_factory=set)
    _trips: int = 0

    def __post_init__(self) -> None:
        """No allowance until the first refresh."""
        self.allowance = [ZERO] * self.peps
        self.spent = [ZERO] * self.peps

    @property
    def tick_s(self) -> float | None:
        """The refresh period."""
        return self.refresh_s

    @property
    def trips(self) -> int:
        """One refresh per live PEP per period."""
        return self._trips

    async def tick(self, t: float, *, reachable: bool) -> None:
        """Refresh: divide what is unspent by max-min fairness on the wants."""
        if not reachable:
            return
        wants = [
            ZERO
            if i in self.revoked
            else self.total
            if i in self.hijacked
            else max(self.floor, self.headroom * self.spent[i])
            for i in range(self.peps)
        ]
        self.allowance = fair_share(self.total - self.committed, wants)
        self.spent = [ZERO] * self.peps
        self.refreshed_at = t
        self._trips += self.peps - len(self.revoked)

    async def pay(self, pep: int, amount: Decimal, t: float, *, reachable: bool) -> bool:
        """Spend from the PEP's allowance while it is still valid."""
        if t >= self.refreshed_at + self.ttl_s - self.skew_s or self.allowance[pep] < amount:
            return False
        self.allowance[pep] -= amount
        self.spent[pep] += amount
        self.committed += amount
        return True

    async def attack(self, pep: int, t: float) -> Decimal:
        """State an infinite want from now on, and spend the allowance held."""
        # From now on it states an infinite want; whatever it is granted, it spends.
        self.hijacked.add(pep)
        taken, self.allowance[pep] = self.allowance[pep], ZERO
        self.committed += taken
        return taken

    async def cut_off(self, pep: int, t: float) -> None:
        """Want nothing from now on, and lose the allowance held."""
        self.revoked.add(pep)
        self.allowance[pep] = ZERO


@dataclass(slots=True)
class Leases:
    """B3 and AgentIAM: `LeasePep` per PEP on one `ModelLedger`."""

    total: Decimal
    peps: int
    lease_size: Decimal
    max_fraction: Decimal = Decimal(1)
    window_s: float = 3600.0
    ttl_s: float = 60.0
    name: str = ""
    tick_s: float | None = None
    ledger: ModelLedger = field(init=False)
    pool: list[LeasePep] = field(init=False)
    #: PEPs the attacker owns, or that were cut off: no honest renewal runs for them.
    owned: set[int] = field(default_factory=set)

    def __post_init__(self) -> None:
        """One ledger, one `LeasePep` per PEP, renewed every TTL / 4."""
        self.ledger = ModelLedger(
            self.total, max_fraction=self.max_fraction, window_s=self.window_s
        )
        self.pool = [
            LeasePep(f"pep_{i}", self.ledger, self.lease_size, ttl_s=self.ttl_s)
            for i in range(self.peps)
        ]
        self.tick_s = self.ttl_s / 4
        if not self.name:
            self.name = (
                "B3 leases, no share"
                if self.max_fraction >= 1
                else f"AgentIAM, share {self.max_fraction:%}"
            )

    @property
    def trips(self) -> int:
        """Every PEP's acquires and releases."""
        return sum(p.trips for p in self.pool)

    async def pay(self, pep: int, amount: Decimal, t: float, *, reachable: bool) -> bool:
        """Serve from the PEP's lease."""
        return await self.pool[pep].pay(amount, t, reachable=reachable)

    async def attack(self, pep: int, t: float) -> Decimal:
        """Drain as the attacked PEP's login (spec 11 §4.2)."""
        self.owned.add(pep)
        return await drain(self.pool[pep], t, ask=self.total)

    async def tick(self, t: float, *, reachable: bool) -> None:
        """The renewal sweep, for every PEP still in honest hands."""
        for i, pep in enumerate(self.pool):
            if i not in self.owned:
                await pep.renew(t, reachable=reachable)

    async def cut_off(self, pep: int, t: float) -> None:
        """Revoke the attacked PEP's lease, as revocation of its login would."""
        held = self.pool[pep]
        if held.lease is not None:
            await self.ledger.release(held.lease, t)
            held.lease, held.remaining = None, ZERO


@dataclass(slots=True)
class IssuerControls:
    """B4: an issuer authorizes every payment; a card per PEP, under one cardholder.

    The cardholder's limit is the pool's `total`. Each card's is `max_fraction` of it per rolling
    `window_s`, the same window AgentIAM's share uses, so the two bound the same thing. A frozen
    card authorizes nothing. There is no stand-in processing: while the issuer is unreachable,
    nothing is served.
    """

    total: Decimal
    peps: int
    max_fraction: Decimal
    window_s: float = 3600.0
    name: str = ""
    tick_s: float | None = None
    cap: Decimal = ZERO
    committed: Decimal = ZERO
    frozen: set[int] = field(default_factory=set)
    #: Per card: its authorizations inside the window, oldest first, and their sum.
    _recent: list[deque[tuple[float, Decimal]]] = field(default_factory=list)
    _drawn: list[Decimal] = field(default_factory=list)
    _trips: int = 0

    def __post_init__(self) -> None:
        """One card per PEP, each limited to the share per window."""
        self.cap = trunc(self.max_fraction * self.total)
        self._recent = [deque() for _ in range(self.peps)]
        self._drawn = [ZERO] * self.peps
        if not self.name:
            self.name = f"B4 issuer per call, card limit {self.max_fraction:%}"

    @property
    def trips(self) -> int:
        """One authorization per payment the issuer was reachable for."""
        return self._trips

    def _room(self, pep: int, t: float) -> Decimal:
        """What card `pep` may still authorize at `t`: the least of the cardholder's and its own."""
        recent, since = self._recent[pep], t - self.window_s
        while recent and recent[0][0] <= since:
            self._drawn[pep] -= recent.popleft()[1]
        return min(self.total - self.committed, self.cap - self._drawn[pep])

    def _authorize(self, pep: int, amount: Decimal, t: float) -> None:
        self._recent[pep].append((t, amount))
        self._drawn[pep] += amount
        self.committed += amount

    async def pay(self, pep: int, amount: Decimal, t: float, *, reachable: bool) -> bool:
        """Authorize at the issuer, or refuse: unreachable, frozen, or over a limit."""
        if not reachable or pep in self.frozen:
            return False
        self._trips += 1
        if self._room(pep, t) < amount:
            return False
        self._authorize(pep, amount, t)
        return True

    async def attack(self, pep: int, t: float) -> Decimal:
        """Spend all the card may authorize at `t`."""
        if pep in self.frozen:
            return ZERO
        taken = max(self._room(pep, t), ZERO)
        if taken:
            self._authorize(pep, taken, t)
        return taken

    async def tick(self, t: float, *, reachable: bool) -> None:
        """No periodic work."""
        return None

    async def cut_off(self, pep: int, t: float) -> None:
        """Freeze the attacked PEP's card."""
        self.frozen.add(pep)


# --------------------------------------------------------------------------- the simulation


@dataclass(frozen=True, slots=True)
class Scenario:
    """What happens on top of the trace: an attack, a partition, or neither.

    The attacked PEP is out of honest service from `attack_at_s` on: the attacker owns it, and
    once it is cut off it stays off. Attack steps run every `attack_step_s` until
    `attack_at_s + attack_for_s`. A partition makes the ledger unreachable for every PEP.
    """

    attack_at_s: float | None = None
    attack_for_s: float = 0.0
    attack_step_s: float = 10.0
    attacked_pep: int = 0
    partition: tuple[float, float] | None = None
    #: Count the requests and refusals inside this interval, reachable or not — so an outage
    #: run can be compared with a run without one over the same requests.
    observe: tuple[float, float] | None = None
    #: Seconds after `attack_at_s` at which to record the attacker's running total.
    checkpoints_s: tuple[float, ...] = ()


@dataclass(slots=True)
class Result:
    """What one design did over one trace in one scenario."""

    served: int = 0
    refused: int = 0
    served_amount: Decimal = ZERO
    refused_amount: Decimal = ZERO
    partition_requests: int = 0
    partition_refused: int = 0
    observed_requests: int = 0
    observed_refused: int = 0
    loss: Decimal = ZERO
    loss_at: dict[float, Decimal] = field(default_factory=dict)
    trips: int = 0

    @property
    def refusal_rate(self) -> float:
        """Refused as a fraction of honest demand, by amount."""
        demand = self.served_amount + self.refused_amount
        return float(self.refused_amount / demand) if demand else 0.0

    @property
    def partition_refusal_rate(self) -> float:
        """Refused while the ledger was unreachable, by count."""
        return self.partition_refused / self.partition_requests if self.partition_requests else 0.0


_TICK, _ATTACK, _CUT, _PAY = 0, 1, 2, 3


async def simulate(
    design: Design, payments: Sequence[Payment], scenario: Scenario, *, horizon_s: float
) -> Result:
    """Play `payments` and `scenario` against `design`, in time order.

    At one instant a refresh runs first, then an attack step, then the cut-off, then a payment.
    """
    events: list[tuple[float, int, int]] = [(p.t, _PAY, i) for i, p in enumerate(payments)]
    if design.tick_s:
        steps = int(horizon_s // design.tick_s) + 1
        events += [(k * design.tick_s, _TICK, k) for k in range(steps)]
    attack_end = None
    if scenario.attack_at_s is not None:
        attack_end = scenario.attack_at_s + scenario.attack_for_s
        k = 0
        while (at := scenario.attack_at_s + k * scenario.attack_step_s) < attack_end:
            events.append((at, _ATTACK, k))
            k += 1
        events.append((attack_end, _CUT, 0))
    heapq.heapify(events)
    checkpoints = sorted(scenario.checkpoints_s)
    result = Result()

    def reachable(t: float) -> bool:
        part = scenario.partition
        return part is None or not (part[0] <= t < part[1])

    def record_checkpoints(t: float) -> None:
        start = scenario.attack_at_s
        while start is not None and checkpoints and t >= start + checkpoints[0]:
            result.loss_at[checkpoints.pop(0)] = result.loss

    while events:
        t, kind, index = heapq.heappop(events)
        record_checkpoints(t)
        if kind == _TICK:
            await design.tick(t, reachable=reachable(t))
        elif kind == _ATTACK:
            result.loss += await design.attack(scenario.attacked_pep, t)
        elif kind == _CUT:
            await design.cut_off(scenario.attacked_pep, t)
        else:
            payment = payments[index]
            owned = (
                scenario.attack_at_s is not None
                and payment.pep == scenario.attacked_pep
                and t >= scenario.attack_at_s
            )
            if owned:
                continue
            ok = await design.pay(payment.pep, payment.amount, t, reachable=reachable(t))
            if ok:
                result.served += 1
                result.served_amount += payment.amount
            else:
                result.refused += 1
                result.refused_amount += payment.amount
            if not reachable(t):
                result.partition_requests += 1
                result.partition_refused += 0 if ok else 1
            if scenario.observe is not None and scenario.observe[0] <= t < scenario.observe[1]:
                result.observed_requests += 1
                result.observed_refused += 0 if ok else 1
    record_checkpoints(float("inf"))
    result.trips = design.trips
    return result
