"""Fixed-origin HTTP transport for the consent-bound OpenPassword member API."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import cast
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, ValidationError

from zeo_core.core.managed_execution import is_managed_execution
from zeo_core.integrations.hosted.client import (
    CONNECTION_REVISION_PATTERN,
    REQUEST_CHANGED_UNDER_KEY,
    HostedClientError,
    HostedConnectionChangedError,
    HostedHostProofError,
    HostedOperationRequest,
    HostedOperationResponse,
    HostedRequestChangedError,
    HostedResponseUnreadableError,
    HostedSessionError,
    HostedUnavailableError,
    HostedUnreachableError,
    HostedUpgradeRequiredError,
)
from zeo_core.integrations.hosted.pairing import (
    DeviceSession,
    PairingChallenge,
    PairingPendingError,
    SecureSessionStore,
)
from zeo_core.integrations.hosted.profile import (
    HostedConnectionStatus,
    HostedConnectionSummary,
    HostedResourceSummary,
    OpaqueConnectionHandle,
)

#: The one production origin: no path, no trailing slash.
OPENPASSWORD_PRODUCTION_ORIGIN = "https://pass.zeo.ac"
OPENPASSWORD_PROTOCOL_VERSION = "1"
OPENPASSWORD_PROTOCOL_HEADER = "OpenPassword-Protocol-Version"
#: Declared on every request: the client expects each connection's revision
#: (``expected-binding``) and so can send ``expect`` on an invocation.
OPENPASSWORD_CAPABILITIES_HEADER = "OpenPassword-Capabilities"
_CAPABILITIES = "expected-binding"
#: Carries the host proof on every request (see ``HostProof``).
OPENPASSWORD_HOST_HEADER = "OpenPassword-Host"
#: Names the Unix socket of the OpenPassword host service on this machine.
OPENPASSWORD_HOST_SOCKET_ENV = "OPENPASSWORD_HOST_SOCKET"

_REPAIR = "paired device session was refused; pair this device again"
_HOST_SOCKET_UNSET = (
    "no OpenPassword host service is configured: start the OpenPassword host"
    f" service on this machine and set {OPENPASSWORD_HOST_SOCKET_ENV} to its"
    " socket, then try again. Nothing was sent."
)
_HOST_REQUIRED_DETAIL = "Approved host required"
_CONNECTION_CHANGED_CODE = "connection_binding_changed"
_CONNECTION_CHANGED_DETAIL = "Connection changed"
_OFF_NETWORK = (
    "OpenPassword {origin} cannot be reached from this device. zeocore will"
    " not use local credentials in its place. To use your own Revolut account"
    " directly, select the local profile explicitly."
)
_HOST_HEADER_VALUE = re.compile(r"^[A-Za-z0-9._-]{1,512}$")
_HOST_PROOF_TIMEOUT_SECONDS = 3.0
_MAX_JSON_BYTES = 1024 * 1024
_MAX_REQUEST_BYTES = 64 * 1024
_MAX_ARTIFACT_BYTES = 10 * 1024 * 1024
_SAFE_RETRY_OPERATIONS = frozenset({"google.drive.file.download"})
#: Chunk limit of the upload relay, which OpenPassword does not offer.
YOUTUBE_RELAY_MAX_CHUNK_BYTES = 4 * 1024 * 1024
_RELAY_UNAVAILABLE = (
    "the upload relay is not available through OpenPassword; nothing was sent"
)

#: Makes the ``OpenPassword-Host`` header value for one request fingerprint.
HostProof = Callable[[str], str]


def _sha256_hex(value: str | bytes) -> str:
    data = value.encode() if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def request_fingerprint(
    *, origin: str, method: str, path: str, authorization: str, body: str
) -> str:
    """The fingerprint the host proof signs: sha256 of a compact JSON array.

    ``[origin, method, path, sha256(authorization), sha256(body)]``, where
    ``authorization`` is the full header value, or the empty string when none
    is sent, and ``body`` is exactly the text sent (empty for a request
    without a body).
    """
    return _sha256_hex(
        json.dumps(
            [origin, method, path, _sha256_hex(authorization), _sha256_hex(body)],
            separators=(",", ":"),
            ensure_ascii=False,
        )
    )


def socket_host_proof(socket_path: str) -> HostProof:
    """A ``HostProof`` that asks the host service on a Unix socket.

    ``GET /<fingerprint>`` returns the header value as plain text. The private
    key stays inside the host service and never enters this process.
    """

    def proof(fingerprint: str) -> str:
        try:
            with httpx.Client(
                transport=httpx.HTTPTransport(uds=socket_path),
                timeout=httpx.Timeout(_HOST_PROOF_TIMEOUT_SECONDS),
                trust_env=False,
                follow_redirects=False,
            ) as client:
                response = client.get(f"http://openpassword-host/{fingerprint}")
        except httpx.HTTPError:
            raise HostedHostProofError(
                "the OpenPassword host service did not answer; nothing was sent"
            ) from None
        value = response.text
        if response.status_code != 200 or not _HOST_HEADER_VALUE.match(value):
            raise HostedHostProofError(
                "the OpenPassword host service refused to sign the request;"
                " nothing was sent"
            )
        return value

    return proof


def _require_protocol(response: httpx.Response) -> None:
    """A response carries exactly one, matching protocol header.

    A response without the header was not produced by OpenPassword (an edge,
    proxy or network failure), and one with another value is a mismatch.
    Either way, on any status including errors, it ends the operation: never
    a refusal, never an outage, never retried.
    """
    values = response.headers.get_list(OPENPASSWORD_PROTOCOL_HEADER)
    if not values:
        raise HostedClientError("hosted response did not come from OpenPassword")
    if values != [OPENPASSWORD_PROTOCOL_VERSION]:
        raise HostedClientError("hosted protocol version is incompatible")


class _BearerRefusedError(HostedClientError):
    """A 401: the access token was refused before anything ran."""

    def __init__(self) -> None:
        super().__init__("hosted request was refused")


class _PairingWire(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    pairing_id: str
    device_code: SecretStr = Field(..., repr=False)
    user_code: str
    verification_url: str
    expires_at: datetime
    interval_seconds: int


class _SessionWire(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    device_id: str
    access_token: SecretStr = Field(..., repr=False)
    refresh_token: SecretStr = Field(..., repr=False)
    access_expires_at: datetime
    refresh_expires_at: datetime


class HostedConnectionWire(BaseModel):
    """One entry of GET /v1/connections: the grant's own connection."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    connection_id: str
    provider: str
    external_identity: str
    status: HostedConnectionStatus
    operations: tuple[str, ...]
    #: OpenPassword lists the selected resources as plain strings.
    resources: tuple[str, ...] = ()
    connection_revision: str | None = Field(
        default=None, pattern=CONNECTION_REVISION_PATTERN
    )


def _decode_json(response: httpx.Response, *, effectful: bool) -> JsonValue:
    """The JSON body of a success answer.

    For an effectful call an unreadable body is an unknown outcome, not a
    shape error. Truncated JSON, bytes that are not UTF-8, and an integer
    literal over CPython's digit limit all land here; the size limit stays,
    as a guard against a denial of service.
    """
    if len(response.content) > _MAX_JSON_BYTES:
        if effectful:
            raise HostedResponseUnreadableError() from None
        raise HostedClientError("hosted response exceeds the client limit")
    try:
        return cast(JsonValue, response.json())
    except Exception:
        if effectful:
            raise HostedResponseUnreadableError() from None
        raise HostedClientError("hosted response shape is invalid") from None


class OpenPasswordHTTPTransport:
    """Authenticated member-API transport with no database-facing surface.

    Every request carries ``OpenPassword-Host``, made by the host service on
    this machine. A request is never sent without it.
    """

    def __init__(
        self,
        *,
        session_store: SecureSessionStore,
        base_url: str = OPENPASSWORD_PRODUCTION_ORIGIN,
        allow_development_origin: bool = False,
        http_client: httpx.Client | None = None,
        clock: Callable[[], datetime] | None = None,
        host_proof: HostProof | None = None,
        host_socket: str | None = None,
    ) -> None:
        self._base_url = _validated_origin(
            base_url, allow_development=allow_development_origin
        )
        self._session_store = session_store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._host_proof = host_proof
        self._host_socket = host_socket
        self._client = http_client or httpx.Client(
            base_url=self._base_url,
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        self._client.close()

    def begin_pairing(self, *, device_name: str) -> PairingChallenge:
        try:
            wire = _PairingWire.model_validate(
                self._request_json(
                    "POST",
                    "/v1/device/authorizations",
                    json_body={"device_name": device_name},
                    authenticated=False,
                )
            )
        except ValidationError:
            raise HostedClientError("hosted pairing response is invalid") from None
        return PairingChallenge(
            pairing_id=wire.pairing_id,
            device_code=wire.device_code,
            verification_url=wire.verification_url,
            user_code=wire.user_code,
            expires_at=wire.expires_at,
            polling_interval_seconds=wire.interval_seconds,
        )

    def poll_pairing(self, challenge: PairingChallenge) -> DeviceSession:
        try:
            payload = self._request_json(
                "POST",
                "/v1/device/token",
                json_body={"device_code": challenge.device_code.get_secret_value()},
                authenticated=False,
            )
        except HostedClientError as error:
            if str(error) == "hosted request is pending":
                raise PairingPendingError("device authorization is pending") from None
            raise
        try:
            return _session(_SessionWire.model_validate(payload))
        except ValidationError:
            raise HostedClientError("hosted session response is invalid") from None

    def refresh_session(self, session: DeviceSession) -> DeviceSession:
        try:
            return self._refresh(session)
        except _BearerRefusedError:
            raise HostedSessionError(_REPAIR) from None

    def _refresh(self, session: DeviceSession) -> DeviceSession:
        payload = self._request_json(
            "POST",
            "/v1/device/token/refresh",
            json_body={"refresh_token": session.refresh_token.get_secret_value()},
            authenticated=False,
        )
        try:
            return _session(_SessionWire.model_validate(payload))
        except ValidationError:
            raise HostedClientError("hosted session response is invalid") from None

    def list_connections(
        self, session: DeviceSession
    ) -> tuple[HostedConnectionSummary, ...]:
        payload = self._authorized(
            lambda current: self._request_json(
                "GET", "/v1/connections", session=current, authenticated=True
            ),
            session,
        )
        if not isinstance(payload, list):
            raise HostedClientError("hosted response shape is invalid")
        summaries: list[HostedConnectionSummary] = []
        for raw in payload:
            try:
                wire = HostedConnectionWire.model_validate(raw)
            except ValidationError:
                raise HostedClientError(
                    "hosted connection response is invalid"
                ) from None
            for service, operations in _operations_by_service(wire.operations).items():
                summaries.append(
                    HostedConnectionSummary(
                        handle=OpaqueConnectionHandle(value=wire.connection_id),
                        service=service,
                        external_identity=wire.external_identity,
                        status=wire.status,
                        operations=operations,
                        resources=tuple(
                            HostedResourceSummary(
                                external_id=resource,
                                display_name=resource,
                                media_type="application/octet-stream",
                                operations=operations,
                            )
                            for resource in wire.resources
                        ),
                        connection_revision=wire.connection_revision,
                    )
                )
        return tuple(summaries)

    def invoke(self, request: HostedOperationRequest) -> HostedOperationResponse:
        if is_managed_execution():
            raise HostedClientError(
                "managed execution requires the Runtime effect service"
            )
        body = request.model_dump(mode="json", exclude_none=True)
        # Only a safe read gets a second attempt, and only when no response
        # arrived. A 503 is an outage, never retried by status, and an
        # effectful operation is sent at most once per session (a 401 is
        # refused before anything runs).
        safe_read = request.operation_id in _SAFE_RETRY_OPERATIONS
        attempts = 2 if safe_read else 1
        for attempt in range(attempts):
            try:
                payload = self._authorized(
                    lambda current: self._request_json(
                        "POST",
                        f"/v1/operations/{request.operation_id}:invoke",
                        json_body=body,
                        session=current,
                        authenticated=True,
                        effectful=not safe_read,
                    )
                )
            except HostedUnreachableError:
                if attempt + 1 == attempts:
                    raise
                continue
            try:
                return HostedOperationResponse.model_validate(payload)
            except ValidationError:
                # A 2xx that decoded but fits no response shape says nothing
                # about the effect: for an effectful call the outcome is unknown.
                if not safe_read:
                    raise HostedResponseUnreadableError() from None
                raise HostedClientError(
                    "hosted operation response is invalid"
                ) from None
        raise HostedUnreachableError()  # pragma: no cover - the loop returns or raises

    def fetch_artifact(self, *, artifact_id: str, max_bytes: int) -> bytes:
        if max_bytes < 0 or max_bytes > _MAX_ARTIFACT_BYTES:
            raise HostedClientError("hosted artifact exceeds the client limit")
        if is_managed_execution():
            raise HostedClientError(
                "managed artifact retrieval requires Runtime authority"
            )
        return self._authorized(
            lambda current: self._fetch(artifact_id, max_bytes, current)
        )

    def _fetch(self, artifact_id: str, max_bytes: int, session: DeviceSession) -> bytes:
        path = f"/v1/artifacts/{artifact_id}"
        headers = self._signed_headers(
            "GET", path, session=session, body_text="", content_type=None
        )
        try:
            with self._client.stream("GET", path, headers=headers) as response:
                self._validate_response(response)
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > max_bytes:
                        raise HostedClientError(
                            "hosted artifact exceeds the declared size"
                        )
                return bytes(content)
        except HostedClientError:
            raise
        except httpx.TransportError as error:
            raise self._unreachable(error) from None
        except Exception:
            raise HostedUnreachableError() from None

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
        """Refuse: OpenPassword offers no upload relay, so nothing is sent."""
        raise HostedClientError(_RELAY_UNAVAILABLE)

    def revoke_device(self, session: DeviceSession) -> None:
        self._request_json(
            "POST",
            "/v1/device/revoke",
            session=session,
            authenticated=True,
            expect_empty=True,
        )

    def _authorized[T](
        self,
        call: Callable[[DeviceSession], T],
        session: DeviceSession | None = None,
    ) -> T:
        """Run ``call``; after a 401, refresh once and run it once more.

        A 401 is answered before anything runs, so the second call is the
        same request, never a second effect. A second 401 means the device
        must be paired again.
        """
        current = session or self._active_session()
        try:
            return call(current)
        except _BearerRefusedError:
            pass
        current = self._refreshed(current)
        try:
            return call(current)
        except _BearerRefusedError:
            raise HostedSessionError(_REPAIR) from None

    def _unreachable(self, error: httpx.TransportError) -> HostedUnreachableError:
        if self._base_url == OPENPASSWORD_PRODUCTION_ORIGIN and isinstance(
            error, (httpx.ConnectError, httpx.ConnectTimeout)
        ):
            return HostedUnreachableError(_OFF_NETWORK.format(origin=self._base_url))
        return HostedUnreachableError()

    def _active_session(self) -> DeviceSession:
        session = self._session_store.load()
        if session is None:
            raise HostedSessionError("paired device session is unavailable")
        if self._clock() >= session.refresh_expires_at:
            raise HostedSessionError("paired device session is expired")
        if self._clock() >= session.access_expires_at:
            session = self._refreshed(session)
        return session

    def _refreshed(self, used: DeviceSession) -> DeviceSession:
        """Refresh ``used`` and save the result, unless another process already did.

        Refresh tokens are single use. A process sharing this store, such as
        a YouTube run beside the retention sweep, may rotate the pair first.
        So the store is read again before refreshing, and again if the refresh
        is refused. A pair rotated by the other process is used, never
        reported as "pair this device again".

        A narrow window remains. If the refusal is read before the other
        process has saved its rotated pair, the refusal stands.
        """
        if (stored := self._rotated_elsewhere(used)) is not None:
            return stored
        try:
            session = self._refresh(used)
        except _BearerRefusedError:
            if (stored := self._rotated_elsewhere(used)) is not None:
                return stored
            raise HostedSessionError(_REPAIR) from None
        self._session_store.save(session)
        return session

    def _rotated_elsewhere(self, used: DeviceSession) -> DeviceSession | None:
        stored = self._session_store.load()
        if stored is None or (
            stored.refresh_token.get_secret_value()
            == used.refresh_token.get_secret_value()
        ):
            return None
        return stored

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, JsonValue] | None = None,
        session: DeviceSession | None = None,
        authenticated: bool,
        expect_empty: bool = False,
        effectful: bool = False,
    ) -> JsonValue | None:
        """Send one request and return its JSON answer.

        ``effectful`` is set for an invocation that may have acted: a success
        status whose body cannot be read then says the outcome is unknown
        (``HostedResponseUnreadableError``), never a plain shape error that a
        caller might retry under a new key.
        """
        if is_managed_execution():
            raise HostedClientError("managed execution forbids member API fallback")
        body_text = ""
        if json_body is not None:
            # The host proof signs the exact text sent, so the body is encoded
            # once here, compactly, and sent unchanged. NaN and +-Infinity are
            # not JSON and are refused.
            try:
                body_text = json.dumps(
                    json_body,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            except ValueError:
                raise HostedClientError(
                    "hosted request holds a number JSON cannot carry"
                ) from None
            if len(body_text.encode()) > _MAX_REQUEST_BYTES:
                raise HostedClientError("hosted request exceeds the client limit")
        headers = self._signed_headers(
            method,
            path,
            session=session if authenticated else None,
            body_text=body_text,
            content_type="application/json" if json_body is not None else None,
        )
        try:
            response = self._client.request(
                method,
                path,
                content=body_text.encode() if json_body is not None else None,
                headers=headers,
            )
        except httpx.TransportError as error:
            raise self._unreachable(error) from None
        self._validate_response(response)
        if expect_empty:
            if response.content:
                raise HostedClientError("hosted response shape is invalid")
            return None
        return _decode_json(response, effectful=effectful)

    def _validate_response(self, response: httpx.Response) -> None:
        if response.is_redirect:
            raise HostedClientError("hosted redirect is forbidden")
        _require_protocol(response)
        status = response.status_code
        if status == 401:
            raise _BearerRefusedError()
        if status == 403 and _detail(response) == _HOST_REQUIRED_DETAIL:
            raise HostedHostProofError()
        if status == 426:
            raise HostedUpgradeRequiredError()
        if status in {409, 425, 428} and _is_pending(response):
            raise HostedClientError("hosted request is pending")
        if status in {429, 503}:
            # Rate limited or an outage: not a refusal, and not proof the
            # request was never accepted.
            raise HostedUnavailableError()
        if status in {400, 409}:
            _raise_marked_refusal(response)
        if status >= 400:
            raise HostedClientError("hosted request was refused")

    def _signed_headers(
        self,
        method: str,
        path: str,
        *,
        session: DeviceSession | None,
        body_text: str,
        content_type: str | None,
    ) -> dict[str, str]:
        """Headers for one request, with the host proof made before sending."""
        headers = {
            OPENPASSWORD_PROTOCOL_HEADER: OPENPASSWORD_PROTOCOL_VERSION,
            OPENPASSWORD_CAPABILITIES_HEADER: _CAPABILITIES,
        }
        authorization = ""
        if session is not None:
            authorization = "Bearer " + session.access_token.get_secret_value()
            headers["Authorization"] = authorization
        if content_type is not None:
            headers["Content-Type"] = content_type
        fingerprint = request_fingerprint(
            origin=self._base_url,
            method=method,
            path=path,
            authorization=authorization,
            body=body_text,
        )
        headers[OPENPASSWORD_HOST_HEADER] = self._proof()(fingerprint)
        return headers

    def _proof(self) -> HostProof:
        if self._host_proof is not None:
            return self._host_proof
        socket_path = self._host_socket or os.environ.get(OPENPASSWORD_HOST_SOCKET_ENV)
        if not socket_path:
            raise HostedHostProofError(_HOST_SOCKET_UNSET)
        return socket_host_proof(socket_path)


def _raise_marked_refusal(response: httpx.Response) -> None:
    """Raise the reason a 400 or 409 names, if it names one exactly."""
    code, detail = _code(response), _detail(response)
    if _CONNECTION_CHANGED_CODE in {code, detail} or (
        response.status_code == 409 and detail == _CONNECTION_CHANGED_DETAIL
    ):
        raise HostedConnectionChangedError()
    if REQUEST_CHANGED_UNDER_KEY in {code, detail}:
        # The key's original outcome stands; a changed request needs a new key.
        raise HostedRequestChangedError()


def _detail(response: httpx.Response) -> object:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("detail") if isinstance(body, dict) else None


def _code(response: httpx.Response) -> object:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("code") if isinstance(body, dict) else None


def _is_pending(response: httpx.Response) -> bool:
    return _code(response) == "authorization_pending"


def _session(wire: _SessionWire) -> DeviceSession:
    return DeviceSession(
        device_id=wire.device_id,
        access_token=wire.access_token,
        refresh_token=wire.refresh_token,
        access_expires_at=wire.access_expires_at,
        refresh_expires_at=wire.refresh_expires_at,
    )


def _operations_by_service(
    operations: tuple[str, ...],
) -> dict[str, tuple[str, ...]]:
    grouped: dict[str, list[str]] = {}
    for operation in operations:
        parts = operation.split(".")
        if len(parts) < 3:
            raise HostedClientError("hosted operation identity is invalid")
        service = ".".join(parts[:2]) if parts[0] == "google" else parts[0]
        grouped.setdefault(service, []).append(operation)
    return {key: tuple(value) for key, value in grouped.items()}


def _validated_origin(value: str, *, allow_development: bool) -> str:
    parsed = urlsplit(value)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("OpenPassword base URL must be an origin without credentials")
    if parsed.path not in {"", "/"}:
        raise ValueError("OpenPassword base URL must not contain a path")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin == OPENPASSWORD_PRODUCTION_ORIGIN:
        return origin
    development_hosts = {"localhost", "127.0.0.1", "::1"}
    if (
        allow_development
        and parsed.scheme in {"http", "https"}
        and parsed.hostname in development_hosts
    ):
        return origin
    raise ValueError("OpenPassword base URL is not an approved origin")


__all__ = [
    "OPENPASSWORD_CAPABILITIES_HEADER",
    "OPENPASSWORD_HOST_HEADER",
    "OPENPASSWORD_HOST_SOCKET_ENV",
    "OPENPASSWORD_PRODUCTION_ORIGIN",
    "OPENPASSWORD_PROTOCOL_HEADER",
    "OPENPASSWORD_PROTOCOL_VERSION",
    "YOUTUBE_RELAY_MAX_CHUNK_BYTES",
    "HostProof",
    "OpenPasswordHTTPTransport",
    "request_fingerprint",
    "socket_host_proof",
]
