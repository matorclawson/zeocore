"""OpenPassword refusals when a connection changes after enrolment."""

from __future__ import annotations

import pytest

from tests.test_integrations.hosted.test_broker_contract_1_2_1 import (
    CONFLICT,
    EFFECT,
    READ,
    _answer,
)
from tests.test_integrations.hosted.test_transport import request
from zeo_core.integrations.hosted import (
    OPENPASSWORD_CAPABILITIES_HEADER,
    HostedClientError,
    HostedConnectionChangedError,
    HostedRequestChangedError,
)

CODE = "connection_binding_changed"


@pytest.mark.parametrize("operation", [EFFECT, READ])
@pytest.mark.parametrize("status", [400, 409])
@pytest.mark.parametrize(
    "body",
    [{"detail": CODE}, {"code": CODE}, {"detail": "refused", "code": CODE}],
)
def test_a_changed_connection_is_read_from_the_code_or_the_detail(
    operation: str, status: int, body: object
) -> None:
    sent, hosted = _answer(status, body)
    with pytest.raises(HostedConnectionChangedError, match="repair it"):
        hosted.invoke(request(operation))
    assert len(sent) == 1
    assert "expected-binding" in sent[0].headers[OPENPASSWORD_CAPABILITIES_HEADER]


@pytest.mark.parametrize(
    "body",
    [
        {"detail": "refused", "code": CODE + "."},
        {"detail": "refused", "code": CODE.upper()},
        {"detail": "refused", "code": [CODE]},
        {"detail": [CODE], "code": [CODE]},
        {"detail": {"message": CODE}},
        [CODE],
    ],
)
def test_only_the_exact_code_names_a_changed_connection(body: object) -> None:
    sent, hosted = _answer(400, body)
    with pytest.raises(HostedClientError, match="refused") as caught:
        hosted.invoke(request(EFFECT))
    assert not isinstance(caught.value, HostedConnectionChangedError)
    assert len(sent) == 1


@pytest.mark.parametrize("status", [403, 422])
def test_the_code_is_ignored_on_other_statuses(status: int) -> None:
    _, hosted = _answer(status, {"detail": CODE})
    with pytest.raises(HostedClientError) as caught:
        hosted.invoke(request(EFFECT))
    assert not isinstance(caught.value, HostedConnectionChangedError)


def test_a_409_with_connection_changed_detail_has_the_same_reason() -> None:
    sent, hosted = _answer(409, {"detail": "Connection changed"})
    with pytest.raises(HostedConnectionChangedError):
        hosted.invoke(request(EFFECT))
    assert len(sent) == 1


def test_a_changed_request_under_a_used_key_is_still_its_own_reason() -> None:
    sent, hosted = _answer(
        400, {"detail": CONFLICT, "code": "request_changed_under_key"}
    )
    with pytest.raises(HostedRequestChangedError):
        hosted.invoke(request(EFFECT))
    assert len(sent) == 1
