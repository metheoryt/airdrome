from datetime import UTC, datetime

import pytest
from sqlalchemy.exc import IntegrityError

from airdrome.enums import DecisionOrigin, Verdict, VerdictTarget
from airdrome.models import AliasReject, WantedVerdict


T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _verdict(kind: VerdictTarget, key: str) -> WantedVerdict:
    """A verdict row on `key` (no track or alias needs to exist: there are no FKs)."""
    return WantedVerdict(kind=kind, key=key, verdict=Verdict.WANTED, decided_at=T0, origin=DecisionOrigin.MCP)


def test_one_verdict_per_target(session):
    """(kind, key) is unique; the same key text under the other kind is another target."""
    session.add_all(
        [_verdict(VerdictTarget.TRACK, '["t",null,null]'), _verdict(VerdictTarget.ALIAS, '["t",null,null]')]
    )
    session.flush()

    session.add(_verdict(VerdictTarget.TRACK, '["t",null,null]'))
    with pytest.raises(IntegrityError):
        session.flush()


def test_one_reject_per_alias_key(session):
    session.add(AliasReject(key='["a","b",null]', decided_at=T0, origin=DecisionOrigin.MCP))
    session.flush()

    session.add(AliasReject(key='["a","b",null]', decided_at=T0, origin=DecisionOrigin.MCP))
    with pytest.raises(IntegrityError):
        session.flush()
