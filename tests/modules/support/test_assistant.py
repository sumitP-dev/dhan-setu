"""The AI support assistant, with a fake Managed Agents backend: no network.

The fake plays a scripted session: each time it gets a user.message it emits that turn's
events; each tool result it gets lets the next part of the turn run.
"""

import asyncio
import itertools
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.support.assistant.agent import (
    SYSTEM_PROMPT,
    TOOL_HAND_OVER,
    TOOL_PAYMENT_STATUS,
    TOOL_RECHECK_BILL,
    TOOLS,
    agent_params,
)
from app.modules.support.assistant.runner import SupportAssistant
from app.modules.support.models import SupportTicket
from tests.helpers import (
    FakeRedis,
    add_saved_card,
    bearer,
    make_payment,
    make_settings,
    register,
    register_admin,
    register_kyc_verified,
)
from tests.modules.bbps.test_bbps import pay_by_upi

if TYPE_CHECKING:
    from app.modules.payments.gateway.fake import FakePaymentGateway

TICKETS = "/api/v1/support/tickets"
ADMIN_TICKETS = "/api/v1/admin/support/tickets"
Headers = dict[str, str]

_ids = itertools.count(1)


def ev(type_: str, **fields: Any) -> SimpleNamespace:
    return SimpleNamespace(id=f"sevt_{next(_ids)}", type=type_, **fields)


def say(text: str) -> SimpleNamespace:
    return ev("agent.message", content=[SimpleNamespace(type="text", text=text)])


def call(name: str, permission: str = "allow", **tool_input: Any) -> SimpleNamespace:
    return ev("agent.custom_tool_use", name=name, input=tool_input, evaluated_permission=permission)


def idle(stop: str = "end_turn", **extra: Any) -> SimpleNamespace:
    return ev("session.status_idle", stop_reason=SimpleNamespace(type=stop), **extra)


# A turn is a list of steps; each step is the events to emit, then the turn waits for a
# tool result (if the step ends with a tool call) before the next step.
Turn = list[list[SimpleNamespace]]


class FakeBackend:
    def __init__(self) -> None:
        self.sessions: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.log: list[SimpleNamespace] = []
        self.turns: list[Turn] = []
        self._steps: list[list[SimpleNamespace]] = []
        self._new = asyncio.Event()
        self.fail_send = False

    def script(self, *turns: Turn) -> None:
        self.turns.extend(turns)

    async def create_session(self, *, title: str, metadata: dict[str, str]) -> str:
        session_id = f"sesn_{len(self.sessions) + 1}"
        self.sessions.append(session_id)
        return session_id

    async def send(self, session_id: str, events: Sequence[dict[str, Any]]) -> None:
        if self.fail_send:
            raise RuntimeError("network down")
        for event in events:
            self.sent.append(event)
            if event["type"] == "user.message":
                self.log.append(ev("user.message"))
                self._steps = list(self.turns.pop(0))
                self._next_step()
            elif event["type"] in ("user.custom_tool_result", "user.tool_confirmation"):
                if event["type"] == "user.custom_tool_result":
                    self.log.append(
                        ev(
                            "user.custom_tool_result",
                            custom_tool_use_id=event["custom_tool_use_id"],
                        )
                    )
                self._next_step()

    def _next_step(self) -> None:
        if self._steps:
            self.log.extend(self._steps.pop(0))
            self._new.set()

    def results(self) -> list[dict[str, Any]]:
        return [e for e in self.sent if e["type"] == "user.custom_tool_result"]

    async def history(self, session_id: str) -> list[Any]:
        return list(self.log)

    @asynccontextmanager
    async def _stream(self) -> AsyncIterator[AsyncIterator[Any]]:
        start = len(self.log)

        async def events() -> AsyncIterator[Any]:
            position = start
            while True:
                while position < len(self.log):
                    yield self.log[position]
                    position += 1
                self._new.clear()
                await self._new.wait()

        yield events()

    def stream(self, session_id: str) -> Any:
        return self._stream()

    async def aclose(self) -> None:
        pass


@pytest.fixture
def settings() -> Settings:
    return make_settings(
        support_ai_enabled=True,
        anthropic_api_key="sk-ant-test",
        support_agent_id="agent_test",
        support_environment_id="env_test",
        support_ai_max_turns=3,
        support_ai_turn_timeout_seconds=60,
    )


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def assistant(app: FastAPI, backend: FakeBackend, fake_redis: FakeRedis) -> SupportAssistant:
    assistant = SupportAssistant(
        session_factory=app.state.session_factory,
        backend=backend,
        redis=fake_redis,  # type: ignore[arg-type]
        gateway=app.state.payment_gateway,
        bbps_provider=app.state.bbps_provider,
        settings=app.state.settings,
    )
    app.state.support_assistant = assistant
    return assistant


@pytest.fixture
async def asha(client: AsyncClient) -> Headers:
    body = await register(client)
    return bearer(body["tokens"]["access_token"])


async def start_chat(
    client: AsyncClient, headers: Headers, message: str = "How long do refunds take?", **extra: Any
) -> dict[str, Any]:
    response = await client.post(
        TICKETS, headers=headers, json={"category": "payment", "message": message, **extra}
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def messages(client: AsyncClient, headers: Headers, ticket_id: str) -> list[dict[str, Any]]:
    response = await client.get(f"{TICKETS}/{ticket_id}/messages", headers=headers)
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


async def ticket(client: AsyncClient, headers: Headers, ticket_id: str) -> dict[str, Any]:
    response = await client.get(f"{TICKETS}/{ticket_id}", headers=headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def row(db_session: AsyncSession, ticket_id: str) -> SupportTicket:
    db_session.expire_all()
    found = await db_session.scalar(
        select(SupportTicket).where(SupportTicket.id == uuid.UUID(ticket_id))
    )
    assert found is not None
    return found


# ---- The agent definition


def test_agent_definition() -> None:
    params = agent_params()
    assert params["model"] == {"id": "claude-opus-5-5", "effort": "low"}
    names = {tool["name"] for tool in TOOLS}
    assert names == {TOOL_PAYMENT_STATUS, TOOL_RECHECK_BILL, TOOL_HAND_OVER}
    # Only our own tools: no shell, files or web.
    assert all(tool["type"] == "custom" for tool in params["tools"])
    assert "Never ask for" in SYSTEM_PROMPT
    assert "{" not in SYSTEM_PROMPT  # every placeholder filled


def test_settings_need_the_ids() -> None:
    with pytest.raises(ValueError, match="SUPPORT_AGENT_ID"):
        make_settings(support_ai_enabled=True, anthropic_api_key="sk-ant-test")


# ---- Answering


async def test_the_assistant_answers_first(
    client: AsyncClient,
    asha: Headers,
    backend: FakeBackend,
    assistant: SupportAssistant,
    db_session: AsyncSession,
) -> None:
    backend.script([[say("Refunds take 5-7 working days to show."), idle()]])

    created = await start_chat(client, asha)
    ticket_id = created["ticket"]["id"]
    assert created["ticket"]["handler"] == "ai"

    items = await messages(client, asha, ticket_id)
    assert [(m["sender"], m["body"]) for m in items] == [
        ("customer", "How long do refunds take?"),
        ("assistant", "Refunds take 5-7 working days to show."),
    ]
    # The first message carries the app's facts as a system message, not customer text.
    user_message, context = backend.sent[:2]
    assert user_message["content"][0]["text"] == "How long do refunds take?"
    assert context["type"] == "system.message"
    assert '"payment_linked": false' in context["content"][0]["text"]
    assert "Asha" in context["content"][0]["text"]

    saved = await row(db_session, ticket_id)
    assert (saved.ai_session_id, saved.ai_turn_open, saved.ai_turns) == ("sesn_1", False, 1)
    assert (await ticket(client, asha, ticket_id))["status"] == "waiting_on_customer"


async def test_one_session_per_chat(
    client: AsyncClient, asha: Headers, backend: FakeBackend, assistant: SupportAssistant
) -> None:
    backend.script([[say("Hello!"), idle()]], [[say("Sure."), idle()]])
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]

    response = await client.post(
        f"{TICKETS}/{ticket_id}/messages", headers=asha, json={"body": "Thanks"}
    )
    assert response.status_code == 201

    assert backend.sessions == ["sesn_1"]
    # Only the first message has the app's facts.
    assert [e["type"] for e in backend.sent] == ["user.message", "system.message", "user.message"]
    bodies = [m["body"] for m in await messages(client, asha, ticket_id)]
    assert bodies == ["How long do refunds take?", "Hello!", "Thanks", "Sure."]


async def test_card_numbers_never_reach_the_assistant(
    client: AsyncClient, asha: Headers, backend: FakeBackend, assistant: SupportAssistant
) -> None:
    backend.script([[say("Please don't share card numbers. 4111 1111 1111 1111"), idle()]])
    ticket_id = (await start_chat(client, asha, message="My card 4111111111111111 failed"))[
        "ticket"
    ]["id"]

    assert "4111" not in backend.sent[0]["content"][0]["text"]
    reply = (await messages(client, asha, ticket_id))[-1]
    assert "4111" not in reply["body"]


async def test_without_the_assistant_people_answer(
    client: AsyncClient, asha: Headers, app: FastAPI, backend: FakeBackend
) -> None:
    app.state.support_assistant = None
    app.state.settings.support_ai_enabled = False
    created = await start_chat(client, asha)
    assert created["ticket"]["handler"] == "human"
    assert backend.sent == []


# ---- Tools


async def test_payment_status_tool(
    client: AsyncClient, app: FastAPI, backend: FakeBackend, assistant: SupportAssistant
) -> None:
    body = await register_kyc_verified(client, app)
    headers = bearer(body["tokens"]["access_token"])
    gateway: FakePaymentGateway = app.state.payment_gateway
    card = await add_saved_card(client, headers, gateway)
    payment = await make_payment(client, headers, gateway, card, outcome="failed")
    backend.script(
        [[call(TOOL_PAYMENT_STATUS)], [say("That payment failed, so no money was taken."), idle()]]
    )

    created = await start_chat(client, headers, message="Did it go?", payment_id=payment["id"])

    [result] = backend.results()
    assert result["is_error"] is False
    text = result["content"][0]["text"]
    assert '"status": "failed"' in text
    assert "₹500.00" in text
    assert card["last4"] in text
    assert "No money was taken" in text
    assert '"payment_linked": true' in backend.sent[1]["content"][0]["text"]
    replies = await messages(client, headers, created["ticket"]["id"])
    assert replies[-1]["body"] == "That payment failed, so no money was taken."


async def test_tools_need_a_linked_payment(
    client: AsyncClient, asha: Headers, backend: FakeBackend, assistant: SupportAssistant
) -> None:
    backend.script(
        [
            [call(TOOL_PAYMENT_STATUS)],
            [call(TOOL_RECHECK_BILL)],
            [say("Open the payment in History and tap Get help."), idle()],
        ]
    )
    await start_chat(client, asha)

    first, second = backend.results()
    assert first["is_error"] is True
    assert first["content"][0]["text"] == "No payment is linked to this chat."
    assert second["is_error"] is True


async def test_recheck_bill_tool(
    client: AsyncClient, app: FastAPI, backend: FakeBackend, assistant: SupportAssistant
) -> None:
    body = await register_kyc_verified(client, app)
    headers = bearer(body["tokens"]["access_token"])
    paid = await pay_by_upi(client, headers, app.state.payment_gateway)
    backend.script([[call(TOOL_RECHECK_BILL)], [say("Your bill is paid."), idle()]])

    await start_chat(client, headers, message="Is my bill paid?", payment_id=paid["payment"]["id"])

    [result] = backend.results()
    assert result["is_error"] is False
    text = result["content"][0]["text"]
    assert "already finished" in text
    assert '"status": "success"' in text
    assert paid["bbps_txn_ref"] in text


async def test_recheck_needs_a_bill(
    client: AsyncClient, app: FastAPI, backend: FakeBackend, assistant: SupportAssistant
) -> None:
    body = await register_kyc_verified(client, app)
    headers = bearer(body["tokens"]["access_token"])
    gateway: FakePaymentGateway = app.state.payment_gateway
    card = await add_saved_card(client, headers, gateway)
    payment = await make_payment(client, headers, gateway, card)
    backend.script([[call(TOOL_RECHECK_BILL)], [say("That wasn't a bill."), idle()]])

    await start_chat(client, headers, payment_id=payment["id"])

    [result] = backend.results()
    assert (result["is_error"], result["content"][0]["text"]) == (
        True,
        "The linked payment didn't pay a bill.",
    )


async def test_calls_needing_approval_are_denied(
    client: AsyncClient, asha: Headers, backend: FakeBackend, assistant: SupportAssistant
) -> None:
    backend.script([[call(TOOL_PAYMENT_STATUS, permission="ask")], [say("OK"), idle()]])
    await start_chat(client, asha)

    [confirmation] = [e for e in backend.sent if e["type"] == "user.tool_confirmation"]
    assert confirmation["result"] == "deny"
    assert backend.results() == []


# ---- Handing over


async def test_assistant_hands_over(
    client: AsyncClient,
    app: FastAPI,
    asha: Headers,
    backend: FakeBackend,
    assistant: SupportAssistant,
    db_session: AsyncSession,
) -> None:
    backend.script(
        [
            [
                call(
                    TOOL_HAND_OVER,
                    reason="refund_or_dispute",
                    summary="Wants a refund for card 4111111111111111.",
                )
            ],
            [say("This text is never shown."), idle()],
        ]
    )
    ticket_id = (await start_chat(client, asha, message="I want my money back"))["ticket"]["id"]

    found = await ticket(client, asha, ticket_id)
    assert (found["handler"], found["status"]) == ("human", "open")
    items = await messages(client, asha, ticket_id)
    assert [m["sender"] for m in items] == ["customer", "system"]
    assert "support team" in items[-1]["body"]

    saved = await row(db_session, ticket_id)
    assert saved.handover_reason == "refund_or_dispute"
    assert saved.handover_note is not None
    assert "4111" not in saved.handover_note

    _, admin_headers = await register_admin(client, app)
    detail = (await client.get(f"{ADMIN_TICKETS}/{ticket_id}", headers=admin_headers)).json()
    assert detail["handover_reason"] == "refund_or_dispute"
    assert detail["handover_note"].startswith("Wants a refund")

    # Later messages go to people, not the assistant.
    sent_before = len(backend.sent)
    await client.post(f"{TICKETS}/{ticket_id}/messages", headers=asha, json={"body": "Hello?"})
    assert len(backend.sent) == sent_before


async def test_customer_asks_for_a_person(
    client: AsyncClient,
    asha: Headers,
    backend: FakeBackend,
    assistant: SupportAssistant,
    db_session: AsyncSession,
) -> None:
    backend.script([[say("Hi!"), idle()]])
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]

    response = await client.post(f"{TICKETS}/{ticket_id}/handover", headers=asha)
    assert response.status_code == 200
    assert response.json()["handler"] == "human"
    assert (await row(db_session, ticket_id)).handover_reason == "customer_asked"
    # Asking twice adds nothing.
    await client.post(f"{TICKETS}/{ticket_id}/handover", headers=asha)
    senders = [m["sender"] for m in await messages(client, asha, ticket_id)]
    assert senders == ["customer", "assistant", "system"]


async def test_admin_reply_takes_over(
    client: AsyncClient,
    app: FastAPI,
    asha: Headers,
    backend: FakeBackend,
    assistant: SupportAssistant,
    db_session: AsyncSession,
) -> None:
    backend.script([[say("Hi!"), idle()]])
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]
    _, admin_headers = await register_admin(client, app)

    response = await client.post(
        f"{ADMIN_TICKETS}/{ticket_id}/messages", headers=admin_headers, json={"body": "I'm here"}
    )
    assert response.status_code == 201
    saved = await row(db_session, ticket_id)
    assert (saved.handler, saved.handover_reason) == ("human", "taken_over")


@pytest.mark.parametrize(
    ("ending", "reason"),
    [
        (idle("refusal"), "assistant_declined"),
        (idle("end_turn", stop_details=SimpleNamespace(type="refusal")), "assistant_declined"),
        (idle("budget_reached"), "assistant_unavailable"),
        (idle("retries_exhausted"), "assistant_unavailable"),
        (ev("session.status_terminated"), "assistant_unavailable"),
    ],
)
async def test_failed_turns_go_to_a_person(
    client: AsyncClient,
    asha: Headers,
    backend: FakeBackend,
    assistant: SupportAssistant,
    db_session: AsyncSession,
    ending: SimpleNamespace,
    reason: str,
) -> None:
    backend.script([[ending]])
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]

    saved = await row(db_session, ticket_id)
    assert (saved.handler, saved.handover_reason, saved.ai_turn_open) == ("human", reason, False)


async def test_api_failure_goes_to_a_person(
    client: AsyncClient,
    asha: Headers,
    backend: FakeBackend,
    assistant: SupportAssistant,
    db_session: AsyncSession,
) -> None:
    backend.fail_send = True
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]

    saved = await row(db_session, ticket_id)
    assert (saved.handler, saved.handover_reason) == ("human", "assistant_unavailable")
    senders = [m["sender"] for m in await messages(client, asha, ticket_id)]
    assert senders == ["customer", "system"]


async def test_turn_limit(
    client: AsyncClient,
    asha: Headers,
    backend: FakeBackend,
    assistant: SupportAssistant,
    db_session: AsyncSession,
) -> None:
    backend.script(*([[say("Answer"), idle()]] for _ in range(3)))
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]
    for text in ("Two", "Three", "Four"):
        await client.post(f"{TICKETS}/{ticket_id}/messages", headers=asha, json={"body": text})

    saved = await row(db_session, ticket_id)
    assert (saved.ai_turns, saved.handler, saved.handover_reason) == (3, "human", "turn_limit")


# ---- Background job


async def test_job_finishes_cut_short_replies(
    client: AsyncClient,
    asha: Headers,
    app: FastAPI,
    backend: FakeBackend,
    assistant: SupportAssistant,
    db_session: AsyncSession,
) -> None:
    # The app restarted before it could answer: nobody started the reply.
    app.state.support_assistant = None
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]
    assert backend.sent == []
    await _age(db_session, ticket_id)

    backend.script([[say("Sorry for the wait."), idle()]])
    await assistant.run_pending()

    assert (await messages(client, asha, ticket_id))[-1]["body"] == "Sorry for the wait."
    # Nothing left to do.
    await _age(db_session, ticket_id)
    await assistant.run_pending()
    assert len([e for e in backend.sent if e["type"] == "user.message"]) == 1


async def test_job_resumes_an_open_reply_without_duplicates(
    client: AsyncClient,
    asha: Headers,
    app: FastAPI,
    backend: FakeBackend,
    assistant: SupportAssistant,
    db_session: AsyncSession,
) -> None:
    # The reply started, then the process stopped while the assistant was still writing.
    backend.script([[say("Checking."), call(TOOL_PAYMENT_STATUS)]])
    follow: Callable[..., Any] = assistant._follow

    async def cut_short(*args: Any, **kwargs: Any) -> Any:
        return await asyncio.wait_for(follow(*args, **kwargs), timeout=0.2)

    assistant._follow = cut_short  # type: ignore[method-assign]
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]
    assistant._follow = follow  # type: ignore[method-assign]
    assert (await row(db_session, ticket_id)).ai_turn_open
    # Meanwhile the session finished the reply.
    backend.log.extend([say("Done."), idle()])

    await _age(db_session, ticket_id)
    await assistant.run_pending()

    bodies = [m["body"] for m in await messages(client, asha, ticket_id)]
    assert bodies.count("Checking.") == 1
    assert bodies[-1] == "Done."
    assert not (await row(db_session, ticket_id)).ai_turn_open


async def test_job_hands_over_replies_stuck_too_long(
    client: AsyncClient,
    asha: Headers,
    backend: FakeBackend,
    assistant: SupportAssistant,
    db_session: AsyncSession,
) -> None:
    backend.script([[say("Hi"), idle()]])
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]
    await db_session.execute(
        update(SupportTicket)
        .where(SupportTicket.id == uuid.UUID(ticket_id))
        .values(ai_turn_open=True)
    )
    await db_session.commit()
    await _age(db_session, ticket_id, minutes=60)

    await assistant.run_pending()

    saved = await row(db_session, ticket_id)
    assert (saved.handler, saved.handover_reason) == ("human", "assistant_unavailable")


async def _age(db_session: AsyncSession, ticket_id: str, minutes: int = 2) -> None:
    from datetime import timedelta  # noqa: PLC0415

    from app.core.database import utcnow  # noqa: PLC0415

    await db_session.execute(
        update(SupportTicket)
        .where(SupportTicket.id == uuid.UUID(ticket_id))
        .values(updated_at=utcnow() - timedelta(minutes=minutes))
    )
    await db_session.commit()
