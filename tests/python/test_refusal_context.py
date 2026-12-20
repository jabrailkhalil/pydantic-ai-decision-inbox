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


@pytest.mark.parametrize("target", ["demo-account", "acct-42"])
def test_credit_alias_shares_only_the_review_note(tmp_path: Path, target: str) -> None:
    class AccountPolicy(Policy):
        def refusal_key(self, binding: Binding) -> tuple[str, str]:
            if binding.tool_name == "grant_credit" and binding.target in {
                "demo-account",
                "acct-42",
            }:
                return ("credit_account", "demo-account")
            return super().refusal_key(binding)

    inbox = Inbox(tmp_path / "inbox.sqlite", clock=lambda: 1)
    first = propose(inbox, "original")
    inbox.decide(
        "original",
        principal="alice",
        key="refuse",
        expected_digest=first.digest(),
        approve=False,
        policy=Policy(),
        reason="Check the receipt",
    )
    retry = Binding(
        request_id="retry",
        conversation_id=first.conversation_id,
        tool_call_id="call-2",
        tool_name="grant_credit",
        requester=first.requester,
        target=target,
        args=CreditArgs(account=target, amount=3),
        policy_version=first.policy_version,
        expires_at=first.expires_at,
    )
    inbox.add(retry, "[]", "run-2")
    tools = frozenset({"credit_account", "grant_credit"})
    targets = frozenset({"demo-account", "acct-42"})
    exact = Policy(review_tools=tools, targets=targets)
    assert not inbox.prior_refusals("retry", principal="bob", policy=exact)

    policy = AccountPolicy(review_tools=tools, targets=targets)
    (prior,) = inbox.prior_refusals("retry", principal="bob", policy=policy)
    assert (prior.binding, prior.reviewer, prior.reason) == (
        first,
        "alice",
        "Check the receipt",
    )
    restricted = AccountPolicy(
        review_tools=frozenset({"grant_credit"}), targets=targets
    )
    assert not inbox.prior_refusals("retry", principal="bob", policy=restricted)
    with pytest.raises(NotAuthorized):
        inbox.prior_refusals("retry", principal="bob", policy=Policy(targets=targets))
    with pytest.raises(NotAuthorized):
        inbox.decide(
            "retry",
            principal="bob",
            key="try-approve",
            expected_digest=retry.digest(),
            approve=True,
            policy=policy,
        )
    request = inbox.get("retry")
    assert request.binding == retry
    assert (request.decision, request.execution) == ("pending", "none")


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
