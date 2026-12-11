"""Verify that update redirects stay on the supported remote transports."""

from http.client import HTTPMessage
from io import BytesIO
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from processforge_core.maintenance.transfer import _UpdateRedirectHandler


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_update_redirect_allows_supported_remote_transport(scheme: str) -> None:
    """Keep redirects to an HTTP or HTTPS asset host available."""
    location = f"{scheme}://assets.example.test/update.json"
    redirect = _UpdateRedirectHandler().redirect_request(
        Request("https://updates.example.test/latest"),
        BytesIO(),
        302,
        "Found",
        HTTPMessage(),
        location,
    )
    assert redirect is not None and redirect.full_url == location


def test_update_redirect_rejects_unsupported_transport() -> None:
    """Reject other protocols before the redirect request is opened."""
    with pytest.raises(HTTPError, match="Unsupported update redirect scheme"):
        _UpdateRedirectHandler().redirect_request(
            Request("https://updates.example.test/latest"),
            BytesIO(),
            302,
            "Found",
            HTTPMessage(),
            "ftp://assets.example.test/update.json",
        )
