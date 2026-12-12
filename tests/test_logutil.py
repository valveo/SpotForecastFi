import io
import logging

import httpx
import pytest

from spotforecast.collectors.entsoe import EntsoeClient, EntsoeError
from spotforecast.logutil import RedactingFormatter, redact

TOKEN = "tok-very-secret-123"


def test_redact_masks_query_tokens_and_bearer():
    url = f"https://web-api.tp.entsoe.eu/api?documentType=A44&securityToken={TOKEN}&x=1"
    assert TOKEN not in redact(url)
    assert "securityToken=***&x=1" in redact(url)
    assert TOKEN not in redact(f"?apikey={TOKEN}")
    assert TOKEN not in redact(f"Authorization: Bearer {TOKEN}")


@pytest.fixture
def captured():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter("%(name)s: %(message)s"))
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield stream
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)


def test_request_logging_and_failure_never_show_the_token(captured, monkeypatch):
    """httpx logs the request URL (with the token) at INFO; even at DEBUG nothing leaks."""
    monkeypatch.setattr(logging.getLogger("httpx"), "level", logging.DEBUG)
    ok = EntsoeClient(
        TOKEN, transport=httpx.MockTransport(lambda r: httpx.Response(200)), sleep=lambda s: None
    )
    ok._get({"documentType": "A44"})

    def broken(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    failing = EntsoeClient(TOKEN, transport=httpx.MockTransport(broken), sleep=lambda s: None, max_attempts=2)
    with pytest.raises(EntsoeError) as info:
        failing._get({"documentType": "A44"})
    assert TOKEN not in str(info.value)
    logging.getLogger("spotforecast").exception("prices failed", exc_info=info.value)  # full chain
    out = captured.getvalue()
    assert "securityToken=***" in out  # the request line was logged, masked
    assert TOKEN not in out
