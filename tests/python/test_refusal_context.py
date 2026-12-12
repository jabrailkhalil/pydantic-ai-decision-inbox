from pathlib import Path

import pytest

from pydantic_ai_decision_inbox import Binding, CreditArgs, Inbox, Policy
from pydantic_ai_decision_inbox.models import Conflict, NotAuthorized


def propose(
    inbox: Inbox,
    name: str,
    *,
    conversation: str = "thread",
    requester: str = "requester",
    target: str = "demo-account",
    version: str = "v1",
) -> Binding:
    binding = Binding(
        request_id=name,
        conversation_id=conversation,
        tool_call_id=f"call-{name}",
        requester=requester,
        target=target,
        args=CreditArgs(account=target, amount=5),
        policy_version=version,
        expires_at=100,
    )
    inbox.add(binding, "[]", f"run-{name}")
    return binding


def test_refusal_precedes_proposal_and_same_key_cannot_rewrite_note(
    tmp_path: Path,
) -> None:
    inbox = Inbox(tmp_path / "inbox.sqlite", clock=lambda: 1)
    first = propose(inbox, "original")
    propose(inbox, "already-open")
    decision = dict(
        principal="alice",
        key="refuse",
        expected_digest=first.digest(),
        approve=False,
        policy=Policy(),
    )
    original = inbox.decide("original", **decision, reason="Private review note")
    assert "Private review note" not in original.model_dump_json()
    assert (
        inbox.decide("original", **decision, reason="Private review note") == original
    )
    with pytest.raises(Conflict):
        inbox.decide("original", **decision, reason="A different reason")
    with pytest.raises(Conflict):
        inbox.decide("original", **decision)

    propose(inbox, "later")
    reopened = Inbox(inbox.path, clock=inbox.clock)
    assert not reopened.prior_refusals("already-open", principal="bob", policy=Policy())
    with pytest.raises(NotAuthorized):
        reopened.prior_refusals("later", principal="mallory", policy=Policy())
    (prior,) = reopened.prior_refusals("later", principal="bob", policy=Policy())
    assert prior.binding == first
    assert (prior.reviewer, prior.reason) == ("alice", "Private review note")


@pytest.mark.parametrize(
    "change",
    [
        {"conversation": "other-thread"},
        {"requester": "other-requester"},
        {"target": "other-account"},
        {"version": "v2"},
    ],
)
def test_another_scope_never_inherits_a_refusal(
    tmp_path: Path, change: dict[str, str]
) -> None:
    inbox = Inbox(tmp_path / "inbox.sqlite", clock=lambda: 1)
    first = propose(inbox, "first")
    inbox.decide(
        "first",
        principal="alice",
        key="refuse",
        expected_digest=first.digest(),
        approve=False,
        policy=Policy(),
        reason="Not visible outside this review",
    )
    current = propose(inbox, "second", **change)
    policy = Policy(
        version=current.policy_version,
        requesters=frozenset({first.requester, current.requester}),
        targets=frozenset({first.target, current.target}),
    )
    assert not inbox.prior_refusals("second", principal="bob", policy=policy)


@pytest.mark.parametrize(
    ("approve", "reason"), [(True, "no"), (False, "  "), (False, "x" * 501)]
)
def test_invalid_refusal_note_preserves_pending_request(
    tmp_path: Path, approve: bool, reason: str
) -> None:
    inbox = Inbox(tmp_path / "inbox.sqlite", clock=lambda: 1)
    first = propose(inbox, "first")
    with pytest.raises(ValueError):
        inbox.decide(
            "first",
            principal="alice",
            key="review",
            expected_digest=first.digest(),
            approve=approve,
            policy=Policy(),
            reason=reason,
        )
    assert inbox.get("first").decision == "pending"


def test_upgrade_preserves_existing_denial_and_decision_key(tmp_path: Path) -> None:
    inbox = Inbox(tmp_path / "inbox.sqlite", clock=lambda: 1)
    first = propose(inbox, "first")
    decision = dict(
        principal="alice",
        key="refuse",
        expected_digest=first.digest(),
        approve=False,
        policy=Policy(),
    )
    original = inbox.decide("first", **decision)
    with inbox.connection() as db:
        # Restore the original two-table layout without touching the old rows.
        db.execute("DROP TABLE IF EXISTS review_events")
    upgraded = Inbox(inbox.path, clock=inbox.clock)
    assert upgraded.decide("first", **decision) == original
    propose(upgraded, "later")
    (prior,) = upgraded.prior_refusals("later", principal="bob", policy=Policy())
    assert prior.binding == first
    assert prior.reason is None
