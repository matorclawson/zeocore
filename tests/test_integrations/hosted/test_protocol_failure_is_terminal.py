"""OpenPassword protocol failures are terminal, including on HTTP errors."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

import httpx
import pytest

from tests.test_integrations.hosted.test_transport import (
    NOW,
    request,
    response,
    session,
    transport,
)
from zeo_core.integrations.hosted import (
    OPENPASSWORD_PROTOCOL_HEADER,
    HostedClientError,
    InMemorySecureSessionStore,
    PairingPendingError,
)

Answer = Callable[[int, object, httpx.Request], httpx.Response]
# A missing header: not from OpenPassword. Another value, or two: a mismatch.
PROTOCOL_FAILURE = "did not come from OpenPassword|protocol version is incompatible"
REFUSAL = {"detail": "operation not allowed"}


def headerless(
    status: int, payload: object, http_request: httpx.Request
) -> httpx.Response:
    return httpx.Response(status, json=payload, request=http_request)


def wrong_version(
    status: int, payload: object, http_request: httpx.Request
) -> httpx.Response:
    return httpx.Response(
        status,
        json=payload,
        headers={OPENPASSWORD_PROTOCOL_HEADER: "2"},
        request=http_request,
    )


def doubled(
    status: int, payload: object, http_request: httpx.Request
) -> httpx.Response:
    return httpx.Response(
        status,
        json=payload,
        headers=[
            (OPENPASSWORD_PROTOCOL_HEADER, "1"),
            (OPENPASSWORD_PROTOCOL_HEADER, "1"),
        ],
        request=http_request,
    )


BAD_HEADERS = pytest.mark.parametrize(
    "answer", [headerless, wrong_version, doubled], ids=["missing", "v2", "twice"]
)


@BAD_HEADERS
@pytest.mark.parametrize("status", [200, 403, 429, 502, 503])
def test_the_one_retried_operation_is_not_retried_on_a_protocol_failure(
    answer: Answer, status: int
) -> None:
    """``google.drive.file.download`` may be sent twice, but only on no answer."""

    sent: list[httpx.Request] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        sent.append(http_request)
        return answer(status, REFUSAL, http_request)

    hosted, store = transport(httpx.MockTransport(handler))
    store.save(session(NOW))

    with pytest.raises(HostedClientError, match=PROTOCOL_FAILURE):
        hosted.invoke(request("google.drive.file.download"))
    assert len(sent) == 1


def test_a_403_with_the_protocol_header_is_refused_once() -> None:
    sent: list[httpx.Request] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        sent.append(http_request)
        return response(403, REFUSAL, request=http_request)

    hosted, store = transport(httpx.MockTransport(handler))
    store.save(session(NOW))

    with pytest.raises(HostedClientError, match="hosted request was refused"):
        hosted.invoke(request("google.drive.file.download"))
    assert len(sent) == 1


@BAD_HEADERS
def test_an_untrusted_protocol_body_is_never_read_as_a_refusal(answer: Answer) -> None:
    def handler(http_request: httpx.Request) -> httpx.Response:
        return answer(403, REFUSAL, http_request)

    hosted, store = transport(httpx.MockTransport(handler))
    store.save(session(NOW))

    with pytest.raises(HostedClientError) as caught:
        hosted.invoke(request())
    assert "refused" not in str(caught.value)


@BAD_HEADERS
def test_a_protocol_failure_on_refresh_is_not_retried_and_keeps_the_session(
    answer: Answer,
) -> None:
    sent: list[str] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        sent.append(http_request.url.path)
        return answer(401, {"code": "invalid_grant"}, http_request)

    store = InMemorySecureSessionStore()
    stale = session(NOW - timedelta(minutes=20))
    store.save(stale)
    hosted, _ = transport(httpx.MockTransport(handler), store)

    with pytest.raises(HostedClientError, match=PROTOCOL_FAILURE):
        hosted.invoke(request())
    assert sent == ["/v1/device/token/refresh"]
    assert store.load() == stale


@BAD_HEADERS
def test_a_headerless_pending_answer_ends_pairing(answer: Answer) -> None:
    def handler(http_request: httpx.Request) -> httpx.Response:
        if http_request.url.path == "/v1/device/authorizations":
            return response(
                200,
                {
                    "pairing_id": "pair-1",
                    "device_code": "device-code",
                    "user_code": "ABCD-EFGH",
                    "verification_url": "https://pass.zeo.ac/pair",
                    "expires_at": (NOW + timedelta(minutes=10)).isoformat(),
                    "interval_seconds": 5,
                },
                request=http_request,
            )
        return answer(428, {"code": "authorization_pending"}, http_request)

    hosted, _ = transport(httpx.MockTransport(handler))
    challenge = hosted.begin_pairing(device_name="studio")

    with pytest.raises(HostedClientError, match=PROTOCOL_FAILURE) as caught:
        hosted.poll_pairing(challenge)
    assert not isinstance(caught.value, PairingPendingError)
