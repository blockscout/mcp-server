# SPDX-License-Identifier: LicenseRef-Blockscout
"""Guards that keep caller-influenced API paths inside their intended URL prefix.

HTTP clients (and some gateways) collapse ``..`` segments, so a path joined onto
``https://host/{chain_id}`` by plain concatenation can leave that prefix while the
request still carries the PRO API key.
"""

import re
from urllib.parse import quote, unquote

import httpx

# Deeper percent-encoding nesting than this has no legitimate use.
_MAX_DECODE_ROUNDS = 5


def quote_path_segment(value: str) -> str:
    """Percent-encode *value* so it always stays a single URL path segment."""
    return quote(str(value), safe="")


def _fully_unquote(path: str) -> str:
    for _ in range(_MAX_DECODE_ROUNDS):
        decoded = unquote(path)
        if decoded == path:
            return path
        path = decoded
    raise ValueError("Invalid API path: too many levels of percent-encoding.")


def build_api_url(base_url: str, api_path: str) -> str:
    """Join *api_path* onto *base_url*, guaranteeing the result stays under it.

    Raises:
        ValueError: If the path contains a query string, a fragment, or dot segments
            (literal, percent-encoded, or backslash-separated), or if the normalized
            URL would fall outside *base_url*.
    """
    if "?" in api_path or "#" in api_path:
        raise ValueError("Invalid API path: query strings and fragments are not allowed in the path.")
    if any(segment in (".", "..") for segment in re.split(r"[/\\]", _fully_unquote(api_path))):
        raise ValueError("Invalid API path: '.' and '..' path segments are not allowed.")

    base = base_url.rstrip("/")
    url = f"{base}/{api_path.lstrip('/')}"

    # Defence in depth: check what the HTTP client will actually send, after its own normalization.
    parsed_base, parsed_url = httpx.URL(base), httpx.URL(url)
    same_origin = (parsed_url.scheme, parsed_url.netloc) == (parsed_base.scheme, parsed_base.netloc)
    if not same_origin or not parsed_url.path.startswith(f"{parsed_base.path.rstrip('/')}/"):
        raise ValueError("Invalid API path: the resulting URL is outside the allowed API prefix.")
    return url
