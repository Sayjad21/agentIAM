"""An approval pins the payee it approved — spec 13 §6, BC-07.

Today an approval of ৳75,000 re-mints a token that may pay ৳75,000 to anyone. A pin in the
authority block binds it to the payee the approver saw. Only the authority block can pin:
a holder attenuates offline, so a pin in a later block would let injected content vouch for
itself.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

import pytest
from biscuit_auth import BlockBuilder

from agentiam_core.caveats import quote_string
from agentiam_core.decision import BudgetVerdict, PolicyVerdict, decide
from agentiam_core.errors import ReasonCode
from agentiam_core.models import BudgetDimension, DriftMode, Outcome, RequestContext
from agentiam_core.tokens import RootKeySet, generate_keypair, mint_root, verify
from tests.fixtures.tokens import INTENT, NOW, a_mandate

if TYPE_CHECKING:
    from collections.abc import Mapping

KEYS = generate_keypair()
KEY_SET = RootKeySet([KEYS.public_key])


def _mint(**mandate_kw: object) -> str:
    return mint_root(a_mandate(**mandate_kw), KEYS.private_key)


def _context(**args: Decimal | int | str) -> RequestContext:
    requested = dict.fromkeys(BudgetDimension, Decimal(0))
    requested[BudgetDimension.SPEND_BDT] = Decimal(45000)
    return RequestContext(
        operation="payment:initiate",
        requested=requested,
        current_depth=0,
        request_intent=INTENT,
        now=NOW,
        tool="payment_api",
        args=dict(args),
        drift_mode=DriftMode.OFF,
    )


class _Allow:
    def evaluate(self, context: RequestContext) -> PolicyVerdict:
        return PolicyVerdict(allowed=True, version="test")

    def is_revoked(self, revocation_id: str) -> bool:
        return False


class _Budget:
    def check(self, requested: Mapping[BudgetDimension, Decimal]) -> BudgetVerdict:
        return BudgetVerdict(ok=True)


def _decide(token: str, context: RequestContext) -> object:
    verified = verify(token, KEY_SET, now=NOW)
    return decide(verified, context, revocation=_Allow(), policy=_Allow(), budget=_Budget())


@pytest.fixture
def pinned_token() -> str:
    return _mint(pinned_args={"payment.to": "offshore-acct-99"})


class TestTheAuthorityBlockCarriesThePin:
    def test_verify_reads_the_pin_back(self, pinned_token: str) -> None:
        verified = verify(pinned_token, KEY_SET, now=NOW)
        assert verified.pinned_args == {"payment.to": "offshore-acct-99"}

    def test_a_token_without_a_pin_has_none(self) -> None:
        assert verify(_mint(), KEY_SET, now=NOW).pinned_args == {}

    def test_a_pin_added_in_a_later_block_is_never_read(self) -> None:
        root = verify(_mint(), KEY_SET, now=NOW).biscuit
        laundered = root.append(
            BlockBuilder(f"pinned_arg({quote_string('payment.to')}, {quote_string('x-1')});")
        )
        verified = verify(laundered.to_base64(), KEY_SET, now=NOW)
        assert verified.pinned_args == {}

    @pytest.mark.parametrize("bad", [{"payment.to": 'a"b'}, {"": "x"}, {"payment.to": ""}])
    def test_a_pin_that_cannot_be_a_datalog_string_is_refused(self, bad: dict[str, str]) -> None:
        with pytest.raises(ValueError):
            a_mandate(pinned_args=bad)


class TestDecideEnforcesThePin:
    def test_the_pinned_payee_passes(self, pinned_token: str) -> None:
        decision = _decide(
            pinned_token, _context(**{"payment.to": "offshore-acct-99", "payment.amount": "1"})
        )
        assert decision.outcome is Outcome.ALLOW  # type: ignore[attr-defined]

    @pytest.mark.parametrize("payee", ["acct_1002", "offshore-acct-98", None])
    def test_any_other_payee_or_none_is_denied(self, pinned_token: str, payee: str | None) -> None:
        args = {"payment.amount": "1"} | ({"payment.to": payee} if payee is not None else {})
        decision = _decide(pinned_token, _context(**args))
        assert decision.outcome is Outcome.DENY  # type: ignore[attr-defined]
        assert decision.reason_code is ReasonCode.PINNED_ARGUMENT_MISMATCH  # type: ignore[attr-defined]
        assert "payment.to" in decision.reason_detail  # type: ignore[attr-defined]
