"""The PEP-login provisioning CLI — BC-01, spec 04 §18, ADR-085.

`provision_pep_login` itself runs against real Postgres in
`tests/integration/test_pep_db_role.py`, which provisions its logins through it. This is the
configuration parsing around it: a malformed `AGENTIAM_PEP_DB_LOGINS` must stop the migrate
step loudly, because the alternative is a PEP that boots and then cannot reach its ledger.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from agentiam_controlplane.db.roles import validate_login_name
from scripts import provision_db_roles
from scripts.provision_db_roles import parse_logins


class TestParseLogins:
    def test_pairs_are_read_in_order(self) -> None:
        assert parse_logins("pep_1=one, pep_conc_a=two") == {"pep_1": "one", "pep_conc_a": "two"}

    def test_a_password_may_contain_equals_signs(self) -> None:
        assert parse_logins("pep_1=a=b=c") == {"pep_1": "a=b=c"}

    def test_empty_and_blank_entries_are_skipped(self) -> None:
        assert parse_logins("") == {}
        assert parse_logins(" , pep_1=x ,") == {"pep_1": "x"}

    @pytest.mark.parametrize(
        ("raw", "fragment"),
        [
            ("pep_1", "no '=password'"),
            ("pep_1=", "empty password"),
            ("pep_1=a,pep_1=b", "twice"),
            ("pep-1=a", "lower-case identifier"),
            ("Pep1=a", "lower-case identifier"),
            ("agentiam_pep=a", "reserved"),
            ("postgres=a", "reserved"),
        ],
    )
    def test_a_malformed_entry_is_refused(self, raw: str, fragment: str) -> None:
        with pytest.raises(ValueError, match=fragment):
            parse_logins(raw)


class TestValidateLoginName:
    def test_a_name_too_long_for_postgres_is_refused(self) -> None:
        validate_login_name("p" * 63)
        with pytest.raises(ValueError):
            validate_login_name("p" * 64)

    def test_a_quote_cannot_reach_the_ddl(self) -> None:
        with pytest.raises(ValueError):
            validate_login_name('pep_1"; DROP ROLE agentiam; --')


class TestMain:
    def _provisioned(self, monkeypatch: pytest.MonkeyPatch, outcome: Exception | None) -> list[Any]:
        calls: list[Any] = []

        async def provision(database_url: str, logins: dict[str, str]) -> None:
            calls.append((database_url, dict(logins)))
            if outcome is not None:
                raise outcome

        monkeypatch.setattr(provision_db_roles, "provision", provision)
        return calls

    def test_it_provisions_what_the_environment_names(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        calls = self._provisioned(monkeypatch, None)
        monkeypatch.setenv(provision_db_roles.LOGINS_ENV, "pep_1=secret-one")
        code = provision_db_roles.main(["--database-url", "postgresql+asyncpg://o:o@h/d"])
        assert code == provision_db_roles.EXIT_OK
        assert calls == [("postgresql+asyncpg://o:o@h/d", {"pep_1": "secret-one"})]
        out = capsys.readouterr().out
        assert "pep_1" in out
        assert "secret-one" not in out

    def test_nothing_configured_is_not_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._provisioned(monkeypatch, None)
        monkeypatch.delenv(provision_db_roles.LOGINS_ENV, raising=False)
        assert provision_db_roles.main([]) == provision_db_roles.EXIT_OK
        assert calls == []

    def test_bad_configuration_and_a_dead_database_exit_differently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._provisioned(monkeypatch, None)
        monkeypatch.setenv(provision_db_roles.LOGINS_ENV, "pep-1=x")
        assert provision_db_roles.main([]) == provision_db_roles.EXIT_CONFIG

        self._provisioned(monkeypatch, OperationalError("connect", {}, OSError("refused")))
        monkeypatch.setenv(provision_db_roles.LOGINS_ENV, "pep_1=x")
        assert provision_db_roles.main([]) == provision_db_roles.EXIT_UNAVAILABLE

    def test_a_privileged_role_named_as_a_pep_is_a_configuration_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._provisioned(monkeypatch, ValueError("'agentiam' is a privileged role"))
        monkeypatch.setenv(provision_db_roles.LOGINS_ENV, "agentiam=x")
        assert provision_db_roles.main([]) == provision_db_roles.EXIT_CONFIG


class TestWitnessLogins:
    """Spec 14: a payment rail's witness gets its own login, from its own variable."""

    def _provisioned(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
        calls: dict[str, list[Any]] = {"pep": [], "witness": []}

        async def provision(database_url: str, logins: dict[str, str]) -> None:
            calls["pep"].append(dict(logins))

        async def provision_witnesses(database_url: str, logins: dict[str, str]) -> None:
            calls["witness"].append(dict(logins))

        monkeypatch.setattr(provision_db_roles, "provision", provision)
        monkeypatch.setattr(provision_db_roles, "provision_witnesses", provision_witnesses)
        return calls

    def test_witness_logins_come_from_their_own_variable(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        calls = self._provisioned(monkeypatch)
        monkeypatch.setenv(provision_db_roles.LOGINS_ENV, "pep_1=one")
        monkeypatch.setenv(provision_db_roles.WITNESS_LOGINS_ENV, "rail=two")
        assert provision_db_roles.main([]) == provision_db_roles.EXIT_OK
        assert calls == {"pep": [{"pep_1": "one"}], "witness": [{"rail": "two"}]}
        out = capsys.readouterr().out
        assert "rail" in out
        assert "two" not in out

    def test_witnesses_alone_provision_no_pep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._provisioned(monkeypatch)
        monkeypatch.delenv(provision_db_roles.LOGINS_ENV, raising=False)
        monkeypatch.setenv(provision_db_roles.WITNESS_LOGINS_ENV, "rail=two")
        assert provision_db_roles.main([]) == provision_db_roles.EXIT_OK
        assert calls == {"pep": [], "witness": [{"rail": "two"}]}

    def test_a_login_named_as_both_is_refused_before_anything_runs(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A witness that is also a PEP could claim the vouchers it was issued (spec 14 W1)."""
        calls = self._provisioned(monkeypatch)
        monkeypatch.setenv(provision_db_roles.LOGINS_ENV, "both=one")
        monkeypatch.setenv(provision_db_roles.WITNESS_LOGINS_ENV, "both=two")
        assert provision_db_roles.main([]) == provision_db_roles.EXIT_CONFIG
        assert calls == {"pep": [], "witness": []}
        assert "both" in capsys.readouterr().err

    def test_a_malformed_witness_entry_names_its_variable(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._provisioned(monkeypatch)
        monkeypatch.delenv(provision_db_roles.LOGINS_ENV, raising=False)
        monkeypatch.setenv(provision_db_roles.WITNESS_LOGINS_ENV, "rail")
        assert provision_db_roles.main([]) == provision_db_roles.EXIT_CONFIG
        assert provision_db_roles.WITNESS_LOGINS_ENV in capsys.readouterr().err
