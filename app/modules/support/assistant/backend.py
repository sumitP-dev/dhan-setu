"""The connection to Anthropic's Managed Agents API, behind a small interface so tests
can replace it."""

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Protocol

from anthropic import AsyncAnthropic, BadRequestError


class AssistantBackend(Protocol):
    async def create_session(self, *, title: str, metadata: dict[str, str]) -> str: ...

    async def send(self, session_id: str, events: Sequence[dict[str, Any]]) -> None: ...

    async def history(self, session_id: str) -> list[Any]: ...

    def stream(self, session_id: str) -> AbstractAsyncContextManager[AsyncIterator[Any]]: ...

    async def aclose(self) -> None: ...


class AnthropicAssistantBackend:
    def __init__(
        self,
        *,
        api_key: str,
        agent_id: str,
        environment_id: str,
        budget_cents: int,
    ) -> None:
        self._client = AsyncAnthropic(api_key=api_key, max_retries=4)
        self._agent_id = agent_id
        self._environment_id = environment_id
        self._budget_cents = budget_cents

    async def create_session(self, *, title: str, metadata: dict[str, str]) -> str:
        """A session on the agent's latest version, with a spend cap. Async tools let
        the agent keep answering while our tool calls run."""
        params: dict[str, Any] = {
            "agent": self._agent_id,
            "environment_id": self._environment_id,
            "title": title,
            "metadata": metadata,
            "budget": {
                "type": "limit",
                "max_list_cost": {"amount": str(self._budget_cents), "currency": "USD"},
            },
        }
        try:
            session = await self._client.beta.sessions.create(
                **params, async_tools={"type": "enabled"}
            )
        except BadRequestError as error:
            if "async_tools_unsupported" not in str(error):
                raise
            session = await self._client.beta.sessions.create(**params)
        return session.id

    async def send(self, session_id: str, events: Sequence[dict[str, Any]]) -> None:
        await self._client.beta.sessions.events.send(session_id, events=list(events))  # type: ignore[arg-type]

    async def history(self, session_id: str) -> list[Any]:
        return [
            event async for event in self._client.beta.sessions.events.list(session_id, order="asc")
        ]

    @asynccontextmanager
    async def _stream(self, session_id: str) -> AsyncIterator[AsyncIterator[Any]]:
        async with await self._client.beta.sessions.events.stream(session_id) as stream:
            yield stream.__aiter__()

    def stream(self, session_id: str) -> AbstractAsyncContextManager[AsyncIterator[Any]]:
        return self._stream(session_id)

    async def aclose(self) -> None:
        await self._client.close()
