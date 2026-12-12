"""Fixture-only recording of a second approval request after a refusal."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic_ai import DeferredToolRequests, DeferredToolResults, ToolDenied, models
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from .agent import Dependencies, make_agent, pause, resume, saved_history
from .executor import LedgerExecutor
from .models import Binding, Conflict, CreditArgs, Frozen, Policy, Request
from .store import Inbox


class CreditReview(Frozen):
    account: str
    request_id: str
    tool_call_id: str
    reviewer: str | None
    amount: int
    args_sha256: str
    note: str | None


class RevisionRecording(Frozen):
    prior: CreditReview
    pending: CreditReview
    effects_pending: int
    effects_after_approval: int
    approved_by: str


def _review(binding: Binding, reviewer: str | None, note: str | None) -> CreditReview:
    # Hash only the arguments for comparison. Decisions still bind the full call.
    args = json.dumps(
        binding.args.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return CreditReview(
        account=binding.args.account,
        request_id=binding.request_id,
        tool_call_id=binding.tool_call_id,
        reviewer=reviewer,
        amount=binding.args.amount,
        args_sha256=hashlib.sha256(args.encode()).hexdigest(),
        note=note,
    )


def _revise(inbox: Inbox, executor: LedgerExecutor, denied: Request) -> Request:
    first = denied.binding

    def revise(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not any(
            isinstance(part, ToolReturnPart) and part.tool_call_id == first.tool_call_id
            for message in messages
            for part in message.parts
        ):
            raise RuntimeError("The model did not receive the refusal")
        return ModelResponse(
            parts=[
                ToolCallPart(
                    "credit_account",
                    {"account": first.target, "amount": 3},
                    tool_call_id="credit-2",
                )
            ]
        )

    result = make_agent(first.args).run_sync(
        model=FunctionModel(revise),
        conversation_id=first.conversation_id,
        message_history=saved_history(denied),
        deferred_tool_results=DeferredToolResults(
            approvals={first.tool_call_id: ToolDenied()}
        ),
        deps=Dependencies(inbox, executor, Policy(), first.request_id),
    )
    if not isinstance(result.output, DeferredToolRequests) or result.output.calls:
        raise RuntimeError("Expected a second approval request")
    (call,) = result.output.approvals
    if call.tool_name != first.tool_name or call.tool_call_id == first.tool_call_id:
        raise RuntimeError("Expected a new credit call")
    binding = Binding(
        request_id="request-2",
        conversation_id=result.conversation_id,
        tool_call_id=call.tool_call_id,
        requester=first.requester,
        target=first.target,
        args=CreditArgs.model_validate(call.args_as_dict()),
        policy_version=first.policy_version,
        expires_at=first.expires_at,
    )
    return inbox.add(binding, result.all_messages_json().decode(), result.run_id)


def run_revision() -> RevisionRecording:
    """Run the two synthetic calls in an empty, temporary pair of databases."""
    with TemporaryDirectory() as tmp, models.override_allow_model_requests(False):
        inbox = Inbox(Path(tmp) / "inbox.sqlite", clock=lambda: 10)
        executor = LedgerExecutor(Path(tmp) / "executor.sqlite")
        first = pause(inbox, executor).binding
        note = "Receipt 8432 only supports a credit of three"
        denied = inbox.decide(
            first.request_id,
            principal="alice",
            key="refuse",
            expected_digest=first.digest(),
            approve=False,
            policy=Policy(),
            reason=note,
        )
        second = _revise(inbox, executor, denied).binding

        inbox = Inbox(inbox.path, clock=inbox.clock)
        pending = inbox.get(second.request_id)
        if note in pending.history_json or pending.execution != "none":
            raise RuntimeError("Unexpected history or execution for the revised call")
        (prior,) = inbox.prior_refusals(
            second.request_id, principal="bob", policy=Policy()
        )
        if prior.binding != first or prior.reason != note:
            raise RuntimeError("The reviewer lost the earlier refusal")
        try:
            resume(inbox, executor, second.request_id)
        except Conflict:
            pass
        else:
            raise RuntimeError("A pending call resumed without approval")
        before = executor.effect_count()
        inbox.decide(
            second.request_id,
            principal="bob",
            key="approve-revision",
            expected_digest=second.digest(),
            approve=True,
            policy=Policy(),
        )
        result = resume(inbox, executor, second.request_id)
        if (
            result.reviewer is None
            or result.receipt is None
            or result.receipt.amount != 3
            or inbox.get(first.request_id) != denied
        ):
            raise RuntimeError("Unexpected decision or credit outcome")
        return RevisionRecording(
            prior=_review(prior.binding, prior.reviewer, prior.reason),
            pending=_review(pending.binding, pending.reviewer, None),
            effects_pending=before,
            effects_after_approval=executor.effect_count(),
            approved_by=result.reviewer,
        )
