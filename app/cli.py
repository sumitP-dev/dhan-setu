"""Admin tasks run on the server, not over the API.

    python -m app.cli make-admin asha@example.com
    python -m app.cli remove-admin asha@example.com
    python -m app.cli support-agent-setup

There is deliberately no endpoint that grants the admin role: an attacker with a stolen
token must not be able to make themselves an admin.
"""

import argparse
import asyncio
import sys

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.enums import UserRole, UserStatus
from app.core.config import get_settings
from app.core.database import create_db_engine, create_session_factory
from app.modules.users.models import User


class CliError(Exception):
    pass


async def set_role(session: AsyncSession, email: str, role: UserRole) -> User:
    user = await session.scalar(
        select(User).where(User.email == email.strip().lower()).with_for_update()
    )
    if user is None:
        msg = f"No account with email {email}"
        raise CliError(msg)
    if role is UserRole.ADMIN and user.status is not UserStatus.ACTIVE:
        msg = f"{email} is not active (status: {user.status}); verify the phone first"
        raise CliError(msg)
    user.role = role
    await session.commit()
    return user


async def _run(email: str, role: UserRole) -> None:
    engine = create_db_engine(get_settings())
    try:
        async with create_session_factory(engine)() as session:
            user = await set_role(session, email, role)
            print(f"{user.email} is now {user.role}")
    finally:
        await engine.dispose()


async def _setup_support_agent() -> None:
    """Create the AI support assistant's agent and environment at Anthropic, or update the
    agent to the definition in app/modules/support/assistant/agent.py."""
    from anthropic import AsyncAnthropic  # noqa: PLC0415  (only this command needs it)

    from app.modules.support.assistant.agent import (  # noqa: PLC0415
        agent_params,
        environment_params,
    )

    settings = get_settings()
    if settings.anthropic_api_key is None:
        msg = "Set ANTHROPIC_API_KEY first"
        raise CliError(msg)
    client = AsyncAnthropic(api_key=settings.anthropic_api_key.get_secret_value())
    try:
        environment_id = settings.support_environment_id
        if environment_id is None:
            environment = await client.beta.environments.create(**environment_params())
            environment_id = environment.id
            print(f"Created environment {environment_id}")
        if settings.support_agent_id is None:
            agent = await client.beta.agents.create(**agent_params())
            print(f"Created agent {agent.id} (version {agent.version})")
        else:
            agent = await client.beta.agents.update(settings.support_agent_id, **agent_params())
            print(f"Updated agent {agent.id}: now version {agent.version}")
    finally:
        await client.close()
    print("\nSet these (in .env locally, in Render's Environment when deployed):")
    print(f"SUPPORT_ENVIRONMENT_ID={environment_id}")
    print(f"SUPPORT_AGENT_ID={agent.id}")
    print("SUPPORT_AI_ENABLED=true")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("make-admin", "give an existing, active account the admin role"),
        ("remove-admin", "make an admin a regular customer again"),
    ):
        commands.add_parser(name, help=help_text).add_argument("email")
    commands.add_parser(
        "support-agent-setup",
        help="create or update the AI support assistant at Anthropic",
    )
    args = parser.parse_args(argv)
    if args.command == "support-agent-setup":
        try:
            asyncio.run(_setup_support_agent())
        except CliError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        return 0
    role = UserRole.ADMIN if args.command == "make-admin" else UserRole.CUSTOMER
    try:
        asyncio.run(_run(args.email, role))
    except CliError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
