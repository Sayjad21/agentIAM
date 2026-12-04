"""Signed custody against Postgres — spec 12, BC-06, ADR-091, migration `0014`.

What the unit tests cannot show: that a PEP's login binds its key and cannot bind another's,
that the sink signs what it appends as that login, that sealing and export read the chain as
it is, and that the two attacks spec 12 exists for — a hijacked PEP framing its neighbour, and
a database writer rewriting the chain so that `verify_chain` still passes — are caught.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from agentiam_controlplane.db.audit import append, verify_chain
from agentiam_controlplane.db.audit_sink import LedgerAuditSink
from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.custody import (
    SEAL_LOCK,
    KeyRegistrationError,
    export_bundle,
    register_key,
    seal,
    verify_checkpoints,
    verify_signatures,
)
from agentiam_controlplane.db.escalations import create, resolve_approve
from agentiam_controlplane.db.models import AuditCheckpointRow, AuditKeyRow
from agentiam_controlplane.db.roles import provision_pep_login
from agentiam_core.custody import RecordSigner, custody_graph, key_id_for, verify_bundle
from agentiam_core.errors import ReasonCode
from agentiam_core.escalation import ElevationGrant
from agentiam_core.hashing import chain_hash
from agentiam_core.models import Budget, DecisionRecord, Mandate, Outcome
from agentiam_core.tokens import generate_keypair, mint_root, root_block_id

pytestmark = pytest.mark.integration

_PASSWORDS = {"pep_c1": "pep-c1-custody", "pep_c2": "pep-c2-custody"}
_PEP_IDS = {"pep_c1": "pep-1", "pep_c2": "pep-2"}


@dataclass
class Stack:
    owner: AsyncEngine
    peps: dict[str, AsyncEngine]
    signers: dict[str, RecordSigner]
    audit_key: Ed25519PrivateKey


@pytest.fixture
async def stack(migrated_engine: AsyncEngine, postgres_url: str) -> AsyncIterator[Stack]:
    async with make_session_factory(migrated_engine)() as session:
        for name, password in _PASSWORDS.items():
            await provision_pep_login(session, name=name, password=password)
    url = make_url(postgres_url)
    engines = {
        name: make_engine(url.set(username=name, password=pw).render_as_string(False))
        for name, pw in _PASSWORDS.items()
    }
    signers = {name: RecordSigner.generate() for name in _PASSWORDS}
    try:
        yield Stack(migrated_engine, engines, signers, Ed25519PrivateKey.generate())
    finally:
        for engine in engines.values():
            await engine.dispose()


async def _register(stack: Stack, login: str) -> str:
    async with make_session_factory(stack.peps[login])() as session:
        return await register_key(
            session, public_key=stack.signers[login].public_key, pep_id=_PEP_IDS[login]
        )


def _record(
    *,
    pep_id: str,
    task_id: uuid.UUID,
    agent: str = "agt-payer",
    ids: list[str] | None = None,
    outcome: Outcome = Outcome.ALLOW,
) -> DecisionRecord:
    reason = {
        Outcome.ALLOW: ReasonCode.OK,
        Outcome.ESCALATE: ReasonCode.APPROVAL_REQUIRED,
        Outcome.DENY: ReasonCode.POLICY_DENIED,
    }[outcome]
    return DecisionRecord(
        decision_id=uuid.uuid4(),
        trace_id="trace",
        timestamp=datetime.now(UTC),
        pep_id=pep_id,
        token_chain_ids=ids or ["blk-root"],
        principal_id="kc:rahim",
        task_id=task_id,
        agent_id=agent,
        depth=len(ids or ["blk-root"]) - 1,
        scope="payment:initiate",
        tool_id="payment_api",
        arg_digest="a" * 64,
        outcome=outcome,
        reason_code=reason,
        policy_version="demo-1",
        budget_before=Budget(spend_bdt=Decimal(100000)),
        budget_after=Budget(spend_bdt=Decimal(25000)),
        latency_us=40,
    )


async def _write(stack: Stack, login: str, records: list[DecisionRecord]) -> None:
    """As the PEP does: the sink, on the PEP's own login, signing with its key."""
    sink = LedgerAuditSink(make_session_factory(stack.peps[login]), signer=stack.signers[login])
    await sink.write(records)


class TestARecordKeyBelongsToALogin:
    async def test_registration_returns_the_id_a_verifier_derives(self, stack: Stack) -> None:
        key_id = await _register(stack, "pep_c1")
        assert key_id == key_id_for(stack.signers["pep_c1"].public_key)
        assert await _register(stack, "pep_c1") == key_id  # idempotent
        async with make_session_factory(stack.owner)() as s:
            row = (await s.execute(select(AuditKeyRow))).scalar_one()
        assert (row.login, row.pep_id) == ("pep_c1", "pep-1")

    async def test_a_pep_id_cannot_be_claimed_by_a_second_login(self, stack: Stack) -> None:
        await _register(stack, "pep_c1")
        async with make_session_factory(stack.peps["pep_c2"])() as session:
            with pytest.raises(KeyRegistrationError, match="another login"):
                await register_key(
                    session, public_key=stack.signers["pep_c2"].public_key, pep_id="pep-1"
                )

    async def test_a_malformed_key_is_refused(self, stack: Stack) -> None:
        async with make_session_factory(stack.peps["pep_c1"])() as session:
            with pytest.raises(KeyRegistrationError, match="64 lower-case hex"):
                await register_key(session, public_key="ab" * 31, pep_id="pep-1")

    async def test_a_pep_cannot_write_the_key_table_directly(self, stack: Stack) -> None:
        async with make_session_factory(stack.peps["pep_c1"])() as session:
            with pytest.raises(DBAPIError, match="permission denied"):
                async with session.begin():
                    await session.execute(
                        text(
                            "INSERT INTO audit_keys (key_id, public_key, login, pep_id, "
                            "registered_at) VALUES ('0011223344556677', :pk, 'pep_c2', "
                            "'pep-2', now())"
                        ),
                        {"pk": "cd" * 32},
                    )

    @pytest.mark.parametrize(
        "statement",
        [
            "SELECT 1 FROM audit_checkpoints",
            "DELETE FROM audit_checkpoints",
            "SELECT 1 FROM approval_attestations",
            "DELETE FROM approval_attestations",
            "UPDATE audit_keys SET pep_id = 'pep-2'",
        ],
    )
    async def test_a_pep_has_no_privilege_on_what_the_audit_service_signs(
        self, stack: Stack, statement: str
    ) -> None:
        """Spec 12 §4.1, §5: checkpoints and attestations are the audit service's alone."""
        async with make_session_factory(stack.peps["pep_c1"])() as session:
            with pytest.raises(DBAPIError, match="permission denied"):
                async with session.begin():
                    await session.execute(text(statement))


class TestTheSinkSigns:
    async def test_records_are_signed_by_the_pep_and_attributed_to_its_login(
        self, stack: Stack
    ) -> None:
        await _register(stack, "pep_c1")
        task = uuid.uuid4()
        await _write(stack, "pep_c1", [_record(pep_id="pep-1", task_id=task) for _ in range(3)])

        async with make_session_factory(stack.owner)() as s:
            rows = (
                await s.execute(text("SELECT key_id, signature, writer FROM audit_records"))
            ).all()
            signatures = await verify_signatures(s)
            chain = await verify_chain(s)
        assert {r.key_id for r in rows} == {stack.signers["pep_c1"].key_id}
        assert all(len(r.signature) == 128 for r in rows)
        assert {r.writer for r in rows} == {"pep_c1"}
        assert signatures.ok and signatures.signed == 3
        assert chain.ok

    async def test_a_pep_cannot_choose_the_writer(self, stack: Stack) -> None:
        async with make_session_factory(stack.peps["pep_c1"])() as session:
            with pytest.raises(DBAPIError, match="permission denied"):
                async with session.begin():
                    await session.execute(
                        text(
                            "INSERT INTO audit_records (seq, decision_id, record, prev_hash, "
                            "record_hash, created_at, writer) VALUES (1, gen_random_uuid(), "
                            "'{}', NULL, :h, now(), 'pep_c2')"
                        ),
                        {"h": "0" * 64},
                    )

    async def test_a_hijacked_pep_framing_its_neighbour_is_named(self, stack: Stack) -> None:
        """pep_c1 writes a record claiming to be pep-2, signed with its own (real) key."""
        await _register(stack, "pep_c1")
        await _register(stack, "pep_c2")
        task = uuid.uuid4()
        await _write(stack, "pep_c2", [_record(pep_id="pep-2", task_id=task)])
        await _write(stack, "pep_c1", [_record(pep_id="pep-2", task_id=task, agent="agt-x")])

        async with make_session_factory(stack.owner)() as s:
            found = await verify_signatures(s)
        assert not found.ok
        assert found.first_bad_seq == 2
        assert "claims PEP 'pep-2' but was signed by pep_c1" in found.detail


class TestSealing:
    async def test_a_seal_covers_every_record_since_the_last_and_certifies_keys(
        self, stack: Stack
    ) -> None:
        await _register(stack, "pep_c1")
        task = uuid.uuid4()
        await _write(stack, "pep_c1", [_record(pep_id="pep-1", task_id=task) for _ in range(5)])
        factory = make_session_factory(stack.owner)

        async with factory() as s:
            first = await seal(s, stack.audit_key)
        async with factory() as s:
            nothing = await seal(s, stack.audit_key)
        await _write(stack, "pep_c1", [_record(pep_id="pep-1", task_id=task) for _ in range(2)])
        async with factory() as s:
            second = await seal(s, stack.audit_key)
        async with factory() as s:
            key = (await s.execute(select(AuditKeyRow))).scalar_one()
            checked = await verify_checkpoints(s, stack.audit_key.public_key())

        assert first is not None and (first.id, first.seq_from, first.seq_to) == (1, 1, 5)
        assert nothing is None
        assert second is not None and (second.id, second.seq_from, second.seq_to) == (2, 6, 7)
        assert second.prev == first.statement_hash
        assert key.certificate is not None
        assert checked.ok and checked.checked == 2

    async def test_a_seal_waits_for_another_sealer_and_then_takes_the_next_checkpoint(
        self, stack: Stack
    ) -> None:
        """Two sealers cannot both take checkpoint n: the second waits on the advisory lock.

        Deterministic rather than a race: another connection holds the lock, and the seal
        must still be waiting while it does. Without the lock the seal would finish at once.
        """
        await _register(stack, "pep_c1")
        await _write(
            stack, "pep_c1", [_record(pep_id="pep-1", task_id=uuid.uuid4()) for _ in range(4)]
        )
        factory = make_session_factory(stack.owner)
        async with stack.owner.connect() as holder:
            await holder.execute(text("SELECT pg_advisory_lock(:k)"), {"k": SEAL_LOCK})
            await holder.commit()

            async def one() -> AuditCheckpointRow | None:
                async with factory() as s:
                    return await seal(s, stack.audit_key)

            waiting = asyncio.create_task(one())
            await asyncio.sleep(0.5)
            assert not waiting.done(), "the seal did not wait for the sealer holding the lock"
            await holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": SEAL_LOCK})
            await holder.commit()
            first = await asyncio.wait_for(waiting, timeout=10)

        async with factory() as s:
            second = await seal(s, stack.audit_key)
            checked = await verify_checkpoints(s, stack.audit_key.public_key())
        assert first is not None and first.id == 1
        assert second is None
        assert checked.ok


class TestARewriteThatVerifyChainMisses:
    async def _sealed_chain(self, stack: Stack, n: int = 6) -> uuid.UUID:
        await _register(stack, "pep_c1")
        task = uuid.uuid4()
        await _write(stack, "pep_c1", [_record(pep_id="pep-1", task_id=task) for _ in range(n)])
        async with make_session_factory(stack.owner)() as s:
            await seal(s, stack.audit_key)
        return task

    async def test_an_edit_with_every_hash_recomputed_fails_the_checkpoint_and_the_signature(
        self, stack: Stack
    ) -> None:
        """Spec 08 §7 row 2: before BC-06 this rewrite left nothing to find."""
        await self._sealed_chain(stack)
        async with make_session_factory(stack.owner)() as s, s.begin():
            await s.execute(
                text(
                    "UPDATE audit_records SET record = jsonb_set(record, '{outcome}', "
                    '\'"deny"\') || \'{"reason_code": "POLICY_DENIED"}\' WHERE seq = 3'
                )
            )
            rows = (
                await s.execute(text("SELECT seq, record FROM audit_records ORDER BY seq"))
            ).all()
            prev: str | None = None
            for row in rows:
                record_hash = chain_hash(prev, row.record)
                await s.execute(
                    text(
                        "UPDATE audit_records SET prev_hash = :p, record_hash = :h WHERE seq = :s"
                    ),
                    {"p": prev, "h": record_hash, "s": row.seq},
                )
                prev = record_hash
            await s.execute(text("UPDATE audit_chain_head SET last_hash = :h"), {"h": prev})

        async with make_session_factory(stack.owner)() as s:
            chain = await verify_chain(s)
            sealed = await verify_checkpoints(s, stack.audit_key.public_key())
            signatures = await verify_signatures(s)
        assert chain.ok, "the rewrite is consistent: the hash chain alone cannot see it"
        assert not sealed.ok and sealed.first_bad == 1
        assert "no longer hash to the root it signed" in sealed.detail
        assert not signatures.ok and signatures.first_bad_seq == 3

    async def test_truncation_behind_a_checkpoint_is_caught(self, stack: Stack) -> None:
        await self._sealed_chain(stack)
        async with make_session_factory(stack.owner)() as s, s.begin():
            await s.execute(text("DELETE FROM audit_records WHERE seq = 6"))
            last = (
                await s.execute(text("SELECT record_hash FROM audit_records WHERE seq = 5"))
            ).scalar_one()
            await s.execute(
                text("UPDATE audit_chain_head SET last_seq = 5, last_hash = :h"), {"h": last}
            )
        async with make_session_factory(stack.owner)() as s:
            chain = await verify_chain(s)
            sealed = await verify_checkpoints(s, stack.audit_key.public_key())
        assert chain.ok, "the head was made to agree: spec 08 §5's witness is gone"
        assert not sealed.ok
        assert "it sealed 6 record(s)" in sealed.detail and "5 are there now" in sealed.detail


class TestTheBundle:
    async def test_a_paid_escalation_exports_and_verifies_offline(self, stack: Stack) -> None:
        """The whole story: request, escalation, approval, elevated payment, export, verify."""
        await _register(stack, "pep_c1")
        await _register(stack, "pep_c2")
        task = uuid.uuid4()
        asked = _record(
            pep_id="pep-1",
            task_id=task,
            agent="agt-settlement",
            ids=["blk-root", "blk-settle"],
            outcome=Outcome.ESCALATE,
        )
        await _write(stack, "pep_c1", [_record(pep_id="pep-1", task_id=task), asked])
        await _write(stack, "pep_c2", [_record(pep_id="pep-2", task_id=uuid.uuid4())])

        root = generate_keypair()
        now = datetime.now(UTC)

        def mint(grant: ElevationGrant) -> str:
            return mint_root(
                Mandate(
                    mandate_id=uuid.uuid4(),
                    task_id=grant.task_id,
                    principal_id=grant.principal_id,
                    intent_hash=grant.intent_hash,
                    scopes=grant.scopes,
                    budget=Budget(spend_bdt=grant.amount),
                    max_depth=2,
                    not_before=grant.not_before,
                    expires_at=grant.expires_at,
                ),
                root.private_key,
            )

        factory = make_session_factory(stack.owner)
        async with factory() as s:
            escalation = await create(
                s,
                decision_id=asked.decision_id,
                task_id=task,
                agent_id="agt-settlement",
                principal_id="kc:rahim",
                intent_hash="b" * 64,
                requested_scopes=frozenset({"payment:initiate"}),
                requested_amount=Decimal(75000),
                reason="over the ceiling",
                now=now,
                ttl=timedelta(minutes=10),
            )
        async with factory() as s:
            _, _, delivery = await resolve_approve(
                s,
                escalation.id,
                approver="kc:cfo",
                authorized=frozenset({"kc:cfo"}),
                now=now,
                elevation_ttl=timedelta(minutes=5),
                mint=mint,
                audit_key=stack.audit_key,
            )
        assert delivery is not None
        elevated = root_block_id(delivery.elevated_token)
        payment = _record(
            pep_id="pep-2", task_id=task, agent="agt-settlement", ids=[elevated, "blk-e1"]
        )
        await _write(stack, "pep_c2", [payment])

        async with factory() as s:
            bundle = await export_bundle(
                s, decision_id=payment.decision_id, audit_key=stack.audit_key
            )
        result = verify_bundle(bundle, stack.audit_key.public_key())

        assert result.ok, [(c.kind, c.subject, c.detail) for c in result.failures]
        assert [r["seq"] for r in bundle["records"]] == [1, 2, 4]
        link = next(c for c in result.checks if c.kind == "approval-link")
        assert "funded seq 4" in link.detail
        graph = custody_graph(bundle, result)
        labels = {n["id"]: n["label"] for n in graph["nodes"]}
        edges = {(labels[e["source"]], labels[e["target"]], e["kind"]) for e in graph["edges"]}
        assert ("kc:cfo", "#4 payment:initiate ALLOW", "approved") in edges
        assert "token" not in str(bundle).lower().replace("token_chain_ids", "")

    async def test_a_record_changed_in_the_database_after_sealing_fails_the_export(
        self, stack: Stack
    ) -> None:
        await _register(stack, "pep_c1")
        task = uuid.uuid4()
        records = [_record(pep_id="pep-1", task_id=task) for _ in range(3)]
        await _write(stack, "pep_c1", records)
        factory = make_session_factory(stack.owner)
        async with factory() as s:
            await seal(s, stack.audit_key)
        async with factory() as s, s.begin():
            await s.execute(
                text(
                    "UPDATE audit_records SET record = jsonb_set(record, '{agent_id}', "
                    "'\"agt-someone-else\"') WHERE seq = 2"
                )
            )
        async with factory() as s:
            bundle = await export_bundle(
                s, decision_id=records[0].decision_id, audit_key=stack.audit_key
            )
        failed = {
            (c.kind, c.subject.split(" ")[1])
            for c in verify_bundle(bundle, stack.audit_key.public_key()).failures
        }
        assert ("record-signature", "2") in failed
        assert ("record-hash", "2") in failed

    async def test_an_unsealed_record_is_sealed_by_the_export_itself(self, stack: Stack) -> None:
        await _register(stack, "pep_c1")
        record = _record(pep_id="pep-1", task_id=uuid.uuid4())
        await _write(stack, "pep_c1", [record])
        async with make_session_factory(stack.owner)() as s:
            bundle = await export_bundle(
                s, decision_id=record.decision_id, audit_key=stack.audit_key
            )
        assert bundle["records"][0]["checkpoint"] == 1
        assert verify_bundle(bundle, stack.audit_key.public_key()).ok


async def test_an_unsigned_record_from_before_bc06_is_reported_not_verified(
    migrated_engine: AsyncEngine,
) -> None:
    async with make_session_factory(migrated_engine)() as s:
        await append(s, [_record(pep_id="pep-1", task_id=uuid.uuid4())])
    async with make_session_factory(migrated_engine)() as s:
        found = await verify_signatures(s)
    assert found.ok and (found.signed, found.unsigned) == (0, 1)


class TestTheRoutes:
    """`/v1/custody` and `/custody` as the console and `make demo-custody` use them."""

    async def test_export_graph_and_page_agree_with_the_offline_verifier(
        self, stack: Stack
    ) -> None:
        from httpx import ASGITransport, AsyncClient

        from agentiam_controlplane.app import create_app
        from agentiam_controlplane.settings import AuditSigningSettings

        await _register(stack, "pep_c1")
        record = _record(pep_id="pep-1", task_id=uuid.uuid4())
        await _write(stack, "pep_c1", [record])
        app = create_app(
            session_factory=make_session_factory(stack.owner),
            audit_signing=AuditSigningSettings(signing_key=stack.audit_key, seal_interval_s=0),
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            key = (await client.get("/v1/custody/key")).json()
            payments = (await client.get("/v1/custody/payments")).json()
            bundle = await client.get(f"/v1/custody/{record.decision_id}?download=1")
            graph = (await client.get(f"/v1/custody/{record.decision_id}/graph")).json()
            page = await client.get(f"/custody/{record.decision_id}")
            missing = await client.get(f"/v1/custody/{uuid.uuid4()}")

        assert key["audit_key_id"] == bundle.json()["audit_key_id"]
        assert [p["decision_id"] for p in payments] == [str(record.decision_id)]
        assert payments[0]["signed"] is True
        assert "attachment" in bundle.headers["content-disposition"]
        assert verify_bundle(bundle.json(), stack.audit_key.public_key()).ok
        assert graph["ok"] and all(c["ok"] for c in graph["checks"])
        assert page.status_code == 200 and "Signed custody" in page.text
        assert missing.status_code == 404

    async def test_without_an_audit_key_the_routes_say_so(
        self, migrated_engine: AsyncEngine
    ) -> None:
        from httpx import ASGITransport, AsyncClient

        from agentiam_controlplane.app import create_app

        app = create_app(session_factory=make_session_factory(migrated_engine))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            response = await client.get(f"/v1/custody/{uuid.uuid4()}")
            page = await client.get("/custody")
        assert response.status_code == 503
        assert "AUDIT_SIGNING_KEY_PATH" in response.json()["detail"]
        assert "No audit signing key is configured" in page.text


async def test_the_operators_cli_reports_a_rewrite_the_chain_walk_passes(
    stack: Stack, postgres_url: str, tmp_path: Path
) -> None:
    """`verify_audit_chain.py --audit-key`: the chain passes, signatures and seal do not."""
    from agentiam_core.custody import public_key_hex
    from scripts import verify_audit_chain

    await _register(stack, "pep_c1")
    await _write(stack, "pep_c1", [_record(pep_id="pep-1", task_id=uuid.uuid4()) for _ in range(3)])
    async with make_session_factory(stack.owner)() as s:
        await seal(s, stack.audit_key)
    async with make_session_factory(stack.owner)() as s, s.begin():
        await s.execute(
            text(
                "UPDATE audit_records SET record = jsonb_set(record, '{agent_id}', '\"agt-z\"') "
                "WHERE seq = 3"
            )
        )
        row = (
            await s.execute(text("SELECT prev_hash, record FROM audit_records WHERE seq = 3"))
        ).one()
        rehashed = chain_hash(row.prev_hash, row.record)
        await s.execute(
            text("UPDATE audit_records SET record_hash = :h WHERE seq = 3"), {"h": rehashed}
        )
        await s.execute(text("UPDATE audit_chain_head SET last_hash = :h"), {"h": rehashed})
    key = tmp_path / "audit_public_key.hex"
    key.write_text(public_key_hex(stack.audit_key.public_key()), encoding="utf-8")

    plain = await asyncio.to_thread(
        verify_audit_chain.main, ["--database-url", postgres_url, "--quiet"]
    )
    full = await asyncio.to_thread(
        verify_audit_chain.main,
        ["--database-url", postgres_url, "--audit-key", str(key), "--quiet"],
    )
    assert plain == verify_audit_chain.EXIT_OK
    assert full == verify_audit_chain.EXIT_BROKEN
