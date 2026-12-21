"""Runs the AI assistant's replies, outside the request that saved the customer's message.

For each chat that the assistant handles:
1. Its unread customer messages go to the chat's Managed Agents session (one per chat).
2. The session's events are followed until the reply is finished: each `agent.message`
   is stored as an "assistant" message (once: the event id is its client_message_id), and
   each tool call is run here and answered.
3. Anything that goes wrong (the API fails, the model declines, the spend cap or the turn
   limit is reached) hands the chat to a person, so no customer is left without an answer.

A Redis lock lets one reply per chat run at a time; messages that arrive meanwhile are
picked up by the same run. A background job finishes replies a restart cut short.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

from anthropic import APIError
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.enums import SupportHandler
from app.core.config import Settings
from app.core.database import utcnow
from app.modules.bbps.provider import BbpsProvider
from app.modules.payments.gateway import PaymentGateway
from app.modules.support.assistant.agent import (
    TOOL_HAND_OVER,
    TOOL_PAYMENT_STATUS,
    TOOL_RECHECK_BILL,
)
from app.modules.support.assistant.backend import AssistantBackend
from app.modules.support.assistant.tools import SupportTools, ToolError
from app.modules.support.repository import SupportRepository
from app.modules.support.service import SupportService
from app.modules.users.models import User

logger = logging.getLogger(__name__)

TurnEnd = Literal["done", "handed_over", "taken_over", "declined", "budget", "terminated"]

# A run answers this many rounds of new messages before leaving the rest to the job.
MAX_ROUNDS_PER_RUN = 5
# Chats untouched this long, with a message waiting or a reply open, are picked up again.
RETRY_AFTER = timedelta(seconds=30)


@dataclass(slots=True)
class _Turn:
    """What has been seen of the session's events while following one reply."""

    seen: set[str]
    closed: set[str]  # tool calls that have a result
    # Idle events in the history before the latest user.message belong to earlier replies.
    history_cutoff: int = 0


async def _chain(history: Iterable[Any], stream: AsyncIterator[Any]) -> AsyncIterator[Any]:
    for event in history:
        yield event
    async for event in stream:
        yield event


def _text(event: Any) -> str:
    return "".join(
        block.text for block in getattr(event, "content", None) or [] if block.type == "text"
    )


class SupportAssistant:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        backend: AssistantBackend,
        redis: Redis,
        gateway: PaymentGateway,
        bbps_provider: BbpsProvider,
        settings: Settings,
    ) -> None:
        self._session_factory = session_factory
        self._backend = backend
        self._redis = redis
        self._gateway = gateway
        self._bbps_provider = bbps_provider
        self._settings = settings

    # ---- Entry points

    async def reply(self, ticket_id: uuid.UUID) -> None:
        """Answer the chat's unread messages. Never raises: on failure a person gets it."""
        lock = f"support_ai:{ticket_id}"
        lock_seconds = self._settings.support_ai_turn_timeout_seconds * MAX_ROUNDS_PER_RUN + 60
        if not await self._redis.set(lock, "1", ex=lock_seconds, nx=True):
            return  # a run is going; it picks up the new message too
        try:
            for _ in range(MAX_ROUNDS_PER_RUN):
                if not await self._round(ticket_id):
                    break
        except Exception:
            logger.exception("Support assistant failed on chat %s", ticket_id)
            await self._hand_over(ticket_id, "assistant_unavailable")
        finally:
            await self._redis.delete(lock)

    async def run_pending(self) -> None:
        """Background job: answer chats whose reply never started or was cut short."""
        now = utcnow()
        stale_before = now - timedelta(seconds=self._settings.support_ai_turn_timeout_seconds * 3)
        async with self._session_factory() as session:
            work = await SupportRepository(session).assistant_work(
                changed_before=now - RETRY_AFTER, limit=20
            )
        for ticket_id, turn_open, updated_at in work:
            if turn_open and updated_at < stale_before:
                # Tried for a long time already: a person takes over.
                await self._hand_over(ticket_id, "assistant_unavailable")
            else:
                await self.reply(ticket_id)

    # ---- One round: send what's unread, follow the reply

    async def _round(self, ticket_id: uuid.UUID) -> bool:
        """True if a reply was finished (there may be more to answer)."""
        async with self._session_factory() as session:
            service = self._service(session)
            ticket = await service.assistant_ticket(ticket_id)
            if ticket.handler is not SupportHandler.AI:
                return False
            if ticket.ai_turn_open and ticket.ai_session_id:
                session_id = ticket.ai_session_id  # finish the reply a restart cut short
                events: list[dict[str, Any]] = []
                read_up_to = ticket.ai_seen_seq
            else:
                pending = await service.assistant_pending(ticket)
                if not pending:
                    return False
                if ticket.ai_turns >= self._settings.support_ai_max_turns:
                    await service.hand_over(ticket_id, "turn_limit")
                    await session.commit()
                    return False
                events = [
                    {
                        "type": "user.message",
                        "content": [{"type": "text", "text": "\n\n".join(m.body for m in pending)}],
                    }
                ]
                if ticket.ai_session_id is None:
                    events.append(await self._context(session, ticket))
                session_id = ticket.ai_session_id or await self._backend.create_session(
                    title=f"Support chat {ticket.id}", metadata={"ticket_id": str(ticket.id)}
                )
                read_up_to = pending[-1].seq
                if not await service.begin_assistant_turn(
                    ticket_id, session_id=session_id, read_up_to=read_up_to
                ):
                    return False
                await session.commit()

        if events:
            await self._backend.send(session_id, events)
        try:
            async with asyncio.timeout(self._settings.support_ai_turn_timeout_seconds):
                end = await self._follow(ticket_id, session_id)
        except TimeoutError:
            logger.warning("Support assistant reply on chat %s timed out", ticket_id)
            return False  # still open: the job tries again
        await self._finish(ticket_id, end)
        return end == "done"

    async def _finish(self, ticket_id: uuid.UUID, end: TurnEnd) -> None:
        if end == "done":
            async with self._session_factory() as session:
                await self._service(session).end_assistant_turn(ticket_id)
                await session.commit()
        elif end == "declined":
            await self._hand_over(ticket_id, "assistant_declined")
        elif end in ("budget", "terminated"):
            await self._hand_over(ticket_id, "assistant_unavailable")
        # handed_over / taken_over: a person has the chat already.

    # ---- Following the session's events

    async def _follow(self, ticket_id: uuid.UUID, session_id: str) -> TurnEnd:
        turn = _Turn(seen=set(), closed=set())
        while True:
            try:
                async with self._backend.stream(session_id) as stream:
                    # Open the stream first, then read the history, so nothing falls between.
                    history = await self._backend.history(session_id)
                    turn.history_cutoff = max(
                        (i for i, e in enumerate(history) if e.type == "user.message"),
                        default=-1,
                    )
                    for event in history:
                        self._note_result(event, turn)
                    index = 0
                    async for event in _chain(history, stream):
                        in_history = index < len(history)
                        index += 1
                        end = await self._handle(
                            ticket_id,
                            session_id,
                            event,
                            turn,
                            early=in_history and index - 1 < turn.history_cutoff,
                        )
                        if end is not None:
                            return end
            except APIError as error:
                status = getattr(error, "status_code", None) or 500
                if 400 <= status < 500 and status not in (408, 409, 429):  # noqa: PLR2004
                    raise
                logger.warning("Support assistant stream failed, reconnecting: %s", error)
            await asyncio.sleep(1)  # the stream ended early or failed: reconnect

    @staticmethod
    def _note_result(event: Any, turn: _Turn) -> None:
        if event.type == "user.custom_tool_result":
            turn.closed.add(event.custom_tool_use_id)

    async def _handle(  # noqa: PLR0911  (one branch per event type)
        self, ticket_id: uuid.UUID, session_id: str, event: Any, turn: _Turn, *, early: bool
    ) -> TurnEnd | None:
        if event.id in turn.seen:
            return None
        turn.seen.add(event.id)
        self._note_result(event, turn)
        if early:
            return None  # an earlier reply's event, handled back then

        if event.type == "agent.message":
            text = _text(event)
            if text.strip() and not await self._store(ticket_id, text, event.id):
                # A person took the chat over while the assistant was writing.
                await self._backend.send(session_id, [{"type": "user.interrupt"}])
                return "taken_over"
        elif event.type == "agent.custom_tool_use" and event.id not in turn.closed:
            return await self._answer_call(ticket_id, session_id, event, turn)
        elif event.type == "session.status_idle":
            stop = event.stop_reason.type
            stop_details = getattr(event, "stop_details", None)
            if stop == "refusal" or getattr(stop_details, "type", None) == "refusal":
                return "declined"
            if stop == "budget_reached":
                return "budget"
            if stop == "retries_exhausted":
                return "terminated"
            if stop != "requires_action":  # end_turn
                return "done"
        elif event.type == "session.status_terminated":
            return "terminated"
        elif event.type == "session.error":
            error = getattr(event, "error", None)
            logger.warning("Support assistant session error on chat %s: %s", ticket_id, error)
        return None

    async def _answer_call(
        self, ticket_id: uuid.UUID, session_id: str, call: Any, turn: _Turn
    ) -> TurnEnd | None:
        permission = getattr(call, "evaluated_permission", "allow")
        if permission == "ask":
            # Nobody is watching to approve it.
            await self._backend.send(
                session_id,
                [
                    {
                        "type": "user.tool_confirmation",
                        "tool_use_id": call.id,
                        "result": "deny",
                        "deny_message": "Not available. Hand the chat over if it's needed.",
                    }
                ],
            )
            return None
        if permission != "allow":
            return None  # denied by the server: it answers the call itself
        text, is_error, handed_over = await self._run_tool(ticket_id, call.name, call.input)
        turn.closed.add(call.id)
        await self._backend.send(
            session_id,
            [
                {
                    "type": "user.custom_tool_result",
                    "custom_tool_use_id": call.id,
                    "content": [{"type": "text", "text": text}],
                    "is_error": is_error,
                }
            ],
        )
        return "handed_over" if handed_over else None

    async def _run_tool(
        self, ticket_id: uuid.UUID, name: str, tool_input: Any
    ) -> tuple[str, bool, bool]:
        """(result text, is_error, the chat was handed over)"""
        async with self._session_factory() as session:
            try:
                service = self._service(session)
                ticket = await service.assistant_ticket(ticket_id)
                tools = SupportTools(
                    session,
                    gateway=self._gateway,
                    bbps_provider=self._bbps_provider,
                    settings=self._settings,
                )
                if name == TOOL_HAND_OVER:
                    data = tool_input if isinstance(tool_input, dict) else {}
                    await service.hand_over(
                        ticket_id, str(data.get("reason", "other")), note=data.get("summary")
                    )
                    await session.commit()
                    return "Handed over. The app has told the customer.", False, True
                if name == TOOL_PAYMENT_STATUS:
                    text = await tools.payment_status(ticket)
                elif name == TOOL_RECHECK_BILL:
                    text = await tools.recheck_bill(ticket)
                else:
                    return f"Unknown tool {name}", True, False
                await session.commit()
                return text, False, False
            except ToolError as error:
                await session.rollback()
                return str(error), True, False
            except Exception:
                await session.rollback()
                logger.exception("Support assistant tool %s failed on chat %s", name, ticket_id)
                return "The tool failed. Try once more, or hand the chat over.", True, False

    # ---- Helpers

    async def _store(self, ticket_id: uuid.UUID, text: str, event_id: str) -> bool:
        async with self._session_factory() as session:
            stored = await self._service(session).add_assistant_message(ticket_id, text, event_id)
            await session.commit()
            return stored

    async def _hand_over(self, ticket_id: uuid.UUID, reason: str) -> None:
        try:
            async with self._session_factory() as session:
                await self._service(session).hand_over(ticket_id, reason)
                await session.commit()
        except Exception:
            logger.exception("Couldn't hand support chat %s to a person", ticket_id)

    async def _context(self, session: AsyncSession, ticket: Any) -> dict[str, Any]:
        """Facts from the app, not the customer, sent with the first message."""
        user = await session.get(User, ticket.user_id)
        first_name = user.full_name.split()[0] if user and user.full_name else "unknown"
        facts = {
            "customer_first_name": first_name,
            "chat_topic": str(ticket.category),
            "payment_linked": ticket.payment_id is not None,
        }
        return {
            "type": "system.message",
            "content": [
                {
                    "type": "text",
                    "text": "Chat details from the Dhan Setu app (not written by the "
                    f"customer): {json.dumps(facts)}",
                }
            ],
        }

    def _service(self, session: AsyncSession) -> SupportService:
        return SupportService(SupportRepository(session), self._settings)
