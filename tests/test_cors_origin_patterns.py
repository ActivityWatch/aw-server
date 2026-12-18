"""Configured ``cors_origins`` patterns must match a whole origin, not a prefix."""

import re

import pytest

from aw_server.server import AWFlask

_HOST = "127.0.0.1"
_PATTERN = "https://example.com/*"


@pytest.fixture(scope="module")
def client():
    return AWFlask(_HOST, testing=True, cors_origins=[_PATTERN]).test_client()


def _allowed_origin(client, origin):
    r = client.get("/api/0/info", headers={"Origin": origin})
    return r.headers.get("Access-Control-Allow-Origin")


def test_configured_pattern_allows_its_origin(client):
    assert _allowed_origin(client, "https://example.com") == "https://example.com"


@pytest.mark.parametrize(
    "origin",
    [
        "https://example.com.other.test",
        "https://example.comx",
        "https://example.com:8443",
    ],
)
def test_configured_pattern_does_not_match_a_longer_origin(client, origin):
    assert _allowed_origin(client, origin) is None


def test_import_check_uses_whole_origin_match(client):
    r = client.post(
        "/api/0/import",
        json={"buckets": {}},
        headers={"Origin": "https://example.com.other.test"},
    )
    assert r.status_code == 403


@pytest.mark.parametrize(
    "pattern",
    [r"https://a\.example)|(.*", r"(?x)https://a\.example)|(.*"],
)
def test_malformed_pattern_is_rejected_before_it_can_allow_all_origins(pattern):
    with pytest.raises(re.error):
        AWFlask(_HOST, testing=True, cors_origins=[pattern])


def test_builtin_extension_wildcard_still_matches():
    client = AWFlask(_HOST, testing=True).test_client()
    origin = "moz-extension://aabbccddeeff00112233445566778899"
    assert _allowed_origin(client, origin) == origin


def test_pattern_with_leading_flags_still_works():
    client = AWFlask(
        _HOST, testing=True, cors_origins=["(?i)https://EXAMPLE.com/*"]
    ).test_client()
    assert _allowed_origin(client, "https://example.com") == "https://example.com"
    assert _allowed_origin(client, "https://example.com.other.test") is None


@pytest.mark.parametrize("scheme", ["https://", "moz-extension://"])
def test_escaped_parenthesis_in_leading_comment_keeps_whole_origin_match(scheme):
    origin = scheme + "example.com"
    pattern = r"(?# trusted \) origin)(?x)" + scheme + r"example\.com # trusted host"
    client = AWFlask(_HOST, testing=True, cors_origins=[pattern]).test_client()
    assert _allowed_origin(client, origin) == origin
    if scheme == "moz-extension://":
        assert (
            client.get("/api/0/export", headers={"Origin": origin}).status_code != 403
        )
        assert (
            client.get(
                "/api/0/export", headers={"Origin": origin + ".attacker.test"}
            ).status_code
            == 403
        )
    else:
        assert _allowed_origin(client, origin + ".attacker.test") is None


def test_verbose_extension_pattern_with_trailing_comment():
    origin = "moz-extension://aabbcc"
    client = AWFlask(
        _HOST,
        testing=True,
        cors_origins=["(?x)moz-extension://aabbcc # trusted extension"],
    ).test_client()
    assert _allowed_origin(client, origin) == origin
    assert client.get("/api/0/export", headers={"Origin": origin}).status_code != 403
    assert (
        client.get("/api/0/export", headers={"Origin": origin + "d"}).status_code == 403
    )
