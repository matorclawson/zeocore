"""The OpenPassword client as commands, for products.

``zeocore login | logout | whoami | connections | invoke | artifact get``.
These are for a product running as its own macOS service user,
``zs-<product>`` (the first is ``zs-newsroom-intake``). They are not a seat
interface: a seat reaches the Broker through ZEO-RT's front door with ``zeo``
(ZEOCORE-SOW-27). From Broker contract 1.4 the Broker refuses a product's
grant from any other user, ``rodbot`` included, with
``app_identity_unverified``, and a seat's grant with ``door_required``.

Apps never hold provider tokens: this machine holds only each app's own
device grant (``--profile`` or ``ZEOCORE_PROFILE``), in the Keychain. With no
usable Keychain the command fails closed with exit 12; there is no plaintext
fallback.

An invocation's idempotency key is derived from the request (connection,
operation, arguments and ``--occurrence``), so asking again with the same
request is an exact replay of the stored outcome, never a second act.
"""

from __future__ import annotations

import hashlib
import os
import socket
import tempfile
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from zeo_core.adapters.runtime_host.canonical import ProtocolError, digest, parse_json
from zeo_core.connections.adapters.subprocess_runner import SubprocessRunner
from zeo_core.integrations.hosted.client import (
    ACCESS_GUIDANCE,
    HostedAccessRefusedError,
    HostedArtifactDescriptor,
    HostedClientError,
    HostedConnectionClient,
    HostedOperationRequest,
    HostedOperationResponse,
    HostedOperationStatus,
    HostedSessionError,
    HostedStoppedError,
    HostedUnavailableError,
    HostedUnreachableError,
    HostedUpgradeRequiredError,
    access_refusal_of,
    stop_of,
)
from zeo_core.integrations.hosted.file_store import (
    SESSION_FILE_ENV,
    FileSecureSessionStore,
)
from zeo_core.integrations.hosted.pairing import (
    HostedConnectionManager,
    KeychainSecureSessionStore,
    PairingPendingError,
    SecureSessionStore,
    SecureStoreError,
)
from zeo_core.integrations.hosted.profile import ServiceRequirement
from zeo_core.integrations.hosted.transport import (
    OPENPASSWORD_PRODUCTION_ORIGIN,
    OpenPasswordHTTPTransport,
)

from .protocol import (
    EXIT_AMBIGUOUS,
    EXIT_APPROVAL,
    EXIT_DONE,
    EXIT_HELD,
    EXIT_NOT_PAIRED,
    EXIT_WAIT,
    Answer,
    Arguments,
    ArgumentsError,
    Emit,
    emit,
    invalid,
    own_action,
)

PROFILE_ENV: Final = "ZEOCORE_PROFILE"
_APPROVAL_POLL_SECONDS: Final = 5


# Seams a test replaces; production builds the real Keychain store and the
# fixed-origin transport.
def origin() -> str:
    return os.environ.get("OPENPASSWORD_URL", OPENPASSWORD_PRODUCTION_ORIGIN)


def make_store(
    profile: str | None, *, runner: SubprocessRunner | None = None
) -> SecureSessionStore:
    # A grant is bound to the origin it was paired with: a production session
    # never reaches a development Broker, and the reverse.
    selected = origin()
    named = os.environ.get(SESSION_FILE_ENV)
    if named:
        # Opt-in only, for a product's own service user. It names exactly one
        # grant, so a profile can't select another.
        if profile is not None:
            raise SecureStoreError("a session file names one grant: drop --profile")
        return FileSecureSessionStore(
            named,
            origin=None if selected == OPENPASSWORD_PRODUCTION_ORIGIN else selected,
        )
    # No session file: the Keychain, and a Keychain that can't be read is a
    # refusal, never a reason to look for a file.
    return KeychainSecureSessionStore(
        **({} if runner is None else {"runner": runner}),
        profile=profile,
        origin=None if selected == OPENPASSWORD_PRODUCTION_ORIGIN else selected,
    )


def make_transport(store: SecureSessionStore) -> OpenPasswordHTTPTransport:
    return OpenPasswordHTTPTransport(
        session_store=store,
        base_url=origin(),
        allow_development_origin=os.environ.get("OPENPASSWORD_DEVELOPMENT") == "1",
    )


sleep: Callable[[float], None] = time.sleep
now: Callable[[], datetime] = lambda: datetime.now(UTC)  # noqa: E731


class _NotPairedError(Exception):
    def __init__(self, outcome: str, message: str) -> None:
        self.outcome = outcome
        # Kept as given, so a message zeocore marked as its own survives.
        self.message = message
        super().__init__(message)


def _not_paired(error: Exception) -> Answer | None:
    """Exit 12: no usable grant on this machine, for this profile."""
    text = error.message if isinstance(error, _NotPairedError) else str(error)
    if isinstance(error, _NotPairedError):
        return EXIT_NOT_PAIRED, {"ok": False, "outcome": error.outcome, "message": text}
    if isinstance(error, HostedSessionError):
        return EXIT_NOT_PAIRED, {
            "ok": False,
            "outcome": "not_paired",
            "message": own_action(
                "this device is not paired with OpenPassword; run zeocore login"
            ),
        }
    if isinstance(error, SecureStoreError):
        return EXIT_NOT_PAIRED, {
            "ok": False,
            "outcome": "no_session_store",
            "message": "no usable secure session store on this machine",
        }
    return None


def _profile(value: str | None) -> str | None:
    return value or os.environ.get(PROFILE_ENV) or None


def _open(profile: str | None) -> tuple[SecureSessionStore, OpenPasswordHTTPTransport]:
    try:
        store = make_store(profile)
    except SecureStoreError as error:
        if "profile" in str(error):
            raise ArgumentsError(str(error)) from None
        raise _NotPairedError(
            "no_session_store", "no usable secure session store on this machine"
        ) from None
    try:
        transport = make_transport(store)
    except ValueError:
        # The origin itself is unusable: a configuration error, nothing sent.
        raise ArgumentsError(
            "OPENPASSWORD_URL is not an allowed OpenPassword origin"
        ) from None
    return store, transport


def _guarded(body: Callable[[], Answer]) -> Answer:
    """Turn the client's known failures into the protocol's answers."""
    try:
        return body()
    except ArgumentsError as error:
        return invalid(str(error))
    except (HostedClientError, SecureStoreError, _NotPairedError) as error:
        answer = _not_paired(error)
        if answer is not None:
            return answer
        if isinstance(error, HostedStoppedError):
            return EXIT_HELD, {
                "ok": False,
                "outcome": "stopped",
                "control": error.control,
                "scope": error.scope,
                "message": str(error),
            }
        if isinstance(error, HostedAccessRefusedError):
            # Contract 1.4.0 §9: nothing happened, and the same grant can't
            # succeed; the message says what has to change.
            return EXIT_HELD, {
                "ok": False,
                "outcome": error.reason,
                "retry": "none",
                "message": str(error),
            }
        if isinstance(error, HostedUpgradeRequiredError):
            return EXIT_HELD, {
                "ok": False,
                "outcome": "upgrade_required",
                "message": str(error),
            }
        if isinstance(error, HostedUnavailableError):
            return EXIT_WAIT, {
                "ok": False,
                "outcome": "unavailable",
                "message": str(error),
            }
        return EXIT_HELD, {"ok": False, "outcome": "refused", "message": str(error)}


# -- login, logout, whoami ---------------------------------------------------------


def login(args: Sequence[str], _stdin: bytes, *, out: Emit = emit) -> Answer:
    parser = Arguments("zeocore login")
    parser.add_argument("--profile")
    parser.add_argument("--device-name")

    def body() -> Answer:
        options = parser.parse_args(list(args))
        profile = _profile(options.profile)
        store, transport = _open(profile)
        try:
            manager = HostedConnectionManager(transport=transport, session_store=store)
            name = options.device_name or (
                f"zeocore on {socket.gethostname()}"
                + (f" ({profile})" if profile else "")
            )
            challenge = manager.begin_pairing(
                ServiceRequirement(service="zeocore", operations=("zeocore.login",)),
                device_name=name[:200],
            )
            out(
                {
                    "event": "pair",
                    "verification_url": str(challenge.verification_url),
                    "user_code": challenge.user_code,
                    "expires_at": challenge.expires_at.isoformat(),
                }
            )
            while now() < challenge.expires_at:
                try:
                    connections = manager.complete_pairing(challenge)
                except PairingPendingError:
                    sleep(challenge.polling_interval_seconds)
                    continue
                return EXIT_DONE, {
                    "ok": True,
                    "state": "paired",
                    "profile": profile,
                    "connections": [_summary(item) for item in connections],
                }
            return EXIT_HELD, {"ok": False, "outcome": "pairing_expired"}
        finally:
            transport.close()

    return _guarded(body)


def logout(args: Sequence[str], _stdin: bytes) -> Answer:
    parser = Arguments("zeocore logout")
    parser.add_argument("--profile")

    def body() -> Answer:
        profile = _profile(parser.parse_args(list(args)).profile)
        store, transport = _open(profile)
        try:
            if store.load() is None:
                return EXIT_DONE, {
                    "ok": True,
                    "state": "not_paired",
                    "profile": profile,
                }
            HostedConnectionManager(
                transport=transport, session_store=store
            ).revoke_device()
            return EXIT_DONE, {"ok": True, "state": "revoked", "profile": profile}
        finally:
            transport.close()

    return _guarded(body)


def whoami(args: Sequence[str], _stdin: bytes) -> Answer:
    """This profile's grant, read locally: no network, and never a token."""
    parser = Arguments("zeocore whoami")
    parser.add_argument("--profile")

    def body() -> Answer:
        profile = _profile(parser.parse_args(list(args)).profile)
        store, transport = _open(profile)
        transport.close()
        session = store.load()
        if session is None:
            raise _NotPairedError(
                "not_paired",
                own_action("this profile is not paired; run zeocore login"),
            )
        return EXIT_DONE, {
            "ok": True,
            "paired": True,
            "profile": profile,
            "device_id": session.device_id,
            "access_expires_at": session.access_expires_at.isoformat(),
            "refresh_expires_at": session.refresh_expires_at.isoformat(),
        }

    return _guarded(body)


# -- connections -----------------------------------------------------------------


def _summary(summary: Any) -> dict[str, Any]:  # noqa: ANN401 -- a pydantic model
    data: dict[str, Any] = summary.model_dump(mode="json")
    data["connection_id"] = str(summary.handle)
    data.pop("handle", None)
    return data


def connections(args: Sequence[str], _stdin: bytes) -> Answer:
    parser = Arguments("zeocore connections")
    parser.add_argument("--profile")
    parser.add_argument("--service")

    def body() -> Answer:
        options = parser.parse_args(list(args))
        store, transport = _open(_profile(options.profile))
        try:
            listed = HostedConnectionManager(
                transport=transport, session_store=store
            ).refresh_connections()
        finally:
            transport.close()
        return EXIT_DONE, {
            "ok": True,
            "connections": [
                _summary(item)
                for item in listed
                if options.service is None or item.service == options.service
            ],
        }

    return _guarded(body)


# -- invoke ----------------------------------------------------------------------


def request_key(
    *, connection: str, operation: str, arguments: object, occurrence: str
) -> str:
    """The invocation's idempotency key: the same request, the same key."""
    material = digest(
        {
            "connection_id": connection,
            "operation_id": operation,
            "arguments": arguments,
            "occurrence": occurrence,
        }
    )
    return "zc-" + material.removeprefix("sha256:")


def invoke(args: Sequence[str], stdin: bytes, *, out: Emit = emit) -> Answer:
    parser = Arguments("zeocore invoke")
    parser.add_argument("operation_id")
    parser.add_argument("--connection", required=True)
    parser.add_argument("--occurrence", default="1")
    parser.add_argument("--wait-approval", type=int, metavar="SECONDS")
    parser.add_argument("--wait", type=int, metavar="SECONDS")
    parser.add_argument("--profile")

    def body() -> Answer:
        options = parser.parse_args(list(args))
        seconds = _wait_seconds(options.wait, options.wait_approval)
        try:
            arguments = parse_json(stdin)
        except ProtocolError as error:
            raise ArgumentsError(str(error)) from None
        if not isinstance(arguments, dict):
            raise ArgumentsError("the arguments on stdin are a JSON object")
        key = request_key(
            connection=options.connection,
            operation=options.operation_id,
            arguments=arguments,
            occurrence=options.occurrence,
        )
        try:
            request = HostedOperationRequest(
                connection_id=options.connection,
                operation_id=options.operation_id,
                arguments=arguments,
                idempotency_key=key,
            )
        except ValidationError:
            raise ArgumentsError(
                "the invocation is not a valid operation request"
            ) from None
        store, transport = _open(_profile(options.profile))
        try:
            return _invoke_until_final(
                HostedConnectionClient(transport=transport),
                request,
                key,
                out,
                deadline=time.monotonic() + seconds if seconds else None,
                seconds=seconds,
                full=options.wait is not None,
            )
        finally:
            transport.close()

    return _guarded(body)


def _wait_seconds(wait: int | None, wait_approval: int | None) -> int | None:
    if wait_approval is not None and not 0 < wait_approval <= 3600:
        raise ArgumentsError("--wait-approval is 1 to 3600 seconds")
    if wait is not None and not 0 < wait <= 3600:
        raise ArgumentsError("--wait is 1 to 3600 seconds")
    if wait is not None and wait_approval is not None:
        raise ArgumentsError(
            "--wait already covers approval; pass --wait or --wait-approval"
        )
    return wait if wait is not None else wait_approval


def _invoke_until_final(
    client: HostedConnectionClient,
    request: HostedOperationRequest,
    key: str,
    out: Emit,
    *,
    deadline: float | None,
    seconds: int | None,
    full: bool,
) -> Answer:
    """Ask the same request again until its answer is final, or the deadline.

    --wait-approval (``full`` False) waits through approval only. --wait also
    waits through an answer still in flight and through OpenPassword being
    unavailable: the states that ask for the same request again. Never
    through ambiguous (13), which this command never retries. The last sleep
    is cut to the time left, so the deadline is not overshot by a poll.
    """
    announced: set[str] = set()
    try:
        while True:
            left = deadline - time.monotonic() if deadline is not None else 0.0
            open_ = left > 0
            nap = min(_APPROVAL_POLL_SECONDS, left)
            try:
                response = client.invoke(request)
            except HostedUnreachableError:
                return EXIT_AMBIGUOUS, _unknown(key)
            except HostedUnavailableError:
                if not (full and open_):
                    raise
                _announce(out, announced, "waiting", key, reason="unavailable")
                sleep(nap)
                continue
            waiting = _waits_on(response, include_in_flight=full)
            if not waiting:
                return _answer(response, key)
            if not open_:
                status, answer = _answer(response, key)
                if response.normalized_error is None:
                    answer["message"] = own_action(
                        f"still {_STILL[waiting]} after waiting {seconds}s; "
                        "ask the same request again, which replays its outcome"
                    )
                return status, answer
            if waiting == "approval":
                _announce(
                    out,
                    announced,
                    "approval",
                    key,
                    approval_url=str(response.approval_url),
                )
            else:
                _announce(out, announced, "waiting", key, reason="in_flight")
            sleep(nap)
    except KeyboardInterrupt:
        return EXIT_AMBIGUOUS, _interrupted(key)


#: What a wait that ran out of time says it was still doing.
_STILL: Final = {"approval": "awaiting approval", "in_flight": "in flight"}


def _interrupted(key: str) -> dict[str, Any]:
    return {
        "ok": False,
        "outcome": "interrupted",
        "message": own_action(
            "interrupted while waiting; the request may have been sent, so ask "
            "the same request again, which replays its outcome"
        ),
        "retry": "same_request",
        "request_key": key,
    }


def _waits_on(
    response: HostedOperationResponse, *, include_in_flight: bool
) -> str | None:
    """What a wait is waiting for in this answer, or None when it's final."""
    if response.status is HostedOperationStatus.APPROVAL_REQUIRED:
        return "approval"
    in_flight = (
        response.status is HostedOperationStatus.AMBIGUOUS
        and (response.receipt or {}).get("in_flight") is True
    )
    return "in_flight" if include_in_flight and in_flight else None


def _announce(
    out: Emit, announced: set[str], event: str, key: str, **fields: str
) -> None:
    """Emit each kind of wait event once, however long the wait."""
    tag = f"{event}:{fields.get('reason', '')}"
    if tag in announced:
        return
    announced.add(tag)
    out({"event": event, **fields, "request_key": key})


def _unknown(key: str) -> dict[str, Any]:
    return {
        "ok": False,
        "outcome": "ambiguous",
        "message": own_action(
            "OpenPassword did not answer; ask the same request again, which "
            "replays its outcome"
        ),
        "retry": "same_request",
        "request_key": key,
    }


def _answer(response: HostedOperationResponse, key: str) -> Answer:
    answer: dict[str, Any] = {
        **response.model_dump(mode="json", exclude_none=True),
        "request_key": key,
    }
    status = response.status
    if status is HostedOperationStatus.CONFIRMED:
        return EXIT_DONE, {"ok": True, **answer}
    if status is HostedOperationStatus.APPROVAL_REQUIRED:
        return EXIT_APPROVAL, {"ok": False, "retry": "same_request", **answer}
    if status is HostedOperationStatus.AMBIGUOUS:
        in_flight = (response.receipt or {}).get("in_flight") is True
        return (EXIT_WAIT if in_flight else EXIT_AMBIGUOUS), {
            "ok": False,
            "retry": "same_request",
            **answer,
        }
    refusal = access_refusal_of(response)
    if refusal is not None:
        # Refused before custody: the same grant can't succeed (1.4.0 §9).
        return EXIT_HELD, {
            "ok": False,
            "retry": "none",
            **answer,
            "outcome": refusal,
            "message": ACCESS_GUIDANCE[refusal],
        }
    if (stop := stop_of(response)) is not None:
        answer["control"], answer["scope"] = stop.control, stop.scope
        retry = "same_request"  # a stop is refused before anything is recorded
    elif status is HostedOperationStatus.FAILED_SAFE:
        retry = "new_occurrence"  # recorded against the key; it replays
    else:
        retry = "none"  # refused: the request itself has to change
    return EXIT_HELD, {"ok": False, "retry": retry, **answer}


# -- artifact get ----------------------------------------------------------------


def artifact(args: Sequence[str], stdin: bytes) -> Answer:
    """``artifact get --out PATH``: the descriptor from an answer, on stdin."""
    parser = Arguments("zeocore artifact")
    parser.add_argument("action", choices=("get",))
    parser.add_argument("--out", required=True)
    parser.add_argument("--profile")

    def body() -> Answer:
        options = parser.parse_args(list(args))
        try:
            descriptor = HostedArtifactDescriptor.model_validate(parse_json(stdin))
        except (ProtocolError, ValidationError):
            raise ArgumentsError("stdin is not an artifact descriptor") from None
        destination = Path(options.out)
        if destination.exists() or not destination.parent.is_dir():
            raise ArgumentsError("--out must be a new file in an existing directory")
        store, transport = _open(_profile(options.profile))
        try:
            content = HostedConnectionClient(transport=transport).download_artifact(
                descriptor
            )
        finally:
            transport.close()
        _write_new(destination, content)
        return EXIT_DONE, {
            "ok": True,
            "path": str(destination),
            "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content),
            "media_type": descriptor.media_type,
        }

    return _guarded(body)


def _write_new(destination: Path, content: bytes) -> None:
    """Publish the whole file at once, never over an existing one."""
    descriptor, temporary = tempfile.mkstemp(dir=destination.parent, prefix=".zeocore-")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
        os.link(temporary, destination)
    except FileExistsError:
        raise ArgumentsError("--out must be a new file") from None
    finally:
        os.unlink(temporary)
