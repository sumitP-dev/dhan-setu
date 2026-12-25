"""Razorpay's IFSC API client (through a MockTransport) and the Redis cache."""

import json
from typing import Any

import httpx
import pytest

from app.modules.beneficiaries.ifsc import (
    CachedIfscLookup,
    FakeIfscDirectory,
    IfscNotFoundError,
    IfscUnavailableError,
    RazorpayIfscDirectory,
)
from tests.helpers import FakeRedis

HDFC: dict[str, Any] = {
    "BANK": "HDFC Bank",
    "IFSC": "HDFC0000001",
    "BRANCH": "SANDOZ HOUSE",
    "CITY": "MUMBAI",
    "STATE": "MAHARASHTRA",
    "ADDRESS": "SANDOZ HOUSE, WORLI",
    "BANKCODE": "HDFC",
    "IMPS": True,
    "NEFT": True,
    "RTGS": True,
    "UPI": True,
}


def directory(handler: Any) -> RazorpayIfscDirectory:
    return RazorpayIfscDirectory(timeout_seconds=1, transport=httpx.MockTransport(handler))


async def test_razorpay_lookup_parses_the_branch() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=HDFC)

    branch = await directory(handler).lookup("HDFC0000001")

    assert seen == ["https://ifsc.razorpay.com/HDFC0000001"]
    assert branch is not None
    assert (branch.bank_name, branch.branch, branch.city) == ("HDFC Bank", "SANDOZ HOUSE", "MUMBAI")
    assert branch.imps
    assert branch.neft


async def test_razorpay_404_means_no_such_ifsc() -> None:
    branch = await directory(lambda _: httpx.Response(404, text="Not Found")).lookup("HDFC0999999")
    assert branch is None


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(200, text="<html>oops</html>"),
        httpx.Response(200, json={**HDFC, "IFSC": "SBIN0000001"}),  # someone else's answer
        httpx.Response(200, json={"IFSC": "HDFC0000001"}),  # no bank name
    ],
)
async def test_razorpay_bad_answers_are_unavailable(response: httpx.Response) -> None:
    with pytest.raises(IfscUnavailableError):
        await directory(lambda _: response).lookup("HDFC0000001")


async def test_razorpay_network_error_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    with pytest.raises(IfscUnavailableError):
        await directory(handler).lookup("HDFC0000001")


async def test_answers_are_cached_including_missing_ones() -> None:
    fake = FakeIfscDirectory()
    redis = FakeRedis()
    lookup = CachedIfscLookup(fake, redis)  # type: ignore[arg-type]

    first = await lookup.lookup("HDFC0000001")
    second = await lookup.lookup("HDFC0000001")
    for _ in range(2):
        with pytest.raises(IfscNotFoundError):
            await lookup.lookup("HDFC0999999")

    assert first == second
    assert fake.lookups == 2
    assert json.loads(await redis.get("ifsc:v1:HDFC0000001") or "{}")["bank_name"] == "HDFC Bank"


async def test_malformed_ifsc_never_reaches_the_directory() -> None:
    fake = FakeIfscDirectory()
    lookup = CachedIfscLookup(fake, FakeRedis())  # type: ignore[arg-type]

    with pytest.raises(IfscNotFoundError):
        await lookup.lookup("../../etc")

    assert fake.lookups == 0
