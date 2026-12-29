# SPDX-License-Identifier: LicenseRef-Blockscout
"""Unit tests for the API path guards in tools/path_safety.py."""

import pytest

from blockscout_mcp_server.tools.path_safety import build_api_url, quote_path_segment

BASE = "https://api.blockscout.com/1"


@pytest.mark.parametrize(
    "api_path",
    [
        "/../api/json/config",
        "../api/json/config",
        "/../999999/api/v2/stats",
        "/api/../../api/json/config",
        "/api/v2/..",
        "/./api/eth-rpc",
        "/%2e%2e/api/json/config",
        "/.%2E/api/json/config",
        "/..%2fapi/json/config",
        "/%252e%252e/api/json/config",
        "/..\\api/json/config",
        "/..%5capi/json/config",
    ],
)
def test_build_api_url_rejects_dot_segments(api_path):
    with pytest.raises(ValueError, match="path segments are not allowed"):
        build_api_url(BASE, api_path)


@pytest.mark.parametrize("api_path", ["/api/v2/stats?x=1", "/api/v2/stats#frag"])
def test_build_api_url_rejects_query_and_fragment(api_path):
    with pytest.raises(ValueError, match="query strings and fragments"):
        build_api_url(BASE, api_path)


def test_build_api_url_rejects_excessive_percent_encoding():
    with pytest.raises(ValueError, match="too many levels"):
        build_api_url(BASE, "/%" + "25" * 10 + "2e")


@pytest.mark.parametrize(
    ("api_path", "expected"),
    [
        ("/api/v2/stats", f"{BASE}/api/v2/stats"),
        ("api/v2/stats", f"{BASE}/api/v2/stats"),
        ("/json-rpc", f"{BASE}/json-rpc"),
        ("/", f"{BASE}/"),
        ("/api/v2/files/v1..2/.well-known", f"{BASE}/api/v2/files/v1..2/.well-known"),
        ("//other.example/x", f"{BASE}/other.example/x"),
    ],
)
def test_build_api_url_keeps_legitimate_paths_under_base(api_path, expected):
    assert build_api_url(BASE, api_path) == expected


def test_build_api_url_supports_base_without_path():
    url = build_api_url("https://api.blockscout.com", "/services/metadata/api/v1/metadata")
    assert url == "https://api.blockscout.com/services/metadata/api/v1/metadata"


@pytest.mark.parametrize("value", ["0xAbC123", "19000000", "blockscout.eth"])
def test_quote_path_segment_leaves_normal_identifiers_unchanged(value):
    assert quote_path_segment(value) == value


def test_quote_path_segment_encodes_delimiters():
    assert quote_path_segment("a/b?c#d") == "a%2Fb%3Fc%23d"
