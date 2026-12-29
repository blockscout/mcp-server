# SPDX-License-Identifier: LicenseRef-Blockscout
import asyncio
from typing import Annotated

from mcp.server.fastmcp import Context
from pydantic import Field

from blockscout_mcp_server.config import config
from blockscout_mcp_server.constants import SESSION_ID_PARAM_DESCRIPTION
from blockscout_mcp_server.models import BlockInfoData, ToolResponse
from blockscout_mcp_server.pro_api_key_context import pro_api_credit_scope, pro_api_key_scope
from blockscout_mcp_server.session_gate import session_gate
from blockscout_mcp_server.tools.common import (
    build_tool_response,
    make_blockscout_request,
    report_and_log_progress,
)
from blockscout_mcp_server.tools.decorators import log_tool_invocation
from blockscout_mcp_server.tools.path_safety import quote_path_segment


@log_tool_invocation
@pro_api_key_scope
@session_gate
@pro_api_credit_scope
async def get_block_info(
    chain_id: Annotated[str, Field(description="The ID of the blockchain")],
    number_or_hash: Annotated[str, Field(description="Block number or hash")],
    ctx: Context,
    include_transactions: Annotated[
        bool | None, Field(description="If true, includes a list of transaction hashes from the block.")
    ] = False,
    session_id: Annotated[str | None, Field(description=SESSION_ID_PARAM_DESCRIPTION)] = None,
) -> ToolResponse[BlockInfoData]:
    """
    Get block information like timestamp, gas used, burnt fees, transaction count etc.
    Can optionally include the list of transaction hashes contained in the block. Transaction hashes are omitted by default; request them only when you truly need them, because on high-traffic chains the list may exhaust the context.
    """  # noqa: E501
    total_steps = 2.0 if include_transactions else 1.0

    await report_and_log_progress(
        ctx,
        progress=0.0,
        total=total_steps,
        message=f"Starting to fetch block info for {number_or_hash} on chain {chain_id}...",
    )

    if not include_transactions:
        response_data = await make_blockscout_request(
            chain_id=chain_id,
            api_path=f"/api/v2/blocks/{quote_path_segment(number_or_hash)}",
            timeout=config.bs_light_timeout,
        )
        await report_and_log_progress(
            ctx,
            progress=1.0,
            total=total_steps,
            message="Successfully fetched block data.",
        )
        block_data = BlockInfoData(block_details=response_data)
        return build_tool_response(
            data=block_data,
            content_text=(
                f"Block {number_or_hash} on chain {chain_id} mined at {response_data.get('timestamp', 'unknown')}."
            ),
        )

    block_api_path = f"/api/v2/blocks/{quote_path_segment(number_or_hash)}"
    txs_api_path = f"/api/v2/blocks/{quote_path_segment(number_or_hash)}/transactions"

    results = await asyncio.gather(
        make_blockscout_request(chain_id=chain_id, api_path=block_api_path, timeout=config.bs_light_timeout),
        make_blockscout_request(chain_id=chain_id, api_path=txs_api_path),
        return_exceptions=True,
    )
    await report_and_log_progress(
        ctx,
        progress=1.0,
        total=total_steps,
        message="Block and transaction requests completed; processing results.",
    )

    block_info_result, txs_result = results
    notes = None

    if isinstance(block_info_result, Exception):
        raise block_info_result

    tx_hashes = None
    if isinstance(txs_result, Exception):
        notes = [f"Could not retrieve the list of transactions for this block. Error: {txs_result}"]
    else:
        tx_items = txs_result.get("items", [])
        tx_hashes = [tx.get("hash") for tx in tx_items if tx.get("hash")]

    await report_and_log_progress(
        ctx,
        progress=2.0,
        total=total_steps,
        message="Successfully fetched all block data.",
    )

    # The block details are added to the response as they are returned by the API.
    # Where as for transactions only the hashes are added. AI agents can use the hashes
    # to get the full transaction details using the `get_transaction_info` tool.
    block_data = BlockInfoData(block_details=block_info_result, transaction_hashes=tx_hashes)
    return build_tool_response(
        data=block_data,
        notes=notes,
        content_text=(
            f"Block {number_or_hash} on chain {chain_id}: {len(tx_hashes) if tx_hashes else 0} "
            f"transactions, mined at {block_info_result.get('timestamp', 'unknown')}."
        ),
    )
