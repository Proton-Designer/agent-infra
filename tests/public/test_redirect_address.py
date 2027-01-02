"""Where an app is sent back to: an address that two programs could read as two different hosts is none."""

import pytest

from hub.oauth.cimd import valid_redirect_uri


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai/api/mcp/auth_callback",
        "https://chatgpt.com/connector/oauth/a-B_9?x=1&y=%5C",
        "http://127.0.0.1:53682/callback",
        "http://localhost/callback",
    ],
)
def test_the_addresses_real_apps_use_are_taken(uri):
    assert valid_redirect_uri(uri)


@pytest.mark.parametrize("sign", ["\\", "\t", "\n", " ", "\x00", "\x7f"])
@pytest.mark.parametrize("uri", ["https://one.example{}.claude.ai/cb", "https://claude.ai/{}cb"])
def test_a_sign_no_address_may_hold_is_refused(uri, sign):
    assert not valid_redirect_uri(uri.format(sign))
