"""RelayByteHttp and the device transport's relay call."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from pydantic import JsonValue

from tests.test_integrations.hosted.test_transport import transport
from zeo_core.integrations.google.youtube.relay import RELAY_CHUNK_BYTES, RelayByteHttp
from zeo_core.integrations.google.youtube.transfer import (
    ByteResponse,
    FileIdentity,
    ResumableTransfer,
    TransferState,
)
from zeo_core.integrations.hosted.client import (
    HostedClientError,
    HostedStoppedError,
    HostedUnavailableError,
    HostedUnreachableError,
)


LINK = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=u1"


class _Transport:
    def __init__(self, answer: dict[str, JsonValue] | Exception) -> None:
        self.answer = answer
        self.calls: list[dict[str, object]] = []

    def relay_youtube_chunk(
        self,
        *,
        connection_id: str,
        link: str,
        seal: str,
        content_range: str,
        content_type: str,
        body: bytes,
    ) -> dict[str, JsonValue]:
        self.calls.append(
            {
                "connection_id": connection_id,
                "link": link,
                "seal": seal,
                "content_range": content_range,
                "content_type": content_type,
                "body": body,
            }
        )
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _put(transport: _Transport) -> ByteResponse:
    return RelayByteHttp(
        transport, connection_id="con_youtube0001", seal="s", mime_type="video/mp4"
    ).put(
        LINK,
        headers={"Content-Range": "bytes 0-3/10", "Content-Type": "video/mp4"},
        content=b"abcd",
        timeout=1,
    )


def test_relay_translates_youtube_answers() -> None:
    incomplete = _put(
        _Transport(
            {"status": 308, "range": "bytes=0-3", "resource": None, "reason": ""}
        )
    )
    assert (incomplete.status_code, dict(incomplete.headers)) == (
        308,
        {"Range": "bytes=0-3"},
    )
    done = _put(
        _Transport(
            {"status": 200, "range": None, "resource": {"id": "v1"}, "reason": ""}
        )
    )
    assert json.loads(done.text) == {"id": "v1"}
    expired = _put(
        _Transport(
            {"status": 404, "range": None, "resource": None, "reason": "notFound"}
        )
    )
    assert expired.status_code == 404 and "notFound" in expired.text


def test_relay_refusal_is_terminal_and_outage_is_transient() -> None:
    refused = _put(_Transport(HostedClientError("hosted request was refused")))
    assert refused.status_code == 403
    for transient in (
        HostedUnavailableError(),
        HostedUnreachableError("off the private network"),
        HostedClientError("hosted request is pending"),
    ):
        with pytest.raises(httpx.TransportError):
            _put(_Transport(transient))
    stopped = _put(_Transport(HostedStoppedError(control="dispatch", scope="global")))
    assert stopped.status_code == 403 and "relay_stopped" in stopped.text
    missing_status = _put(_Transport({"range": None}))
    assert missing_status.status_code == 400 and "relay_failed" in missing_status.text
    with pytest.raises(ValueError, match="4 MiB"):
        RelayByteHttp(
            _Transport({}), connection_id="c", seal="s", mime_type="video/mp4"
        ).put(
            LINK,
            headers={"Content-Range": "x"},
            content=b"\0" * (RELAY_CHUNK_BYTES + 1),
            timeout=1,
        )


@pytest.mark.parametrize(
    "message",
    [
        "hosted protocol version is incompatible",
        "hosted response did not come from the Broker",
        "hosted response shape is invalid",
        "hosted response exceeds the client limit",
        "hosted redirect is forbidden",
        "paired device session is expired",
        "paired device session is unavailable",
        "managed execution forbids member API fallback",
    ],
)
def test_a_failure_no_retry_can_cure_is_terminal(message: str) -> None:
    answer = _put(_Transport(HostedClientError(message)))
    assert answer.status_code == 400 and "relay_failed" in answer.text


def test_openpassword_refuses_relay_without_sending_http(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"0123456789")
    stat = video.stat()
    sent: list[httpx.Request] = []

    def unexpected(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        pytest.fail("OpenPassword does not offer the upload relay")

    hosted, _ = transport(httpx.MockTransport(unexpected))
    sleeps: list[float] = []
    outcome = ResumableTransfer(
        url=LINK,
        file=FileIdentity(
            path=video, size_bytes=10, mtime_ms=stat.st_mtime_ns // 1_000_000
        ),
        mime_type="video/mp4",
        http=RelayByteHttp(
            hosted, connection_id="con_youtube0001", seal="s", mime_type="video/mp4"
        ),
        sleep=sleeps.append,
    ).run()

    assert outcome.state is TransferState.REFUSED
    assert sent == []
    assert sleeps == []


def test_probes_carry_the_media_type() -> None:
    transport = _Transport(
        {"status": 308, "range": None, "resource": None, "reason": ""}
    )
    RelayByteHttp(transport, connection_id="c", seal="s", mime_type="image/png").put(
        LINK, headers={"Content-Range": "bytes */10"}, content=b"", timeout=1
    )
    assert transport.calls[0]["content_type"] == "image/png"
