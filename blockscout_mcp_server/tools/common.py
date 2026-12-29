# SPDX-License-Identifier: LicenseRef-Blockscout
import base64
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import anyio
import httpx
from mcp.server.fastmcp import Context

from blockscout_mcp_server.cache import ChainsListCache, ProApiConfigCache
from blockscout_mcp_server.client_meta import get_header_case_insensitive
from blockscout_mcp_server.config import config
from blockscout_mcp_server.constants import (
    INPUT_DATA_TRUNCATION_LIMIT,
    LOG_DATA_TRUNCATION_LIMIT,
    SERVER_VERSION,
    SESSION_BUDGET_NOTE_TEMPLATE,
)
from blockscout_mcp_server.models import NextCallInfo, PaginationInfo, ToolResponse
from blockscout_mcp_server.pro_api_key_context import (
    _credit_sink,
    client_supplied_valid_key,
    require_pro_api_key,
    resolve_pro_api_key,
)
from blockscout_mcp_server.session_gate import get_effective_max_calls, get_remaining_budget
from blockscout_mcp_server.tools.path_safety import build_api_url

logger = logging.getLogger(__name__)


def _create_httpx_client(*, timeout: float) -> httpx.AsyncClient:
    """Return an AsyncClient pre-configured for Blockscout tooling.

    Args:
        timeout: The timeout value (in seconds) for the HTTP client.

    Returns:
        An instance of httpx.AsyncClient with the specified timeout and
        `follow_redirects` set to ``True``.

    Note:
        The client is created with ``follow_redirects=True`` so all requests
        automatically handle HTTP redirects.
    """

    return httpx.AsyncClient(timeout=timeout, follow_redirects=True)


def _capture_credits_remaining(response: Any) -> None:
    """Record the ``x-credits-remaining`` header value into the current CreditSink.

    This is a pure side effect — it never changes the response, never raises,
    and is a no-op when no sink is established for the current context (i.e.
    ``_credit_sink.get()`` is ``None``).

    Defensive design:
    - Reads headers via ``getattr(response, "headers", {})`` so mock responses
      without a ``headers`` attribute do not raise.
    - Uses ``get_header_case_insensitive`` (same helper as the PRO API key
      extraction) so casing behaviour matches the rest of the codebase.
    - Requires ``isinstance(value, str)`` before parsing: ``float(MagicMock())``
      returns ``1.0`` without raising (MagicMock implements ``__float__``), so
      the type guard is mandatory — without it a mocked/headerless path would
      silently capture a bogus ``1.0`` and emit a false low-credits note.
    - Wraps the numeric parse in ``try/except (TypeError, ValueError)`` so a
      non-numeric string header still yields no capture rather than an error.
    - Parses as ``float`` because the header is a serialised Decimal and can be
      negative (paid plans served while overdrawn).
    """
    sink = _credit_sink.get()
    if sink is None:
        return

    headers = getattr(response, "headers", {})
    raw = get_header_case_insensitive(headers, "x-credits-remaining", "")

    # Require a real, non-empty str before parsing.  A MagicMock or any other
    # non-str value must be silently ignored.
    if not isinstance(raw, str) or not raw.strip():
        return

    try:
        sink.record(float(raw))
    except (TypeError, ValueError):
        pass


class ChainNotFoundError(ValueError):
    """Exception raised when a chain ID cannot be found or resolved to a Blockscout URL."""

    pass


class ResponseTooLargeError(Exception):
    """Exception raised when a response exceeds the configured size limit."""

    pass


class CreditsExhaustedError(Exception):
    """Exception raised when the Blockscout PRO API rejects a request due to credit exhaustion (HTTP 402, body {"error": "Out of credits"})."""  # noqa: E501

    pass


chains_list_cache = ChainsListCache()
pro_api_config_cache = ProApiConfigCache()


async def _fetch_pro_api_config() -> dict[str, str]:
    async with _create_httpx_client(timeout=config.pro_api_config_timeout) as client:
        response = await client.get(config.pro_api_config_url)
    response.raise_for_status()
    payload = response.json()

    chains = payload.get("chains") if isinstance(payload, dict) else None
    if not isinstance(chains, dict):
        raise ValueError("PRO API config response missing or invalid 'chains' key")

    return {str(chain_id): str(url).rstrip("/") for chain_id, url in chains.items() if isinstance(url, str) and url}


async def ensure_pro_api_config() -> dict[str, str]:
    cached = pro_api_config_cache.get_if_fresh()
    if cached is not None:
        return cached

    async with pro_api_config_cache.lock:
        cached = pro_api_config_cache.get_if_fresh()
        if cached is not None:
            return cached
        stale = pro_api_config_cache.chain_urls_snapshot
        if stale is not None and not pro_api_config_cache.can_retry_refresh():
            return stale
        try:
            chain_urls = await _fetch_pro_api_config()
            pro_api_config_cache.store_snapshot(chain_urls)
            chains_list_cache.invalidate()
            return chain_urls
        except (httpx.HTTPStatusError, httpx.RequestError, ValueError, OSError):
            stale = pro_api_config_cache.chain_urls_snapshot
            if stale is not None:
                pro_api_config_cache.mark_refresh_failure()
                logger.warning("PRO API config fetch failed; serving stale snapshot")
                return stale
            raise


async def ensure_chain_supported(chain_id: str) -> None:
    """Validate that a chain ID is supported by the Blockscout API.

    Obtains the chain map via :func:`ensure_pro_api_config` (inheriting its
    caching, stale-snapshot fallback, and refresh-cooldown behaviour) and
    raises :class:`ChainNotFoundError` when the chain is absent.

    Args:
        chain_id: The chain identifier to validate.

    Raises:
        ChainNotFoundError: If the chain ID is not present in the supported
            chain map returned by :func:`ensure_pro_api_config`.
    """
    chain_urls = await ensure_pro_api_config()
    if chain_id not in chain_urls:
        raise ChainNotFoundError(f"Chain ID '{chain_id}' is not supported by the Blockscout API.")


def _extract_http_error_details(response: httpx.Response) -> str:
    details = ""
    raw_text = response.text or ""

    try:
        body = response.json()
    except (json.JSONDecodeError, ValueError):
        body = None

    if isinstance(body, dict):
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            messages = []
            for item in errors:
                if isinstance(item, dict):
                    title = item.get("title") or "Error"
                    detail = item.get("detail") or ""
                    message = f"{title}: {detail}" if detail else title
                    source = item.get("source")
                    pointer = source.get("pointer") if isinstance(source, dict) else None
                    if pointer:
                        message = f"{message} (at {pointer})"
                    messages.append(message)
                elif isinstance(item, str):
                    messages.append(item)
            if messages:
                details = "; ".join(messages)

        if not details:
            message = body.get("message")
            if isinstance(message, str) and message:
                details = message

        if not details:
            error = body.get("error")
            if isinstance(error, str) and error:
                details = error

    if not details:
        details = raw_text[:200] if raw_text else ""

    return details


async def make_blockscout_request(
    chain_id: str, api_path: str, params: dict[str, Any] | None = None, *, timeout: float | None = None
) -> dict:
    """
    Make a GET request to the Blockscout PRO API.

    Args:
        chain_id: The chain identifier (e.g. '1' for Ethereum mainnet)
        api_path: The API path to request, e.g. '/api/v2/blocks/19000000'
        params: Optional query parameters
        timeout: Optional override for the HTTP request timeout in seconds.
            When None, uses the heavy timeout (config.bs_timeout, default 120s).
            Pass config.bs_light_timeout (20s) for simple point-lookup endpoints.

    Returns:
        The JSON response as a dictionary. If the API returns a JSON null body, returns an empty dictionary {}.

    Raises:
        ValueError: If no effective PRO API key is configured (neither a server-side nor a client-supplied key)
        ChainNotFoundError: If the chain_id is not supported
        CreditsExhaustedError: If the PRO API returns HTTP 402 (credit allowance depleted)
        httpx.HTTPStatusError: If the HTTP request returns a non-402 error status code
        httpx.TimeoutException: If the request times out
        httpx.RequestError: For transport-level errors after final retry

    Retry behavior:
        This helper performs a small, conservative retry for transient, transport-level
        failures (e.g., incomplete chunked reads) that can occur with upstream
        infrastructure. The policy intentionally:

        - Applies only to idempotent GET requests (this function is GET-only)
        - Retries up to 3 attempts on httpx.RequestError (not on HTTPStatusError)
        - Uses short exponential backoff (0.5s, 1.0s)

        Rationale: Integration and production traffic can occasionally hit flaky
        network conditions. Centralizing minimal retries here improves robustness
        for all tools and REST endpoints without masking persistent API errors.
    """
    require_pro_api_key("data access")
    # Validate per request: cheap on a warm cache; keeps this helper the one chokepoint no caller can bypass.
    await ensure_chain_supported(chain_id)
    base_url = f"{config.pro_api_base_url}/{chain_id}"
    return await _make_blockscout_http_request(
        method="GET",
        base_url=base_url,
        api_path=api_path,
        retry_exceptions=(httpx.RequestError,),
        headers=_pro_api_headers(),
        params=params,
        timeout=timeout,
    )


async def make_blockscout_post_request(
    chain_id: str,
    api_path: str,
    json_body: dict[str, Any],
    params: dict[str, Any] | None = None,
    *,
    timeout: float | None = None,
) -> dict:
    """Make a POST request to the Blockscout PRO API.

    Args:
        chain_id: The chain identifier (e.g. '1' for Ethereum mainnet)
        api_path: The API path to request, e.g. '/json-rpc'
        json_body: The JSON body for the POST request
        params: Optional query parameters
        timeout: Optional override for the HTTP request timeout in seconds.

    Raises:
        ValueError: If no effective PRO API key is configured (neither a server-side nor a client-supplied key)
        ChainNotFoundError: If the chain_id is not supported
        CreditsExhaustedError: If the PRO API returns HTTP 402 (credit allowance depleted)

    Retry behavior is intentionally strict because POST requests are not idempotent:
    retries occur only for connection-establishment failures (ConnectError,
    ConnectTimeout), where the request body is known not to have reached upstream.
    """
    require_pro_api_key("data access")
    # Validate per request: cheap on a warm cache; keeps this helper the one chokepoint no caller can bypass.
    await ensure_chain_supported(chain_id)
    base_url = f"{config.pro_api_base_url}/{chain_id}"
    return await _make_blockscout_http_request(
        method="POST",
        base_url=base_url,
        api_path=api_path,
        retry_exceptions=(httpx.ConnectError, httpx.ConnectTimeout),
        headers=_pro_api_headers(),
        json_body=json_body,
        params=params,
        timeout=timeout,
    )


async def _make_blockscout_http_request(
    method: Literal["GET", "POST"],
    base_url: str,
    api_path: str,
    retry_exceptions: tuple[type[Exception], ...],
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    *,
    timeout: float | None = None,
) -> dict:
    effective_timeout = timeout if timeout is not None else config.bs_timeout
    async with _create_httpx_client(timeout=effective_timeout) as client:
        local_params = dict(params) if params is not None else {}

        url = build_api_url(base_url, api_path)

        last_error: Exception | None = None
        for attempt in range(config.bs_request_max_retries):
            try:
                if method == "GET":
                    response = await client.get(url, params=local_params, headers=headers)
                else:
                    response = await client.post(url, json=json_body, params=local_params, headers=headers)
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 402:
                        raise CreditsExhaustedError(
                            "Blockscout PRO API credits exhausted (HTTP 402): the API key's credit allowance is "
                            "depleted. Top up credits or wait for the daily reset; retrying will not succeed until "
                            "credits are replenished."
                        ) from e
                    details = _extract_http_error_details(e.response)
                    reason = e.response.reason_phrase or "Error"
                    message = f"{e.response.status_code} {reason}"
                    if details:
                        message = f"{message} - Details: {details}"
                    raise httpx.HTTPStatusError(message, request=e.request, response=e.response) from e
                data = response.json()
                # Capture remaining credits as a side effect on the success
                # path only.  This is intentionally kept separate from the
                # 402-exhaustion error path above.
                _capture_credits_remaining(response)
                return data if data is not None else {}
            except retry_exceptions as e:
                last_error = e
                if attempt == (config.bs_request_max_retries - 1):
                    break
                await anyio.sleep(0.5 * (2**attempt))
        assert last_error is not None
        raise last_error


def _pro_api_headers() -> dict[str, str]:
    """Return HTTP headers for Blockscout PRO API requests.

    Always includes ``User-Agent`` and ``Accept: application/json``.
    When ``resolve_pro_api_key()`` returns a non-empty key, also includes
    ``Authorization: Bearer <key>``.  Callers are expected to skip the
    request entirely when no key is configured (see ``make_metadata_request``),
    so the keyless branch here is purely defensive: it omits the
    ``Authorization`` header rather than sending a bare ``Bearer`` token.

    ``resolve_pro_api_key()`` may raise ``ValueError`` for a malformed
    client key — that propagation is intended and must not be caught here.
    """
    headers: dict[str, str] = {
        "User-Agent": f"{config.mcp_user_agent}/{SERVER_VERSION}",
        "Accept": "application/json",
    }
    effective_key = resolve_pro_api_key()
    if effective_key:
        headers["Authorization"] = f"Bearer {effective_key}"
    return headers


async def make_bens_request(api_path: str, params: dict | None = None) -> dict:
    """
    Make a GET request to the BENS API.

    Args:
        api_path: The API path to request, e.g. '/api/v1/1/domains/blockscout.eth'
        params: Optional query parameters

    Returns:
        The JSON response as a dictionary

    Raises:
        httpx.HTTPStatusError: If the HTTP request returns an error status code
        httpx.TimeoutException: If the request times out
    """
    async with _create_httpx_client(timeout=config.bens_timeout) as client:
        url = build_api_url(config.bens_url, api_path)
        response = await client.get(url, params=params)
        response.raise_for_status()
        return response.json()


async def make_chainscout_request(api_path: str, params: dict | None = None) -> dict:
    """
    Make a GET request to the Chainscout API.

    Args:
        api_path: The API path to request, e.g. '/api/chains/list'
        params: Optional query parameters

    Returns:
        The JSON response as a dictionary

    Raises:
        httpx.HTTPStatusError: If the HTTP request returns an error status code
        httpx.TimeoutException: If the request times out
    """
    async with _create_httpx_client(timeout=config.chainscout_timeout) as client:
        url = f"{config.chainscout_url}{api_path}"
        response = await client.get(url, params=params)
        response.raise_for_status()
        return response.json()


async def make_metadata_request(api_path: str, params: dict | None = None) -> dict:
    """
    Make an authenticated GET request to the Blockscout PRO API metadata endpoint.

    Authenticates via the effective PRO API key — either a client-supplied key
    or the server-side ``BLOCKSCOUT_PRO_API_KEY`` environment variable — sent as
    a ``Bearer`` token scoped only to this request.  The ``User-Agent`` and
    ``Accept`` headers are also attached here, not on the shared httpx client,
    so the key never leaks to other upstreams.

    When no effective key is configured (neither a server-side nor a
    client-supplied key) the request is skipped entirely: a ``ValueError`` is
    raised before any network call so the server never issues a request the PRO
    API is guaranteed to reject. Callers treat this like any other metadata
    failure (the ``metadata`` field is null with an explanatory note).

    This helper routes through the shared ``_make_blockscout_http_request`` core
    and therefore inherits the same conservative GET retry policy
    (``httpx.RequestError`` retries) and ``"<code> <reason> - Details: …"``
    error enrichment as ``make_blockscout_request``.  The metadata endpoint is
    not chain-scoped, so this helper calls the low-level core directly with
    ``base_url=config.pro_api_base_url`` — bypassing ``ensure_chain_supported``
    and the ``/{chain_id}`` segment that ``make_blockscout_request`` would add.

    Args:
        api_path: The API path to request
        params: Optional query parameters

    Returns:
        The JSON response as a dictionary.  A JSON ``null`` response body is
        normalized to ``{}``.

    Raises:
        ValueError: If no effective PRO API key is configured (neither a server-side
            ``BLOCKSCOUT_PRO_API_KEY`` nor a client-supplied key)
        CreditsExhaustedError: If the PRO API returns HTTP 402 (credit allowance depleted)
        httpx.HTTPStatusError: If the HTTP request returns a non-402 error status code
        httpx.TimeoutException: If the request times out (retried as a subclass
            of ``httpx.RequestError`` before being surfaced)
        httpx.RequestError: For transport-level errors surfaced after the final
            retry
    """
    require_pro_api_key("address metadata")
    return await _make_blockscout_http_request(
        method="GET",
        base_url=config.pro_api_base_url,
        api_path=api_path,
        retry_exceptions=(httpx.RequestError,),
        headers=_pro_api_headers(),
        params=params,
        timeout=config.metadata_timeout,
    )


async def make_request_with_periodic_progress(
    ctx: Context,
    request_function: Callable[..., Awaitable[dict]],  # e.g., make_blockscout_request
    request_args: dict[str, Any],  # Args for request_function
    total_duration_hint: float,  # e.g., config.bs_timeout
    progress_interval_seconds: float = 15.0,
    in_progress_message_template: str = "Query in progress... ({elapsed_seconds:.0f}s / {total_hint:.0f}s)",
    tool_overall_total_steps: float = 2.0,
    current_step_number: float = 2.0,  # 1-indexed
    current_step_message_prefix: str = "Fetching data",
) -> dict:
    """
    Execute a request function with periodic progress updates.

    This wrapper provides periodic progress reports while waiting for potentially long-running
    API calls, helping clients understand that the server is still working.

    Args:
        ctx: MCP Context for progress reporting
        request_function: The async function to call (e.g., make_blockscout_request)
        request_args: Dictionary of arguments to pass to request_function
        total_duration_hint: Expected duration in seconds (for progress calculation)
        progress_interval_seconds: How often to report progress (default 15s)
        in_progress_message_template: Template for progress messages
        tool_overall_total_steps: Total steps in the overall tool (for multi-step tools)
        current_step_number: Which step this request represents (1-indexed)
        current_step_message_prefix: Prefix for progress messages

    Returns:
        The result from request_function

    Raises:
        Any exception raised by request_function
    """
    start_time = time.monotonic()
    api_call_done_event = anyio.Event()
    api_result = None
    api_exception = None

    async def _api_task():
        """Execute the actual API call."""
        nonlocal api_result, api_exception
        try:
            api_result = await request_function(**request_args)
        except Exception as e:
            api_exception = e
        finally:
            api_call_done_event.set()

    async def _progress_task():
        """Periodically report progress while the API call is running."""
        while not api_call_done_event.is_set():
            elapsed_seconds = time.monotonic() - start_time

            # Calculate progress within this step (don't exceed 100% for this step)
            progress_within_step = min(elapsed_seconds / total_duration_hint, 1.0)

            # Calculate overall progress across all tool steps
            overall_progress = (current_step_number - 1) + progress_within_step

            # Round progress to 3 decimal places for cleaner display
            overall_progress_rounded = round(overall_progress, 3)

            # Format the progress message
            formatted_message = f"{current_step_message_prefix}: {in_progress_message_template.format(elapsed_seconds=elapsed_seconds, total_hint=total_duration_hint)}"  # noqa: E501

            # Report progress to client
            await report_and_log_progress(
                ctx,
                progress=overall_progress_rounded,
                total=tool_overall_total_steps,
                message=formatted_message,
            )

            # Wait for the next progress interval or until API call completes
            with anyio.move_on_after(progress_interval_seconds):
                await api_call_done_event.wait()

    # Start both tasks concurrently
    async with anyio.create_task_group() as tg:
        # Start the API call task
        tg.start_soon(_api_task)

        # Start the progress reporting task
        tg.start_soon(_progress_task)

        # Wait for the API call to complete
        await api_call_done_event.wait()

    # Report final progress and handle results
    if api_exception:
        # Report failure
        await ctx.report_progress(
            progress=round(current_step_number, 3),  # Mark this step as complete (even if failed)
            total=tool_overall_total_steps,
            message=f"{current_step_message_prefix}: Failed. Error: {str(api_exception)}",
        )
        raise api_exception
    else:
        # Report success
        await ctx.report_progress(
            progress=round(current_step_number, 3),  # Mark this step as 100% complete
            total=tool_overall_total_steps,
            message=f"{current_step_message_prefix}: Completed.",
        )
        return api_result


class InvalidCursorError(ValueError):
    """Raised when a pagination cursor is malformed or invalid."""

    pass


def encode_cursor(params: dict) -> str:
    """JSON-serializes and Base64URL-encodes pagination parameters."""
    if not params:
        return ""
    json_string = json.dumps(params, separators=(",", ":"))
    return base64.urlsafe_b64encode(json_string.encode("utf-8")).decode("utf-8")


def decode_cursor(cursor: str) -> dict:
    """Decodes and JSON-deserializes a cursor string."""
    if not cursor:
        raise InvalidCursorError("Cursor cannot be empty.")
    try:
        padded_cursor = cursor + "=" * (-len(cursor) % 4)
        json_string = base64.urlsafe_b64decode(padded_cursor.encode("utf-8")).decode("utf-8")
        return json.loads(json_string)
    except (TypeError, ValueError, json.JSONDecodeError, base64.binascii.Error) as e:
        raise InvalidCursorError("Invalid or expired cursor provided.") from e


def _recursively_truncate_and_flag_long_strings(data: Any) -> tuple[Any, bool]:
    """
    Recursively traverses a data structure to find and truncate long strings.

    This function handles nested lists, tuples, and dictionaries. When a string
    exceeds INPUT_DATA_TRUNCATION_LIMIT, it's replaced with a dictionary
    indicating that truncation occurred.

    Args:
        data: The data to process (can be any type).

    Returns:
        A tuple containing:
        - The processed data with long strings replaced.
        - A boolean flag `was_truncated`, which is True if any string was truncated.
    """  # noqa: E501
    if isinstance(data, str):
        if len(data) > INPUT_DATA_TRUNCATION_LIMIT:
            return {
                "value_sample": data[:INPUT_DATA_TRUNCATION_LIMIT],
                "value_truncated": True,
            }, True
        return data, False

    if isinstance(data, list):
        processed_list = []
        list_truncated = False
        for item in data:
            processed_item, item_truncated = _recursively_truncate_and_flag_long_strings(item)
            processed_list.append(processed_item)
            if item_truncated:
                list_truncated = True
        return processed_list, list_truncated

    if isinstance(data, tuple):
        processed_list = []
        tuple_truncated = False
        for item in data:
            processed_item, item_truncated = _recursively_truncate_and_flag_long_strings(item)
            processed_list.append(processed_item)
            if item_truncated:
                tuple_truncated = True
        return tuple(processed_list), tuple_truncated

    if isinstance(data, dict):
        processed_dict = {}
        dict_truncated = False
        for key, value in data.items():
            processed_value, value_truncated = _recursively_truncate_and_flag_long_strings(value)
            processed_dict[key] = processed_value
            if value_truncated:
                dict_truncated = True
        return processed_dict, dict_truncated

    # For any other data type (int, bool, None, etc.), return it as is.
    return data, False


def _process_and_truncate_log_items(items: list) -> tuple[list, bool]:
    """Truncate large log values.

    Shortens the raw ``data`` field and recursively trims long strings within
    the ``decoded`` dictionary of each item. Returns the processed list and a
    flag indicating whether any truncation occurred.
    """
    processed_items = []
    was_truncated = False
    for item in items:
        item_copy = item.copy()
        data = item_copy.get("data")
        if isinstance(data, str) and len(data) > LOG_DATA_TRUNCATION_LIMIT:
            item_copy["data"] = data[:LOG_DATA_TRUNCATION_LIMIT]
            item_copy["data_truncated"] = True
            was_truncated = True

        decoded = item_copy.get("decoded")
        if isinstance(decoded, dict):
            processed_decoded, decoded_was_truncated = _recursively_truncate_and_flag_long_strings(decoded)
            item_copy["decoded"] = processed_decoded
            if decoded_was_truncated:
                was_truncated = True
        processed_items.append(item_copy)
    return processed_items, was_truncated


def _truncate_constructor_args(
    args: str | list | dict | None,
) -> tuple[str | list | dict | None, bool]:
    """Truncates constructor arguments if they are too large."""

    if isinstance(args, str):
        if len(args) > INPUT_DATA_TRUNCATION_LIMIT:
            return f"{args[:INPUT_DATA_TRUNCATION_LIMIT]}...", True
        return args, False
    if isinstance(args, (list, dict)):  # noqa: UP038
        return _recursively_truncate_and_flag_long_strings(args)
    return args, False


async def report_and_log_progress(
    ctx: Context,
    progress: float,
    total: float | None,
    message: str | None,
) -> None:
    """Reports progress to the client and logs it as an info message."""
    await ctx.report_progress(progress=progress, total=total, message=message)
    log_message = f"Progress: {progress}/{total} - {message}"
    await ctx.info(log_message)


def build_tool_response(
    data: Any,
    data_description: list[str] | None = None,
    notes: list[str] | None = None,
    instructions: list[str] | None = None,
    pagination: PaginationInfo | None = None,
    content_text: str | None = None,
) -> ToolResponse[Any]:
    """
    Construct a standardized ToolResponse object.

    Args:
        data: The main data payload for the response.
        data_description: Optional list of strings describing the data structure.
        notes: Optional list of strings for warnings or contextual notes.
        instructions: Optional list of strings for follow-up actions.
        pagination: Optional PaginationInfo object if the data is paginated.
        content_text: Optional human-readable summary text for MCP content output.

    Returns:
        A ToolResponse instance.
    """
    # Auto-appended notes (low-credits advisory, then the PRO-API-key migration
    # notice) accumulate in a local list and are folded onto the caller's notes
    # once at the end.  Keeping them here — rather than threading a running
    # ``final_notes`` through each branch — means neither branch depends on whether
    # the other fired (no aliasing to reason about), and the caller-supplied list is
    # never mutated in place.
    extra_notes: list[str] = []

    # Low-credits advisory note.  All three conditions must hold:
    # 1. A CreditSink was established for this invocation (sink is not None).
    # 2. A PRO API call actually happened (sink.remaining is not None).
    # 3. The threshold gate is enabled (> 0) and the remaining balance is below it.
    # Silence is the default; emit nothing when any condition is unmet.
    sink = _credit_sink.get()
    if (
        sink is not None
        and sink.remaining is not None
        and config.pro_api_low_credits_threshold > 0
        and sink.remaining < config.pro_api_low_credits_threshold
    ):
        remaining = sink.remaining
        threshold = config.pro_api_low_credits_threshold
        # Display the remaining value as an integer when it is whole (e.g. 4999, not 4999.0).
        remaining_display: int | float = int(remaining) if remaining == int(remaining) else remaining
        advisory = (
            f"⚠️ Blockscout PRO API credits are running low: {remaining_display} credits remaining "
            f"(warning threshold: {threshold}). Top up your account to keep Blockscout PRO API access ready "
            f"for continued high-volume usage — see https://dev.blockscout.com."
        )
        extra_notes.append(advisory)

    # Session-budget note (issue #442).  Set only by the session-gate decorators
    # (`session_gate` / `session_gate_unmetered`) for a metered, non-exempt call;
    # `None` means the gate is disabled, the caller is exempt, or no gate decorator
    # ran, so nothing is appended in those cases.
    remaining_budget = get_remaining_budget()
    if remaining_budget is not None:
        effective_max_calls = get_effective_max_calls()
        if effective_max_calls is None:
            # The two ContextVars are always set as a pair by the session-gate
            # decorators (`session_gate` / `session_gate_unmetered`), so this
            # branch means that invariant broke. Never substitute a config
            # ceiling here — a fabricated ceiling would advertise the wrong
            # limit to the caller and would hide the very bug this branch
            # exists to surface. Omit the note entirely; the response itself
            # is still assembled and returned normally.
            logger.error(
                "session-budget ContextVar pairing invariant broken: remaining budget is set "
                "but effective max_calls is None; omitting session-budget note"
            )
        else:
            extra_notes.append(
                SESSION_BUDGET_NOTE_TEMPLATE.format(remaining=remaining_budget, max_calls=effective_max_calls)
            )

    # Operator-configured PRO-API-key-required migration notice.  Both conditions
    # must hold: the notice is configured (non-empty; Phase 1's validator already
    # stripped it) and the request was not backed by a well-formed client-supplied
    # PRO API key.  Appended last so it never displaces caller-supplied or
    # low-credits notes above.
    if config.pro_api_key_required_notice and not client_supplied_valid_key():
        extra_notes.append(config.pro_api_key_required_notice)

    # Fold the auto-appended notes onto the caller's notes.  When nothing was added,
    # pass the caller's ``notes`` through unchanged (preserving ``None``); otherwise
    # build a fresh list so the caller-supplied list is never mutated in place.
    final_notes: list[str] | None
    if extra_notes:
        final_notes = [*notes, *extra_notes] if notes is not None else extra_notes
    else:
        final_notes = notes

    # Automatically add pagination instructions when pagination is present
    final_instructions = list(instructions) if instructions is not None else []

    if pagination:
        pagination_instructions = [
            "⚠️ MORE DATA AVAILABLE: Use pagination.next_call to get the next page.",
            "Continue calling subsequent pages if you need comprehensive results.",
        ]
        final_instructions.extend(pagination_instructions)

    # Return instructions if they were explicitly provided (even if empty) or if pagination added some
    final_instructions_output = None
    if instructions is not None or pagination is not None:
        final_instructions_output = final_instructions

    return ToolResponse(
        data=data,
        data_description=data_description,
        notes=final_notes,
        instructions=final_instructions_output,
        pagination=pagination,
        content_text=content_text,
    )


def apply_cursor_to_params(cursor: str | None, params: dict) -> None:
    """Decodes a pagination cursor and updates the params dictionary in-place.

    Args:
        cursor: The opaque cursor string from a previous tool response.
        params: The dictionary of query parameters to be updated.

    Raises:
        ValueError: If the cursor is invalid or expired.
    """
    if cursor:
        try:
            decoded_params = decode_cursor(cursor)
            params.update(decoded_params)
        except InvalidCursorError:
            raise ValueError(
                "Invalid or expired pagination cursor. Please make a new request without the cursor to start over."
            )


def create_items_pagination(
    *,
    items: list[dict],
    page_size: int,
    tool_name: str,
    next_call_base_params: dict,
    cursor_extractor: Callable[[dict], dict],
    force_pagination: bool = False,
) -> tuple[list[dict], PaginationInfo | None]:
    """
    Slice items list and generate pagination info if needed.

    Args:
        force_pagination: If True, creates pagination even when items <= page_size,
                         using the last item for cursor generation. Useful when the caller
                         knows there are more pages available despite having few items.
    """
    if len(items) <= page_size and not force_pagination:
        return items, None

    # Determine pagination behavior
    if len(items) > page_size:
        # Normal case: slice items and use item at page_size - 1 for cursor
        sliced_items = items[:page_size]
        last_item_for_cursor = items[page_size - 1]
    else:
        # Force pagination case: use all items and last item for cursor
        sliced_items = items
        last_item_for_cursor = items[-1] if items else None

    # Only create pagination if we have an item to generate cursor from
    if not last_item_for_cursor:
        return sliced_items, None

    next_page_params = cursor_extractor(last_item_for_cursor)
    next_cursor = encode_cursor(next_page_params)

    final_params = next_call_base_params.copy()
    final_params["cursor"] = next_cursor

    pagination = PaginationInfo(
        next_call=NextCallInfo(
            tool_name=tool_name,
            params=final_params,
        )
    )

    return sliced_items, pagination


def extract_log_cursor_params(item: dict) -> dict:
    """Return cursor parameters extracted from a log item."""

    return {
        "block_number": item.get("block_number"),
        "index": item.get("index"),
    }


def extract_advanced_filters_cursor_params(item: dict) -> dict:
    """Return cursor parameters extracted from an advanced-filters item."""

    return {
        "block_number": item.get("block_number"),
        "transaction_index": item.get("transaction_index"),
        "internal_transaction_index": item.get("internal_transaction_index"),
        "token_transfer_batch_index": item.get("token_transfer_batch_index"),
        "token_transfer_index": item.get("token_transfer_index"),
    }
