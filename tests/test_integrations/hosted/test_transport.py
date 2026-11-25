"""The native transport is fixed-origin, bounded, versioned, and secret-safe."""

from __future__ import annotations

import hashlib
import inspect
import json
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import UnixStreamServer
from threading import Thread

import httpx
import pytest
from pydantic import SecretStr

from zeo_core.integrations.hosted import (
    OPENPASSWORD_HOST_HEADER,
    OPENPASSWORD_PROTOCOL_HEADER,
    OPENPASSWORD_PROTOCOL_VERSION,
    DeviceSession,
    HostedClientError,
    HostedConnectionStatus,
    HostedHostProofError,
    HostedOperationRequest,
    HostedOperationStatus,
    HostedResponseUnreadableError,
    HostedUnreachableError,
    InMemorySecureSessionStore,
    OpenPasswordHTTPTransport,
    PairingPendingError,
)

PRODUCTION = "https://pass.zeo.ac"
HOST_PROOF = "host.1.n.s"
NOW = datetime(2026, 9, 6, 3, 0, tzinfo=UTC)


def session(now: datetime = NOW) -> DeviceSession:
    return DeviceSession(
        device_id="dev_12345678-1234-4234-9234-123456789012",
        access_token=SecretStr("access-authority-canary"),
        refresh_token=SecretStr("refresh-authority-canary"),
        access_expires_at=now + timedelta(minutes=15),
        refresh_expires_at=now + timedelta(days=30),
    )


def response(
    status: int,
    payload: object | None = None,
    *,
    request: httpx.Request,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    merged = {OPENPASSWORD_PROTOCOL_HEADER: OPENPASSWORD_PROTOCOL_VERSION}
    merged.update(headers or {})
    if payload is None:
        return httpx.Response(status, headers=merged, request=request)
    return httpx.Response(status, headers=merged, json=payload, request=request)


def transport(
    handler: httpx.MockTransport,
    store: InMemorySecureSessionStore | None = None,
) -> tuple[OpenPasswordHTTPTransport, InMemorySecureSessionStore]:
    sessions = store or InMemorySecureSessionStore()
    fingerprints: list[str] = []

    def host_proof(fingerprint: str) -> str:
        fingerprints.append(fingerprint)
        return HOST_PROOF

    def check(http_request: httpx.Request) -> httpx.Response:
        assert http_request.headers[OPENPASSWORD_HOST_HEADER] == HOST_PROOF
        assert fingerprints.pop(0) == _fingerprint(http_request)
        return handler.handle_request(http_request)

    client = httpx.Client(
        base_url=PRODUCTION,
        transport=httpx.MockTransport(check),
        follow_redirects=False,
    )
    return (
        OpenPasswordHTTPTransport(
            session_store=sessions,
            http_client=client,
            clock=lambda: NOW,
            host_proof=host_proof,
        ),
        sessions,
    )


def _fingerprint(http_request: httpx.Request) -> str:
    body = http_request.content
    if body:
        assert body == json.dumps(
            json.loads(body), ensure_ascii=False, separators=(",", ":")
        ).encode()
    authorization = http_request.headers.get("Authorization", "").encode()
    material = [
        PRODUCTION,
        http_request.method,
        http_request.url.path,
        hashlib.sha256(authorization).hexdigest(),
        hashlib.sha256(body).hexdigest(),
    ]
    return hashlib.sha256(
        json.dumps(material, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def request(operation: str = "google.drive.file.download") -> HostedOperationRequest:
    return HostedOperationRequest(
        connection_id="con_google_12345678",
        operation_id=operation,
        arguments={"file_id": "file-selected"},
        idempotency_key="same-idempotency-key",
    )


def test_origin_is_fixed_and_supabase_is_not_a_client_configuration() -> None:
    parameters = inspect.signature(OpenPasswordHTTPTransport).parameters
    assert not {
        "supabase_url",
        "supabase_key",
        "service_role",
        "database_url",
        "vault_ref",
    }.intersection(parameters)
    store = InMemorySecureSessionStore()
    for rejected in (
        "https://project.supabase.co",
        "https://user:password@pass.zeo.ac",
        "https://pass.zeo.ac/private",
        "https://pass.zeo.ac?token=value",
    ):
        with pytest.raises(ValueError, match="origin|credentials|path"):
            OpenPasswordHTTPTransport(session_store=store, base_url=rejected)
    local = OpenPasswordHTTPTransport(
        session_store=store,
        base_url="http://127.0.0.1:8080",
        allow_development_origin=True,
    )
    local.close()


def test_pairing_uses_existing_routes_and_requires_protocol_version() -> None:
    seen: list[tuple[str, str]] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        seen.append((http_request.method, http_request.url.path))
        assert (
            http_request.headers[OPENPASSWORD_PROTOCOL_HEADER]
            == OPENPASSWORD_PROTOCOL_VERSION
        )
        if http_request.url.path == "/v1/device/authorizations":
            return response(
                200,
                {
                    "pairing_id": "pair_12345678",
                    "device_code": "device-code-canary",
                    "user_code": "ABCD-EFGH",
                    "verification_url": "https://pass.zeo.ac/device",
                    "expires_at": (NOW + timedelta(minutes=10)).isoformat(),
                    "interval_seconds": 5,
                },
                request=http_request,
            )
        return response(428, {"code": "authorization_pending"}, request=http_request)

    hosted, _store = transport(httpx.MockTransport(handler))
    challenge = hosted.begin_pairing(device_name="Member Mac")
    assert "device-code-canary" not in challenge.model_dump_json()
    with pytest.raises(PairingPendingError, match="pending"):
        hosted.poll_pairing(challenge)
    assert seen == [
        ("POST", "/v1/device/authorizations"),
        ("POST", "/v1/device/token"),
    ]


def test_connection_catalog_is_sanitized_and_grouped_by_service() -> None:
    def handler(http_request: httpx.Request) -> httpx.Response:
        assert http_request.headers["Authorization"] == "Bearer access-authority-canary"
        return response(
            200,
            [
                {
                    "connection_id": "con_google_12345678",
                    "provider": "google_workspace",
                    "external_identity": "member@example.com",
                    "status": "active",
                    "operations": [
                        "google.drive.file.download",
                        "google.docs.document.read",
                    ],
                    "resources": ["file-selected"],
                }
            ],
            request=http_request,
        )

    hosted, store = transport(httpx.MockTransport(handler))
    current = session(NOW)
    store.save(current)
    catalog = hosted.list_connections(current)

    assert {item.service for item in catalog} == {"google.drive", "google.docs"}
    assert all(item.status is HostedConnectionStatus.ACTIVE for item in catalog)
    assert {entry.external_id for item in catalog for entry in item.resources} == {
        "file-selected"
    }
    rendered = "".join(item.model_dump_json() for item in catalog)
    assert "organization_id" not in rendered
    assert "connector_revision" not in rendered
    assert "secret_ref" not in rendered


def test_safe_read_retry_preserves_body_and_effect_never_retries() -> None:
    bodies: list[bytes] = []

    def read_handler(http_request: httpx.Request) -> httpx.Response:
        bodies.append(http_request.content)
        if len(bodies) == 1:
            raise httpx.ConnectError("offline canary", request=http_request)
        return response(
            200,
            {
                "status": "confirmed",
                "execution_id": "execution-read",
                "result": "selected",
            },
            request=http_request,
        )

    hosted, store = transport(httpx.MockTransport(read_handler))
    store.save(session(NOW))
    result = hosted.invoke(request())
    assert result.status is HostedOperationStatus.CONFIRMED
    assert len(bodies) == 2
    assert bodies[0] == bodies[1]
    decoded = json.loads(bodies[0])
    assert decoded["idempotency_key"] == "same-idempotency-key"
    assert "connector_revision" not in decoded

    effect_calls = 0

    def effect_handler(http_request: httpx.Request) -> httpx.Response:
        nonlocal effect_calls
        effect_calls += 1
        raise httpx.ConnectError("uncertain effect", request=http_request)

    effect, effect_store = transport(httpx.MockTransport(effect_handler))
    effect_store.save(session(NOW))
    with pytest.raises(HostedUnreachableError):
        effect.invoke(request("bluesky.post.create"))
    assert effect_calls == 1


def test_expired_access_rotates_before_read_and_persists_new_session() -> None:
    paths: list[str] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        paths.append(http_request.url.path)
        if http_request.url.path == "/v1/device/token/refresh":
            return response(
                200,
                {
                    "device_id": "dev_12345678-1234-4234-9234-123456789012",
                    "access_token": "rotated-access",
                    "refresh_token": "rotated-refresh",
                    "access_expires_at": (NOW + timedelta(minutes=15)).isoformat(),
                    "refresh_expires_at": (NOW + timedelta(days=30)).isoformat(),
                },
                request=http_request,
            )
        assert http_request.headers["Authorization"] == "Bearer rotated-access"
        return response(
            200,
            {
                "status": "confirmed",
                "execution_id": "execution-read",
                "result": "selected",
            },
            request=http_request,
        )

    hosted, store = transport(httpx.MockTransport(handler))
    store.save(
        session(NOW).model_copy(
            update={"access_expires_at": NOW - timedelta(seconds=1)}
        )
    )
    hosted.invoke(request())
    assert paths == [
        "/v1/device/token/refresh",
        "/v1/operations/google.drive.file.download:invoke",
    ]
    assert store.load() is not None
    assert store.load().access_token.get_secret_value() == "rotated-access"  # type: ignore[union-attr]


def test_redirect_version_body_and_secret_failures_are_sanitized() -> None:
    cases = (
        httpx.Response(
            302,
            headers={"Location": "https://attacker.example"},
        ),
        httpx.Response(200, headers={OPENPASSWORD_PROTOCOL_HEADER: "2"}, json={}),
        httpx.Response(
            200,
            headers={OPENPASSWORD_PROTOCOL_HEADER: OPENPASSWORD_PROTOCOL_VERSION},
            content=b"x" * (1024 * 1024 + 1),
        ),
        httpx.Response(
            200,
            headers={OPENPASSWORD_PROTOCOL_HEADER: OPENPASSWORD_PROTOCOL_VERSION},
            json={
                "status": "confirmed",
                "execution_id": "execution-read",
                "result": {"access_token": "RESPONSE-SECRET-CANARY"},
            },
        ),
    )
    for raw_response in cases:

        def handler(
            http_request: httpx.Request,
            selected: httpx.Response = raw_response,
        ) -> httpx.Response:
            selected.request = http_request
            return selected

        hosted, store = transport(httpx.MockTransport(handler))
        store.save(session(NOW))
        with pytest.raises(HostedClientError) as captured:
            hosted.invoke(request())
        rendered = repr(captured.value) + str(captured.value)
        assert "RESPONSE-SECRET-CANARY" not in rendered


def test_artifact_fetch_and_device_revoke_use_bounded_versioned_routes() -> None:
    seen: list[tuple[str, str]] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        seen.append((http_request.method, http_request.url.path))
        assert http_request.headers["Authorization"] == "Bearer access-authority-canary"
        if http_request.url.path.startswith("/v1/artifacts/"):
            return httpx.Response(
                200,
                content=b"bounded artifact",
                headers={OPENPASSWORD_PROTOCOL_HEADER: OPENPASSWORD_PROTOCOL_VERSION},
                request=http_request,
            )
        return response(204, request=http_request)

    hosted, store = transport(httpx.MockTransport(handler))
    current = session(NOW)
    store.save(current)
    assert (
        hosted.fetch_artifact(artifact_id="art_selected", max_bytes=32)
        == b"bounded artifact"
    )
    hosted.revoke_device(current)
    assert seen == [
        ("GET", "/v1/artifacts/art_selected"),
        ("POST", "/v1/device/revoke"),
    ]


def test_artifact_and_request_limits_fail_closed() -> None:
    def artifact_handler(http_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"too large",
            headers={OPENPASSWORD_PROTOCOL_HEADER: OPENPASSWORD_PROTOCOL_VERSION},
            request=http_request,
        )

    hosted, store = transport(httpx.MockTransport(artifact_handler))
    store.save(session(NOW))
    for maximum in (-1, 10 * 1024 * 1024 + 1):
        with pytest.raises(HostedClientError, match="client limit"):
            hosted.fetch_artifact(artifact_id="art_selected", max_bytes=maximum)
    with pytest.raises(HostedClientError, match="declared size"):
        hosted.fetch_artifact(artifact_id="art_selected", max_bytes=2)
    with pytest.raises(HostedClientError, match="request exceeds"):
        hosted.invoke(
            HostedOperationRequest(
                connection_id="con_google_12345678",
                operation_id="google.drive.file.download",
                arguments={"file_id": "x" * (64 * 1024)},
                idempotency_key="large-request",
            )
        )


def test_session_and_response_shape_failures_are_sanitized() -> None:
    hosted, _store = transport(
        httpx.MockTransport(
            lambda request: response(200, {"not": "a list"}, request=request)
        )
    )
    with pytest.raises(HostedClientError, match="session is unavailable"):
        hosted.invoke(request())
    with pytest.raises(HostedClientError, match="shape"):
        hosted.list_connections(session(NOW))

    expired_store = InMemorySecureSessionStore()
    expired_store.save(
        session(NOW).model_copy(
            update={"refresh_expires_at": NOW - timedelta(seconds=1)}
        )
    )
    expired, _store = transport(
        httpx.MockTransport(lambda request: response(200, {}, request=request)),
        expired_store,
    )
    with pytest.raises(HostedClientError, match="session is expired"):
        expired.invoke(request())


def test_a_missing_host_socket_fails_before_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENPASSWORD_HOST_SOCKET", raising=False)

    def unexpected(_: httpx.Request) -> httpx.Response:
        pytest.fail("HTTP was attempted without host proof")

    with httpx.Client(
        base_url=PRODUCTION, transport=httpx.MockTransport(unexpected)
    ) as http:
        hosted = OpenPasswordHTTPTransport(
            session_store=InMemorySecureSessionStore(), http_client=http
        )
        with pytest.raises(HostedHostProofError, match="OPENPASSWORD_HOST_SOCKET"):
            hosted.begin_pairing(device_name="Test device")


def test_host_socket_signs_the_exact_pairing_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signed_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            signed_paths.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(HOST_PROOF.encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    def pairing(http_request: httpx.Request) -> httpx.Response:
        assert signed_paths == ["/" + _fingerprint(http_request)]
        assert http_request.headers[OPENPASSWORD_HOST_HEADER] == HOST_PROOF
        assert "Authorization" not in http_request.headers
        assert json.loads(http_request.content) == {"device_name": "Bureau café"}
        return response(
            200,
            {
                "pairing_id": "pair-1",
                "device_code": "throwaway",
                "user_code": "ABCD-EFGH",
                "verification_url": PRODUCTION + "/device",
                "expires_at": (NOW + timedelta(minutes=10)).isoformat(),
                "interval_seconds": 5,
            },
            request=http_request,
        )

    socket_path = str(tmp_path / "proof.sock")
    monkeypatch.setenv("OPENPASSWORD_HOST_SOCKET", socket_path)
    with UnixStreamServer(socket_path, Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            with httpx.Client(
                base_url=PRODUCTION, transport=httpx.MockTransport(pairing)
            ) as http:
                hosted = OpenPasswordHTTPTransport(
                    session_store=InMemorySecureSessionStore(), http_client=http
                )
                assert hosted.begin_pairing(device_name="Bureau café").pairing_id == (
                    "pair-1"
                )
        finally:
            server.shutdown()
            worker.join()


def test_unreadable_effect_is_reconciled_with_the_same_key() -> None:
    bodies: list[bytes] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        bodies.append(http_request.content)
        if len(bodies) == 1:
            return httpx.Response(
                200,
                headers={OPENPASSWORD_PROTOCOL_HEADER: OPENPASSWORD_PROTOCOL_VERSION},
                content=b'{"incomplete":',
                request=http_request,
            )
        return response(
            200,
            {
                "status": "confirmed",
                "execution_id": "effect-1",
                "result": {"id": "post-1"},
                "receipt": {"replayed": True},
            },
            request=http_request,
        )

    hosted, store = transport(httpx.MockTransport(handler))
    store.save(session())
    effect = request("bluesky.post.create")
    with pytest.raises(HostedResponseUnreadableError, match="idempotency key"):
        hosted.invoke(effect)
    assert len(bodies) == 1
    assert hosted.invoke(effect).replayed
    assert len(bodies) == 2 and bodies[0] == bodies[1]
    assert json.loads(bodies[1])["idempotency_key"] == effect.idempotency_key


def test_no_retired_hosted_service_name_in_source() -> None:
    source = Path(__file__).resolve().parents[3] / "src"
    retired_name = "zeo" + "connect"
    matches = [
        path.relative_to(source).as_posix()
        for path in source.rglob("*.py")
        if retired_name in path.read_text().casefold()
    ]
    assert matches == []
