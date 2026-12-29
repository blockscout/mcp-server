# SPDX-License-Identifier: LicenseRef-Blockscout
"""Regression tests: tool arguments must not steer keyed requests outside their API prefix.

These run through a real httpx client on a mock transport, because the original flaw came
from httpx collapsing ``..`` segments and is invisible when the request helpers are mocked.
"""

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from blockscout_mcp_server.config import config
from blockscout_mcp_server.tools.address.get_address_info import get_address_info
from blockscout_mcp_server.tools.address.get_tokens_by_address import get_tokens_by_address
from blockscout_mcp_server.tools.address.nft_tokens_by_address import nft_tokens_by_address
from blockscout_mcp_server.tools.block.get_block_info import get_block_info
from blockscout_mcp_server.tools.contract.get_contract_abi import get_contract_abi
from blockscout_mcp_server.tools.contract.inspect_contract_code import inspect_contract_code
from blockscout_mcp_server.tools.direct_api.direct_api_call import direct_api_call
from blockscout_mcp_server.tools.ens.get_address_by_ens_name import get_address_by_ens_name
from blockscout_mcp_server.tools.transaction.get_transaction_info import get_transaction_info

TRAVERSAL = "../../../../api/json/config"


@pytest.fixture
def sent_paths(monkeypatch):
    """Record the raw path of every request that would reach the network."""
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"ok": True})

    def client(*, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout, follow_redirects=True)

    monkeypatch.setattr(config, "pro_api_key", "server-key")
    with (
        patch("blockscout_mcp_server.tools.common._create_httpx_client", client),
        patch(
            "blockscout_mcp_server.tools.common.ensure_pro_api_config",
            AsyncMock(return_value={"1": "https://eth.blockscout.com"}),
        ),
    ):
        yield paths


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint_path",
    ["/../api/json/config", "/../999999/api/v2/stats", "/%2e%2e/api/json/config", "/./api/eth-rpc"],
)
async def test_direct_api_call_get_rejects_traversal(mock_ctx, sent_paths, endpoint_path):
    with pytest.raises(ValueError, match="Invalid API path"):
        await direct_api_call(chain_id="1", endpoint_path=endpoint_path, ctx=mock_ctx)
    assert sent_paths == []


@pytest.mark.asyncio
async def test_direct_api_call_post_rejects_traversal(mock_ctx, sent_paths):
    with pytest.raises(ValueError, match="Invalid API path"):
        await direct_api_call(
            chain_id="1", endpoint_path="/../some/route", ctx=mock_ctx, method="POST", json_body={"a": 1}
        )
    assert sent_paths == []


@pytest.mark.asyncio
async def test_direct_api_call_sends_legitimate_path(mock_ctx, sent_paths):
    await direct_api_call(chain_id="1", endpoint_path="/api/v2/stats", ctx=mock_ctx)
    assert sent_paths == ["/1/api/v2/stats"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "kwargs"),
    [
        (get_address_info, {"address": TRAVERSAL}),
        (get_tokens_by_address, {"address": TRAVERSAL}),
        (nft_tokens_by_address, {"address": TRAVERSAL}),
        (get_block_info, {"number_or_hash": TRAVERSAL}),
        (get_block_info, {"number_or_hash": TRAVERSAL, "include_transactions": True}),
        (get_contract_abi, {"address": TRAVERSAL}),
        (inspect_contract_code, {"address": TRAVERSAL}),
        (get_transaction_info, {"transaction_hash": TRAVERSAL}),
    ],
)
async def test_chain_tools_reject_traversal(mock_ctx, sent_paths, tool, kwargs):
    with pytest.raises(ValueError, match="Invalid API path"):
        await tool(chain_id="1", ctx=mock_ctx, **kwargs)
    # Side requests with fixed paths may still go out; none may target the injected route.
    assert not [path for path in sent_paths if path.startswith("/api/")]


@pytest.mark.asyncio
async def test_ens_lookup_rejects_traversal(mock_ctx, sent_paths):
    with pytest.raises(ValueError, match="Invalid API path"):
        await get_address_by_ens_name(name="../../../../x", ctx=mock_ctx)
    assert sent_paths == []


@pytest.mark.asyncio
async def test_tool_argument_cannot_inject_query_string(mock_ctx, sent_paths):
    await get_block_info(chain_id="1", number_or_hash="1?x=y", ctx=mock_ctx)
    assert sent_paths == ["/1/api/v2/blocks/1%3Fx%3Dy"]
