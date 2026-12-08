"""Database logins for PEPs and witnesses — BC-01, spec 04 §18, ADR-085; spec 14, ADR-096.

A PEP connects to Postgres as **its own login**, a member of the group role `agentiam_pep`.
Migration `0011` creates the group and grants it the ledger's three functions and nothing
else on the ledger tables; this module creates the per-PEP logins and attaches them. It runs
as the schema owner, after migrations, from `scripts/provision_db_roles.py`.

Logins are cluster-wide objects with passwords, so they are provisioned from deployment
configuration rather than by a migration: a migration is code anyone can read, and the group
it creates is dropped and recreated by a downgrade/upgrade cycle while the logins persist.
That is also why `provision_pep_login` re-grants membership every time it runs.

A **witness** login (spec 14) belongs to `agentiam_witness`, created by migration `0017`: it
claims vouchers and reports what it redeemed, and can do nothing else. One login is never
both. A PEP that could also witness would report its own spend, which is the hole spec 14
closes.
"""

from __future__ import annotations

import re
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: The group every PEP login belongs to. Created by migration `0011`; `NOLOGIN`.
PEP_GROUP_ROLE: Final = "agentiam_pep"

#: The group every witness login belongs to. Created by migration `0017`; `NOLOGIN`.
WITNESS_GROUP_ROLE: Final = "agentiam_witness"

#: A login name we are willing to put in DDL: a plain lower-case Postgres identifier. Anything
#: else is refused rather than quoted, so a deployment typo cannot become a surprising role.
_LOGIN_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")

#: Names a login must never take: the groups themselves, and the built-in superuser.
_RESERVED: Final = frozenset({PEP_GROUP_ROLE, WITNESS_GROUP_ROLE, "postgres"})


def validate_login_name(name: str) -> str:
    """Return `name` if it is usable as a PEP or witness login, else raise `ValueError`."""
    if not _LOGIN_NAME.fullmatch(name):
        raise ValueError(
            f"login name {name!r} must be a lower-case identifier: letters, digits and "
            "underscores, starting with a letter or underscore, at most 63 characters"
        )
    if name in _RESERVED:
        raise ValueError(f"{name!r} is reserved and cannot be a login")
    return name


async def provision_pep_login(session: AsyncSession, *, name: str, password: str) -> None:
    """Create or update the login `name`, set its password, and make it a PEP.

    See `_provision`. Refuses a login that is already a witness.
    """
    await _provision(session, name=name, password=password, group=PEP_GROUP_ROLE)


async def provision_witness_login(session: AsyncSession, *, name: str, password: str) -> None:
    """Create or update the login `name`, set its password, and make it a witness (spec 14).

    See `_provision`. Refuses a login that is already a PEP.
    """
    await _provision(session, name=name, password=password, group=WITNESS_GROUP_ROLE)


_ROLE_NOUN: Final = {PEP_GROUP_ROLE: "a PEP", WITNESS_GROUP_ROLE: "a witness"}


async def _provision(session: AsyncSession, *, name: str, password: str, group: str) -> None:
    """Create or update the login `name`, set its password, and make it a member of `group`.

    Idempotent: an existing login keeps its identity, gets `password`, and is (re)granted
    membership of `group`. Refuses to touch a login that is a superuser or can create roles,
    so a misconfigured name cannot quietly demote an administrator's password, and a login
    that already belongs to the other group, so no login is both a PEP and a witness.

    The DDL is built by the server's own `format('%I', '%L')`, so the password is quoted by
    Postgres rather than by string concatenation here: utility statements take no bind
    parameters, and this is the one place a secret meets SQL text.

    Raises:
        ValueError: `name` is not a valid login name, `password` is empty, or `name` is an
            existing privileged role or a member of the other group.
    """
    noun = _ROLE_NOUN[group]
    validate_login_name(name)
    if not password:
        raise ValueError(f"login {name!r} needs a non-empty password")

    async with session.begin():
        existing = (
            await session.execute(
                text("SELECT rolsuper, rolcreaterole FROM pg_roles WHERE rolname = :name"),
                {"name": name},
            )
        ).one_or_none()
        if existing is not None and (existing.rolsuper or existing.rolcreaterole):
            raise ValueError(f"{name!r} is a privileged role and cannot be provisioned as {noun}")
        for other, other_noun in _ROLE_NOUN.items():
            if other == group or existing is None:
                continue
            member = await session.scalar(
                text("SELECT pg_has_role(CAST(:name AS text), CAST(:other AS text), 'MEMBER')"),
                {"name": name, "other": other},
            )
            if member:
                raise ValueError(f"{name!r} is already {other_noun} and cannot also be {noun}")

        verb = "ALTER" if existing is not None else "CREATE"
        statement = await session.scalar(
            text(
                f"SELECT format('{verb} ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "INHERIT PASSWORD %L', CAST(:name AS text), CAST(:password AS text))"
            ),
            {"name": name, "password": password},
        )
        await session.execute(text(str(statement)))
        grant = await session.scalar(
            text("SELECT format('GRANT %I TO %I', CAST(:group AS text), CAST(:name AS text))"),
            {"group": group, "name": name},
        )
        await session.execute(text(str(grant)))
