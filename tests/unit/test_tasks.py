"""The console's task driver — `agentiam_controlplane.tasks`.

Two properties are worth pinning here, and they are the two a demo would quietly lose:
that a ceiling typed into the form actually binds the minted token, and that a spawn
cannot hand a child more than its parent held. Everything else on the `/run` page is
form plumbing that a browser pass checks better than a unit test would.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import pytest

from agentiam_controlplane.tasks import DEMO_MANDATE_ID, TaskRegistry, TaskRegistryError
from agentiam_core.tokens import RootKeySet, generate_keypair, verify

_NOW = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)


@pytest.fixture
def registry() -> TaskRegistry:
    """A registry on a throwaway keypair, with a frozen clock."""
    keys = generate_keypair()
    return TaskRegistry(
        root_private_key=keys.private_key,
        root_public_key=keys.public_key,
        now=lambda: _NOW,
    )


@pytest.fixture
def key_set(registry: TaskRegistry) -> RootKeySet:
    """The public half, for reading back what was minted."""
    return RootKeySet([registry._public_key])


class TestCreateTask:
    """What the operator types has to reach the token."""

    def test_the_ceiling_typed_into_the_form_binds_the_token(
        self, registry: TaskRegistry, key_set: RootKeySet
    ) -> None:
        """The typed ceiling reaches the token.

        The number is the whole point of the page — a demo where it is decorative is
        worse than no demo, because it invites a claim the system cannot keep.
        """
        task = registry.create_task(
            description="Procure 500 units of packaging stock.",
            budget=Decimal("50000"),
            scopes=frozenset({"invoice:read", "payment:initiate"}),
            principal_id="kc:alice",
        )
        verified = verify(task.root.token, key_set, now=_NOW)
        assert verified.budget.spend_bdt == Decimal("50000")
        assert verified.scopes == {"invoice:read", "payment:initiate"}

    def test_the_intent_hash_shown_is_the_one_the_token_binds(
        self, registry: TaskRegistry, key_set: RootKeySet
    ) -> None:
        """`DEMO.md` beat 1: "Intent hash shown" — and it must be the token's own.

        Not a recomputation that could disagree with it: an agent claiming a different job is
        refused on exactly this value.
        """
        task = registry.create_task(
            description="Procure 500 units of packaging stock.",
            budget=Decimal("50000"),
            scopes=frozenset({"invoice:read"}),
            principal_id="kc:alice",
        )
        verified = verify(task.root.token, key_set, now=_NOW)
        assert task.intent_hash == verified.intent_hash
        assert task.as_dict()["intent_hash"] == verified.intent_hash

    def test_a_task_is_minted_under_the_mandate_it_was_issued(
        self, registry: TaskRegistry, key_set: RootKeySet
    ) -> None:
        """APICTA-02 Part C: the task's own mandate, so its spend comes from its own pool.

        Every task used to be minted under `DEMO_MANDATE_ID`, because a PEP served one pool
        (gap 25): the ceiling a judge typed bound the token, but the money came from the
        demo's pool.
        """
        mandate_id, task_id = uuid.uuid4(), uuid.uuid4()
        task = registry.create_task(
            description="anything",
            budget=Decimal("1000"),
            scopes=frozenset({"invoice:read"}),
            principal_id="kc:alice",
            mandate_id=mandate_id,
            task_id=task_id,
        )
        verified = verify(task.root.token, key_set, now=_NOW)
        assert verified.mandate_id == mandate_id == task.mandate_id
        assert verified.task_id == task_id == task.task_id
        assert task.as_dict()["mandate_id"] == str(mandate_id)

    def test_without_an_issued_mandate_it_falls_back_to_the_demo_mandate(
        self, registry: TaskRegistry, key_set: RootKeySet
    ) -> None:
        """A console with no database cannot issue a mandate; its tasks keep the old shape."""
        task = registry.create_task(
            description="anything",
            budget=Decimal("1000"),
            scopes=frozenset({"invoice:read"}),
            principal_id="kc:alice",
        )
        verified = verify(task.root.token, key_set, now=_NOW)
        assert verified.mandate_id == DEMO_MANDATE_ID
        assert verified.task_id == task.task_id

    @pytest.mark.parametrize(
        ("description", "budget", "scopes"),
        [
            ("  ", Decimal(1000), frozenset({"invoice:read"})),
            ("anything", Decimal(0), frozenset({"invoice:read"})),
            ("anything", Decimal(1000), frozenset()),
            ("anything", Decimal(1000), frozenset({"root:everything"})),
            # Would pass "greater than zero" and then fail in the database as a 500.
            ("anything", Decimal("Infinity"), frozenset({"invoice:read"})),
            # The pool is NUMERIC(20,4): a fifth place would be rounded off the pool and kept
            # in the token, and the two would disagree.
            ("anything", Decimal("12.34567"), frozenset({"invoice:read"})),
        ],
    )
    def test_validate_refuses_what_create_task_would_refuse(
        self,
        registry: TaskRegistry,
        description: str,
        budget: Decimal,
        scopes: frozenset[str],
    ) -> None:
        """The console validates before it issues a mandate, so a bad form costs no money."""
        with pytest.raises(TaskRegistryError):
            registry.validate(description=description, budget=budget, scopes=scopes)
        assert registry.list_tasks() == []

    def test_two_tasks_get_different_task_ids(self, registry: TaskRegistry) -> None:
        """Otherwise the identity tree would merge them into one graph."""
        first = registry.create_task(
            description="one",
            budget=Decimal("100"),
            scopes=frozenset({"invoice:read"}),
            principal_id="kc:alice",
        )
        second = registry.create_task(
            description="two",
            budget=Decimal("100"),
            scopes=frozenset({"invoice:read"}),
            principal_id="kc:alice",
        )
        assert first.task_id != second.task_id

    @pytest.mark.parametrize(
        ("description", "budget", "scopes"),
        [
            ("", Decimal("100"), frozenset({"invoice:read"})),
            ("   ", Decimal("100"), frozenset({"invoice:read"})),
            ("ok", Decimal("0"), frozenset({"invoice:read"})),
            ("ok", Decimal("-1"), frozenset({"invoice:read"})),
            ("ok", Decimal("100"), frozenset()),
            ("ok", Decimal("100"), frozenset({"not:a:real:scope"})),
        ],
    )
    def test_a_malformed_task_is_refused_rather_than_minted(
        self, registry: TaskRegistry, description: str, budget: Decimal, scopes: frozenset[str]
    ) -> None:
        """A malformed task is refused at the form, not minted.

        A blank description hashes to an intent nothing can match; a zero budget and an
        empty scope set both mint a token that can do nothing, which reads as a broken
        system rather than a refused request.
        """
        with pytest.raises(TaskRegistryError):
            registry.create_task(
                description=description,
                budget=budget,
                scopes=scopes,
                principal_id="kc:alice",
            )


class TestSpawnAgent:
    """`authority(child) <= authority(parent)`, enforced where the operator can see it."""

    def test_a_child_gets_a_strictly_narrower_token(
        self, registry: TaskRegistry, key_set: RootKeySet
    ) -> None:
        task = registry.create_task(
            description="Procure 500 units of packaging stock.",
            budget=Decimal("50000"),
            scopes=frozenset({"invoice:read", "payment:initiate"}),
            principal_id="kc:alice",
        )
        child = registry.spawn_agent(
            task_id=task.task_id,
            parent_id="root",
            agent_id="agt-payer",
            role="payer",
            scopes=frozenset({"payment:initiate"}),
            ceiling=Decimal("20000"),
        )
        assert child.depth == 1
        assert child.parent_id == "root"
        assert child.scopes == {"payment:initiate"}
        # The child is a real, verifiable token, not a bookkeeping entry.
        verify(child.token, key_set, now=_NOW)

    def test_a_grandchild_is_narrower_again(self, registry: TaskRegistry) -> None:
        """Depth is what the Cedar rule about `principal.depth` acts on, so it has to be real."""
        task = registry.create_task(
            description="t",
            budget=Decimal("50000"),
            scopes=frozenset({"payment:initiate"}),
            principal_id="kc:alice",
        )
        registry.spawn_agent(
            task_id=task.task_id,
            parent_id="root",
            agent_id="agt-payer",
            role="payer",
            scopes=frozenset({"payment:initiate"}),
            ceiling=Decimal("20000"),
        )
        grandchild = registry.spawn_agent(
            task_id=task.task_id,
            parent_id="agt-payer",
            agent_id="agt-settlement",
            role="payer",
            scopes=frozenset({"payment:initiate"}),
            ceiling=Decimal("5000"),
        )
        assert grandchild.depth == 2

    def test_a_scope_the_parent_never_held_is_refused(self, registry: TaskRegistry) -> None:
        """The headline guarantee, at the one surface an operator drives by hand.

        `attenuate` refuses this itself; asserting it here is about the page surfacing
        the refusal rather than minting a token the PEP would later reject, which would
        move the failure somewhere far less legible.
        """
        task = registry.create_task(
            description="t",
            budget=Decimal("50000"),
            scopes=frozenset({"invoice:read"}),
            principal_id="kc:alice",
        )
        with pytest.raises(TaskRegistryError):
            registry.spawn_agent(
                task_id=task.task_id,
                parent_id="root",
                agent_id="agt-payer",
                role="payer",
                scopes=frozenset({"payment:initiate"}),
                ceiling=Decimal("1000"),
            )

    def test_a_duplicate_name_is_refused(self, registry: TaskRegistry) -> None:
        """Two agents sharing a name would collapse into one node on the tree."""
        task = registry.create_task(
            description="t",
            budget=Decimal("50000"),
            scopes=frozenset({"payment:initiate"}),
            principal_id="kc:alice",
        )
        for _ in range(1):
            registry.spawn_agent(
                task_id=task.task_id,
                parent_id="root",
                agent_id="agt-payer",
                role="payer",
                scopes=frozenset({"payment:initiate"}),
                ceiling=Decimal("20000"),
            )
        with pytest.raises(TaskRegistryError):
            registry.spawn_agent(
                task_id=task.task_id,
                parent_id="root",
                agent_id="agt-payer",
                role="payer",
                scopes=frozenset({"payment:initiate"}),
                ceiling=Decimal("20000"),
            )

    def test_an_unknown_task_or_parent_is_refused(self, registry: TaskRegistry) -> None:
        import uuid

        with pytest.raises(TaskRegistryError):
            registry.spawn_agent(
                task_id=uuid.uuid4(),
                parent_id="root",
                agent_id="agt-payer",
                role="payer",
                scopes=frozenset({"payment:initiate"}),
                ceiling=Decimal("1"),
            )

        task = registry.create_task(
            description="t",
            budget=Decimal("100"),
            scopes=frozenset({"payment:initiate"}),
            principal_id="kc:alice",
        )
        with pytest.raises(TaskRegistryError):
            registry.spawn_agent(
                task_id=task.task_id,
                parent_id="agt-nobody",
                agent_id="agt-payer",
                role="payer",
                scopes=frozenset({"payment:initiate"}),
                ceiling=Decimal("1"),
            )


class TestTokenHandling:
    """Tokens are held for the driver, and not handed to the browser."""

    def test_the_json_view_carries_no_token(self, registry: TaskRegistry) -> None:
        """`as_dict` feeds a template. A token in it would end up in page source."""
        task = registry.create_task(
            description="t",
            budget=Decimal("100"),
            scopes=frozenset({"invoice:read"}),
            principal_id="kc:alice",
        )
        rendered = str(task.as_dict())
        assert task.root.token not in rendered
        assert "token" not in rendered

    def test_token_for_names_what_is_missing(self, registry: TaskRegistry) -> None:
        task = registry.create_task(
            description="t",
            budget=Decimal("100"),
            scopes=frozenset({"invoice:read"}),
            principal_id="kc:alice",
        )
        assert registry.token_for(task.task_id, "root") == task.root.token
        with pytest.raises(TaskRegistryError):
            registry.token_for(task.task_id, "agt-nobody")


class TestEffectiveAuthority:
    """BC-02, `STATUS.md` gap 42, spec 03 §3.4.

    A child spawned at ৳9,000 under a ৳5,000 parent used to be accepted and listed at ৳9,000,
    while its token enforced ৳5,000: `attenuate` was given the grant and not the chain, so it
    compared ৳9,000 with the task's ৳500,000. Now the spawn is refused, and the refusal names
    the ancestor that set the limit.
    """

    def _procurement_tree(self, registry: TaskRegistry) -> uuid.UUID:
        task = registry.create_task(
            description="Buy packaging stock",
            budget=Decimal("500000"),
            scopes=frozenset({"invoice:read", "vendor:read", "payment:initiate"}),
            principal_id="kc:farhana",
        )
        registry.spawn_agent(
            task_id=task.task_id,
            parent_id="root",
            agent_id="procurement",
            role="worker",
            scopes=frozenset({"vendor:read", "payment:initiate"}),
            ceiling=Decimal("75000"),
        )
        registry.spawn_agent(
            task_id=task.task_id,
            parent_id="procurement",
            agent_id="agt-payer",
            role="payer",
            scopes=frozenset({"payment:initiate"}),
            ceiling=Decimal("5000"),
        )
        return task.task_id

    def test_a_ceiling_above_an_intermediate_ancestor_is_refused_naming_it(
        self, registry: TaskRegistry
    ) -> None:
        task_id = self._procurement_tree(registry)
        with pytest.raises(TaskRegistryError) as refused:
            registry.spawn_agent(
                task_id=task_id,
                parent_id="agt-payer",
                agent_id="agt-greedy",
                role="payer",
                scopes=frozenset({"payment:initiate"}),
                ceiling=Decimal("9000"),
            )
        message = str(refused.value)
        assert "৳9,000" in message
        assert "৳5,000" in message
        assert "agt-payer" in message
        assert "agt-greedy" not in registry.get(task_id).agents

    def test_a_scope_an_ancestor_removed_is_refused_naming_that_ancestor(
        self, registry: TaskRegistry
    ) -> None:
        task_id = self._procurement_tree(registry)
        with pytest.raises(TaskRegistryError) as refused:
            registry.spawn_agent(
                task_id=task_id,
                parent_id="agt-payer",
                agent_id="agt-reader",
                role="reader",
                scopes=frozenset({"invoice:read"}),
                ceiling=Decimal("0"),
            )
        assert "invoice:read" in str(refused.value)
        assert "procurement" in str(refused.value)

    def test_every_widening_is_named_at_once(self, registry: TaskRegistry) -> None:
        task_id = self._procurement_tree(registry)
        with pytest.raises(TaskRegistryError) as refused:
            registry.spawn_agent(
                task_id=task_id,
                parent_id="agt-payer",
                agent_id="agt-everything",
                role="worker",
                scopes=frozenset({"invoice:read", "vendor:read", "payment:initiate"}),
                ceiling=Decimal("80000"),
            )
        message = str(refused.value)
        for fragment in ("invoice:read", "vendor:read", "৳80,000", "৳5,000"):
            assert fragment in message

    def test_a_ceiling_equal_to_the_parent_s_is_not_a_widening(
        self, registry: TaskRegistry
    ) -> None:
        task_id = self._procurement_tree(registry)
        child = registry.spawn_agent(
            task_id=task_id,
            parent_id="agt-payer",
            agent_id="agt-settlement",
            role="payer",
            scopes=frozenset({"payment:initiate"}),
            ceiling=Decimal("5000"),
        )
        assert child.ceiling == Decimal("5000")

    def test_the_page_shows_each_agent_s_chain(self, registry: TaskRegistry) -> None:
        """The demo beat: ৳500,000 (task) → ৳75,000 (procurement) → ৳5,000 (agt-payer)."""
        task_id = self._procurement_tree(registry)
        listed = cast("list[dict[str, Any]]", registry.get(task_id).as_dict()["agents"])
        agents = {a["agent_id"]: a for a in listed}
        payer = agents["agt-payer"]
        assert [(hop["label"], Decimal(hop["ceiling"])) for hop in payer["chain"]] == [
            ("task", Decimal(500000)),
            ("procurement", Decimal(75000)),
            ("agt-payer", Decimal(5000)),
        ]
        assert Decimal(payer["effective_ceiling"]) == Decimal(5000)
        assert all(hop["complete"] for hop in payer["chain"])
        assert all(not hop["asked_more"] for hop in payer["chain"])
        assert [hop["label"] for hop in agents["root"]["chain"]] == ["task"]
