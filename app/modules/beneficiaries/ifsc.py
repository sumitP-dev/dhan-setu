"""IFSC lookup: which bank and branch an IFSC belongs to, and whether the branch takes
IMPS/NEFT transfers.

RazorpayIfscDirectory asks Razorpay's free public IFSC API (https://ifsc.razorpay.com,
no key). Only the IFSC is sent, never anything about the user. Answers are cached in
Redis, since branch details almost never change. FakeIfscDirectory knows a few test
branches and makes no network calls.
"""

import json
import logging
import re
from dataclasses import asdict, dataclass
from typing import Any, Protocol

import httpx
from fastapi import status
from redis.asyncio import Redis

from app.common.exceptions import AppError, NotFoundError

logger = logging.getLogger(__name__)

RAZORPAY_IFSC_BASE_URL = "https://ifsc.razorpay.com"
# 4 letters (bank), a 0, then 6 letters or digits (branch).
IFSC_PATTERN = r"^[A-Z]{4}0[A-Z0-9]{6}$"
_IFSC_RE = re.compile(IFSC_PATTERN)

_CACHE_PREFIX = "ifsc:v1:"
_CACHE_FOUND_SECONDS = 7 * 24 * 3600
_CACHE_MISSING_SECONDS = 24 * 3600
_MISSING = "-"
_MAX_TEXT = 100


class IfscNotFoundError(NotFoundError):
    code = "ifsc_not_found"
    message = "No bank branch has this IFSC. Check it and try again."


class IfscUnavailableError(AppError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "ifsc_unavailable"
    message = "We couldn't look up this IFSC right now. Try again in a little while."


def normalise_ifsc(value: str) -> str:
    return value.strip().upper()


def is_ifsc(value: str) -> bool:
    return _IFSC_RE.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class BankBranch:
    ifsc: str
    bank_name: str
    bank_code: str
    branch: str
    city: str | None
    state: str | None
    address: str | None
    imps: bool
    neft: bool

    @property
    def takes_transfers(self) -> bool:
        return self.imps or self.neft


class IfscDirectory(Protocol):
    async def lookup(self, ifsc: str) -> BankBranch | None:
        """None if no branch has this IFSC. Raises IfscUnavailableError if unknown."""
        ...

    async def aclose(self) -> None: ...


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned[:_MAX_TEXT] or None


class RazorpayIfscDirectory:
    def __init__(
        self, *, timeout_seconds: float, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=RAZORPAY_IFSC_BASE_URL,
            timeout=timeout_seconds,
            follow_redirects=False,
            headers={"Accept": "application/json"},
            transport=transport,  # tests pass a MockTransport
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def lookup(self, ifsc: str) -> BankBranch | None:
        try:
            response = await self._client.get(f"/{ifsc}")
        except httpx.HTTPError as exc:
            logger.warning("IFSC lookup failed: %s", type(exc).__name__)
            raise IfscUnavailableError from None
        if response.status_code == status.HTTP_404_NOT_FOUND:
            return None
        if response.status_code != status.HTTP_200_OK:
            logger.warning("IFSC lookup returned %s", response.status_code)
            raise IfscUnavailableError
        try:
            body = response.json()
        except ValueError:
            body = None
        branch = self._parse(ifsc, body)
        if branch is None:
            logger.error("IFSC lookup returned an unexpected body")
            raise IfscUnavailableError
        return branch

    @staticmethod
    def _parse(ifsc: str, body: Any) -> BankBranch | None:
        if not isinstance(body, dict) or body.get("IFSC") != ifsc:
            return None
        bank_name = _text(body.get("BANK"))
        branch = _text(body.get("BRANCH"))
        if bank_name is None or branch is None:
            return None
        return BankBranch(
            ifsc=ifsc,
            bank_name=bank_name,
            bank_code=_text(body.get("BANKCODE")) or ifsc[:4],
            branch=branch,
            city=_text(body.get("CITY")),
            state=_text(body.get("STATE")),
            address=_text(body.get("ADDRESS")),
            imps=body.get("IMPS") is True,
            neft=body.get("NEFT") is True,
        )


def _fake_branch(ifsc: str, bank: str, branch: str, city: str, *, imps: bool = True) -> BankBranch:
    return BankBranch(
        ifsc=ifsc,
        bank_name=bank,
        bank_code=ifsc[:4],
        branch=branch,
        city=city,
        state=None,
        address=None,
        imps=imps,
        neft=imps,
    )


FAKE_BRANCHES: dict[str, BankBranch] = {
    b.ifsc: b
    for b in (
        _fake_branch("HDFC0000001", "HDFC Bank", "Sandoz House", "Mumbai"),
        _fake_branch("SBIN0000691", "State Bank of India", "New Delhi Main Branch", "Delhi"),
        _fake_branch("ICIC0000002", "ICICI Bank", "Nariman Point", "Mumbai"),
        _fake_branch("UTIB0000003", "Axis Bank", "Bengaluru Main", "Bengaluru"),
        # A branch that takes neither IMPS nor NEFT, so beneficiaries there are refused.
        _fake_branch("TEST0000000", "Test Bank", "No Transfers Branch", "Pune", imps=False),
    )
}


class FakeIfscDirectory:
    def __init__(self) -> None:
        self.branches = dict(FAKE_BRANCHES)
        self.lookups = 0

    async def lookup(self, ifsc: str) -> BankBranch | None:
        self.lookups += 1
        return self.branches.get(ifsc)

    async def aclose(self) -> None:
        return None


class CachedIfscLookup:
    """The directory, with answers (including "no such IFSC") cached in Redis."""

    def __init__(self, directory: IfscDirectory, redis: Redis) -> None:
        self._directory = directory
        self._redis = redis

    async def lookup(self, ifsc: str) -> BankBranch:
        """Raises IfscNotFoundError for an unknown or malformed IFSC."""
        if not is_ifsc(ifsc):
            raise IfscNotFoundError
        key = _CACHE_PREFIX + ifsc
        cached = await self._redis.get(key)
        if cached == _MISSING:
            raise IfscNotFoundError
        if cached is not None:
            try:
                return BankBranch(**json.loads(cached))
            except (ValueError, TypeError):
                await self._redis.delete(key)
        branch = await self._directory.lookup(ifsc)
        if branch is None:
            await self._redis.set(key, _MISSING, ex=_CACHE_MISSING_SECONDS)
            raise IfscNotFoundError
        await self._redis.set(key, json.dumps(asdict(branch)), ex=_CACHE_FOUND_SECONDS)
        return branch


def create_ifsc_directory(name: str, *, timeout_seconds: float) -> IfscDirectory:
    if name == "fake":
        return FakeIfscDirectory()
    return RazorpayIfscDirectory(timeout_seconds=timeout_seconds)
