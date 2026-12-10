"""Counterparty API throttling: 503/429 back off, total node failure is handled."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
import requests

from index_core import cp_backoff, fetch_utils

OVERLOAD_BODY = json.dumps({"error": "counterparty_temporarily_unavailable", "retry_after_seconds": 10})


@pytest.mark.parametrize(
    "status, headers, body, expected",
    [
        (503, {}, OVERLOAD_BODY, 10.0),
        (503, {"Retry-After": "7"}, OVERLOAD_BODY, 7.0),  # header wins
        (503, {}, "", None),  # e.g. local node catching up: no pause
        (503, {}, "<html>Service Unavailable</html>", None),
        (503, {}, json.dumps({"retry_after_seconds": "10"}), None),
        (503, {}, json.dumps({"retry_after_seconds": True}), None),
        (503, {}, json.dumps({"retry_after_seconds": -1}), None),
        (503, {}, json.dumps([1, 2]), None),
        (429, {"Retry-After": "30"}, "", 30.0),
        (429, {}, "", 60.0),
        (503, {}, json.dumps({"retry_after_seconds": 99999}), cp_backoff.MAX_BACKOFF_SECONDS),
        (500, {"Retry-After": "5"}, OVERLOAD_BODY, None),
        (404, {}, "", None),
    ],
)
def test_backoff_seconds_for(status, headers, body, expected):
    assert cp_backoff.backoff_seconds_for(status, headers, body) == expected


def test_backoff_reads_header_case_insensitively_from_requests():
    headers = requests.structures.CaseInsensitiveDict({"retry-after": "4"})
    assert cp_backoff.backoff_seconds_for(503, headers, "") == 4.0


def test_fetch_utils_keeps_parse_retry_after_name():
    assert fetch_utils._parse_retry_after("30") == 30.0


def _response(status, body, headers=None):
    resp = MagicMock()
    resp.ok = status < 400
    resp.status_code = status
    resp.text = body
    resp.headers = requests.structures.CaseInsensitiveDict(headers or {})
    return resp


NODE = {"name": "counterparty-public", "url": "https://api.counterparty.io:4000"}


@pytest.fixture
def _no_cache_fetch_xcp():
    # fetch_xcp is wrapped by a response cache; call the undecorated function.
    return getattr(fetch_utils.fetch_xcp, "__wrapped__", fetch_utils.fetch_xcp)


def test_sync_fetch_503_with_retry_after_sets_backoff_and_survives_total_failure(_no_cache_fetch_xcp):
    """The overload 503 sets the global pause, and the all-nodes-failed path
    returns None instead of raising UnboundLocalError."""
    with (
        patch.object(fetch_utils, "get_healthy_nodes", return_value=[NODE]),
        patch.object(fetch_utils.config, "XCP_V2_NODES", [NODE]),
        patch.object(fetch_utils.requests, "get", return_value=_response(503, OVERLOAD_BODY)),
        patch.object(fetch_utils, "get_rate_limiter_for_url") as limiter,
        patch.object(fetch_utils, "set_rate_limit_backoff") as backoff,
        patch.object(fetch_utils, "update_healthy_nodes") as update_nodes,
    ):
        limiter.return_value.acquire.return_value = 0
        result = _no_cache_fetch_xcp("/v2/blocks/1", None, None)

    assert result is None
    backoff.assert_called_once_with(10.0)
    update_nodes.assert_called_once()


def test_sync_fetch_plain_503_does_not_pause(_no_cache_fetch_xcp):
    with (
        patch.object(fetch_utils, "get_healthy_nodes", return_value=[NODE]),
        patch.object(fetch_utils.config, "XCP_V2_NODES", [NODE]),
        patch.object(fetch_utils.requests, "get", return_value=_response(503, "")),
        patch.object(fetch_utils, "get_rate_limiter_for_url") as limiter,
        patch.object(fetch_utils, "set_rate_limit_backoff") as backoff,
        patch.object(fetch_utils, "update_healthy_nodes"),
    ):
        limiter.return_value.acquire.return_value = 0
        assert _no_cache_fetch_xcp("/v2/blocks/1", None, None) is None
    backoff.assert_not_called()


class _AsyncResp:
    def __init__(self, status, body, headers=None):
        self.status = status
        self._body = body
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})

    async def text(self):
        return self._body

    async def json(self):
        return json.loads(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _AsyncSession:
    def __init__(self, resp):
        self._resp = resp

    def get(self, url, params=None):
        return self._resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_async_fetch_503_with_retry_after_sets_backoff():
    async def _no_wait(*_a, **_k):
        return 0

    with (
        patch.object(fetch_utils, "get_healthy_nodes", return_value=[NODE]),
        patch.object(fetch_utils.config, "XCP_V2_NODES", [NODE]),
        patch.object(fetch_utils.aiohttp, "ClientSession", return_value=_AsyncSession(_AsyncResp(503, OVERLOAD_BODY))),
        patch.object(fetch_utils.aiohttp, "TCPConnector"),
        patch.object(fetch_utils, "get_rate_limiter_for_url") as limiter,
        patch.object(fetch_utils, "set_rate_limit_backoff") as backoff,
        patch.object(fetch_utils.endpoint_circuit_breakers, "can_proceed", return_value=True),
        patch.object(fetch_utils.endpoint_circuit_breakers, "record_failure"),
    ):
        limiter.return_value.acquire_async = _no_wait
        result = await fetch_utils.fetch_xcp_async("/v2/blocks/1")

    assert result is None
    backoff.assert_called_once_with(10.0)


def test_sync_fetch_with_no_healthy_nodes_returns_none(_no_cache_fetch_xcp):
    """Regression: a function-local import of update_healthy_nodes made this
    path raise UnboundLocalError instead of returning None."""
    with (
        patch.object(fetch_utils, "get_healthy_nodes", return_value=[]),
        patch.object(fetch_utils.config, "XCP_V2_NODES", [NODE]),
        patch.object(fetch_utils, "update_healthy_nodes") as update_nodes,
    ):
        assert _no_cache_fetch_xcp("/v2/blocks/1", None, None) is None
    update_nodes.assert_called_once()
