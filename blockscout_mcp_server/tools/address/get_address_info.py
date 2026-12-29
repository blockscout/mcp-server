# SPDX-License-Identifier: LicenseRef-Blockscout
import asyncio
import json
from typing import Annotated
from urllib.parse import quote_plus

from mcp.server.fastmcp import Context
from pydantic import Field

from blockscout_mcp_server.config import config
from blockscout_mcp_server.constants import SESSION_ID_PARAM_DESCRIPTION
from blockscout_mcp_server.models import (
    AddressInfoData,
    FirstTransactionDetails,
    ToolResponse,
)
from blockscout_mcp_server.pro_api_key_context import pro_api_credit_scope, pro_api_key_scope
from blockscout_mcp_server.session_gate import session_gate
from blockscout_mcp_server.tools.common import (
    _recursively_truncate_and_flag_long_strings,
    build_tool_response,
    make_blockscout_request,
    make_metadata_request,
    report_and_log_progress,
)
from blockscout_mcp_server.tools.decorators import log_tool_invocation
from blockscout_mcp_server.tools.path_safety import quote_path_segment


def _process_metadata_tags(metadata_data: dict | None) -> tuple[dict | None, bool]:
    """Parse and truncate metadata tag values to keep response payload context-friendly."""
    if metadata_data is None or "tags" not in metadata_data or not isinstance(metadata_data["tags"], list):
        return metadata_data, False

    any_truncated = False
    for tag in metadata_data["tags"]:
        if not isinstance(tag, dict) or "meta" not in tag:
            continue

        meta = tag["meta"]
        parsed_meta = None
        if isinstance(meta, str):
            try:
                parsed_meta = json.loads(meta)
            except json.JSONDecodeError:
                processed_meta, was_truncated = _recursively_truncate_and_flag_long_strings(meta)
                tag["meta"] = processed_meta
                any_truncated = any_truncated or was_truncated
                continue
        elif isinstance(meta, dict | list):
            parsed_meta = meta
        else:
            continue

        processed_meta, was_truncated = _recursively_truncate_and_flag_long_strings(parsed_meta)
        tag["meta"] = processed_meta
        any_truncated = any_truncated or was_truncated

    return metadata_data, any_truncated


@log_tool_invocation
@pro_api_key_scope
@session_gate
@pro_api_credit_scope
async def get_address_info(
    chain_id: Annotated[str, Field(description="The ID of the blockchain")],
    address: Annotated[str, Field(description="Address to get information about")],
    ctx: Context,
    session_id: Annotated[str | None, Field(description=SESSION_ID_PARAM_DESCRIPTION)] = None,
) -> ToolResponse[AddressInfoData]:
    """
    Get comprehensive information about an address, including:
    - Address existence check
    - Native token (ETH) balance (provided as is, without adjusting by decimals)
    - First transaction details (block number and timestamp) for age calculation
    - ENS name association (if any)
    - Contract status (whether the address is a contract, whether it is verified)
    - Proxy contract information (if applicable): determines if a smart contract is a proxy contract (which forwards calls to implementation contracts), including proxy type and implementation addresses
    - Token details (if the contract is a token): name, symbol, decimals, total supply, etc.
    Essential for address analysis, contract investigation, token research, and DeFi protocol analysis.
    """  # noqa: E501
    await report_and_log_progress(
        ctx, progress=0.0, total=2.0, message=f"Starting to fetch address info for {address} on chain {chain_id}..."
    )

    blockscout_api_path = f"/api/v2/addresses/{quote_path_segment(address)}"
    first_tx_api_path = f"/api/v2/addresses/{quote_path_segment(address)}/transactions"
    first_tx_params = {"sort": "block_number", "order": "asc"}
    metadata_api_path = "/services/metadata/api/v1/metadata"
    metadata_params = {"addresses": address, "chainId": chain_id}

    address_info_result, metadata_result, first_tx_result = await asyncio.gather(
        make_blockscout_request(
            chain_id=chain_id,
            api_path=blockscout_api_path,
            timeout=config.bs_light_timeout,
        ),
        make_metadata_request(api_path=metadata_api_path, params=metadata_params),
        make_blockscout_request(chain_id=chain_id, api_path=first_tx_api_path, params=first_tx_params),
        return_exceptions=True,
    )

    if isinstance(address_info_result, Exception):
        raise address_info_result

    notes = []

    first_transaction_details = None
    first_tx_items = None
    if isinstance(first_tx_result, Exception):
        notes.append(
            "Could not retrieve first transaction details. The 'first_transaction_details' field is null. "
            f"Error: {first_tx_result}"
        )
    elif isinstance(first_tx_result, dict):
        first_tx_items = first_tx_result.get("items")

    if first_tx_items:
        first_tx = first_tx_items[0]
        first_transaction_details = FirstTransactionDetails(
            block_number=first_tx.get("block_number"),
            timestamp=first_tx.get("timestamp"),
        )

    await report_and_log_progress(
        ctx,
        progress=1.0,
        total=2.0,
        message="Address data requests completed; processing results.",
    )

    if isinstance(metadata_result, Exception):
        notes.append(f"Could not retrieve address metadata. The 'metadata' field is null. Error: {metadata_result}")
        metadata_data = None
    elif metadata_result.get("addresses"):
        address_key = next(
            (key for key in metadata_result["addresses"] if key.lower() == address.lower()),
            None,
        )
        metadata_data = metadata_result["addresses"].get(address_key) if address_key else None
    else:
        metadata_data = None

    metadata_data, meta_was_truncated = _process_metadata_tags(metadata_data)
    if meta_was_truncated:
        notes.extend(
            [
                'Some metadata tag fields were truncated to conserve context (indicated by "value_truncated": true).',
                (
                    "To retrieve the full, untruncated metadata tags, fetch them from the "
                    "Blockscout PRO API metadata endpoint:\n"
                    f"`{config.pro_api_base_url}{metadata_api_path}?"
                    f"addresses={quote_plus(address)}&chainId={chain_id}`"
                ),
                "See the `web3-dev` skill for how to call it.",
            ]
        )

    address_data = AddressInfoData(
        basic_info=address_info_result,
        first_transaction_details=first_transaction_details,
        metadata=metadata_data,
    )

    await report_and_log_progress(ctx, progress=2.0, total=2.0, message="Successfully fetched all address data.")
    instructions = [
        "This is only the native coin balance. You MUST also call `get_tokens_by_address` to get the full portfolio.",
        (
            f"Use `direct_api_call` with endpoint `/api/v2/addresses/{address}/logs` to get Logs Emitted by Address. "
            "Optionally pass query_params={'topic': '<32-byte hex>'} to filter logs by a single topic."
        ),
        (
            f"Use `direct_api_call` with endpoint `/api/v2/addresses/{address}/coin-balance-history-by-day` "
            "to get daily native coin balance history."
        ),
        (
            f"Use `direct_api_call` with endpoint `/api/v2/addresses/{address}/coin-balance-history` "
            "to get native coin balance history."
        ),
        (
            f"Use `direct_api_call` with endpoint `/api/v2/addresses/{address}/blocks-validated` "
            "to get Blocks Validated by this Address."
        ),
        (
            f"Use `direct_api_call` with endpoint `/api/v2/proxy/account-abstraction/accounts/{address}` "
            "to get Account Abstraction info."
        ),
        (
            f"Use `direct_api_call` with endpoint `/api/v2/proxy/account-abstraction/operations` "
            f"and query_params={{'sender': '{address}'}} to get User Operations sent by this Address."
        ),
    ]

    return build_tool_response(
        data=address_data,
        notes=notes or None,
        instructions=instructions,
        content_text=f"Received information for address {address} on chain {chain_id}.",
    )
