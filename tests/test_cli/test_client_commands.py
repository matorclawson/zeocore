"""zeocore login, logout, whoami, connections, invoke and artifact get."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.test_integrations.hosted.test_pairing import (
    CANARY_ACCESS,
    CANARY_REFRESH,
    NOW,
    KeychainRunner,
    PairingTransportFake,
)
from zeo_core.cli import client
from zeo_core.cli.__main__ import run
from zeo_core.contracts.connections import NormalizedError, NormalizedErrorCode
from zeo_core.integrations.hosted import (
    HostedOperationRequest,
    HostedOperationResponse,
    InMemorySecureSessionStore,
    KeychainSecureSessionStore,
    PairingChallenge,
    PairingPendingError,
    SecureStoreError,
)
from zeo_core.integrations.hosted.client import (
    ACCESS_GUIDANCE,
    ACCESS_REFUSALS,
    HostedAccessRefusedError,
    HostedClientError,
    HostedSessionError,
    HostedStoppedError,
    HostedUnavailableError,
    HostedUnreachableError,
    HostedUpgradeRequiredError,
)

CONNECTION = "con_google_12345678"


class Broker(PairingTransportFake):
    """The pairing fake, plus scripted invoke answers and a pending count."""

    def __init__(self) -> None:
        super().__init__()
        self.pending = 0
        self.requests: list[HostedOperationRequest] = []
        self.answers: list[dict[str, Any] | Exception] = []
        self.closed = False
        self.revoked = False
        self.profiles: list[str | None] = []
        self.stores: dict[str | None, InMemorySecureSessionStore] = {}

    def poll_pairing(self, challenge: PairingChallenge) -> Any:  # noqa: ANN401
        if self.pending:
            self.pending -= 1
            raise PairingPendingError()
        return self.session

    def list_connections(self, session: Any) -> Any:  # noqa: ANN401
        return (self.connection,)

    def revoke_device(self, session: Any) -> None:  # noqa: ANN401
        self.revoked = True

    def refresh_session(self, session: Any) -> Any:  # noqa: ANN401
        return session

    def invoke(self, request: HostedOperationRequest) -> HostedOperationResponse:
        self.requests.append(request)
        if not self.answers:
            return super().invoke(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return HostedOperationResponse.model_validate(answer)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> Broker:
    fake = Broker()

    def make_store(profile: str | None) -> InMemorySecureSessionStore:
        fake.profiles.append(profile)
        return fake.stores.setdefault(profile, InMemorySecureSessionStore())

    monkeypatch.setattr(client, "make_store", make_store)
    monkeypatch.setattr(client, "make_transport", lambda store: fake)
    monkeypatch.setattr(client, "sleep", lambda seconds: None)
    monkeypatch.setattr(client, "now", lambda: NOW)
    monkeypatch.delenv(client.PROFILE_ENV, raising=False)
    return fake


def _paired(broker: Broker, profile: str | None = None) -> None:
    broker.stores.setdefault(profile, InMemorySecureSessionStore()).save(broker.session)


def _events() -> tuple[list[dict[str, Any]], Any]:
    seen: list[dict[str, Any]] = []
    return seen, seen.append


# -- login, logout, whoami ---------------------------------------------------------


def test_login_shows_the_code_waits_for_the_person_and_stores_the_grant(
    broker: Broker,
) -> None:
    broker.pending = 2
    seen, out = _events()
    status, answer = client.login(["--profile", "studio"], b"", out=out)
    assert status == 0
    assert seen == [
        {
            "event": "pair",
            "verification_url": "https://connect.zeroemployee.org/device",
            "user_code": "ABCD-EFGH",
            "expires_at": broker.challenge.expires_at.isoformat(),
        }
    ]
    assert answer["state"] == "paired"
    assert answer["profile"] == "studio"
    assert answer["connections"][0]["connection_id"] == CONNECTION
    assert broker.stores["studio"].load() == broker.session
    assert broker.calls[0].startswith("begin:zeocore on ")
    assert broker.calls[0].endswith(" (studio)")
    assert CANARY_ACCESS not in json.dumps(answer)
    assert broker.closed


def test_login_that_nobody_approves_expires(
    broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker.pending = 10**6
    times = iter([NOW, NOW + timedelta(minutes=11)])
    monkeypatch.setattr(client, "now", lambda: next(times))
    status, answer = client.login([], b"", out=lambda line: None)
    assert (status, answer["outcome"]) == (20, "pairing_expired")


def test_the_profile_comes_from_the_flag_or_the_environment(
    broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(client.PROFILE_ENV, "duck")
    client.whoami([], b"")
    client.whoami(["--profile", "studio"], b"")
    assert broker.profiles == ["duck", "studio"]


def test_whoami_reads_locally_and_never_prints_a_token(broker: Broker) -> None:
    assert client.whoami([], b"")[0] == 12
    _paired(broker)
    status, answer = client.whoami([], b"")
    assert status == 0
    assert answer["device_id"] == broker.session.device_id
    assert CANARY_ACCESS not in json.dumps(answer)
    assert CANARY_REFRESH not in json.dumps(answer)
    assert broker.requests == []


def test_logout_revokes_the_grant_or_says_there_was_none(broker: Broker) -> None:
    assert client.logout([], b"") == (
        0,
        {"ok": True, "state": "not_paired", "profile": None},
    )
    _paired(broker)
    status, answer = client.logout([], b"")
    assert (status, answer["state"]) == (0, "revoked")
    assert broker.revoked
    assert broker.stores[None].load() is None


def test_no_usable_session_store_fails_closed_with_12(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(profile: str | None) -> Any:  # noqa: ANN401
        raise SecureStoreError("secure session storage is unavailable")

    monkeypatch.setattr(client, "make_store", unavailable)
    for command in (client.whoami, client.connections):
        status, answer = command([], b"")
        assert (status, answer["outcome"]) == (12, "no_session_store")
    status, answer = client.invoke(["op.x", "--connection", CONNECTION], b"{}")
    assert (status, answer["outcome"]) == (12, "no_session_store")


def test_a_bad_profile_name_is_invalid_input() -> None:
    status, answer = client.whoami(["--profile", "Not A Name"], b"")
    assert (status, answer["outcome"]) == (2, "invalid_request")


def test_the_keychain_keeps_each_profile_apart_and_the_default_unchanged() -> None:
    default = KeychainSecureSessionStore(runner=KeychainRunner())
    studio = KeychainSecureSessionStore(runner=KeychainRunner(), profile="studio")
    assert default._service == "org.zeroemployee.zeocore.zeoconnect-session"
    assert studio._service == default._service + ".profile.studio"
    for bad in ("", "Studio", "-x", "a" * 33, "a/b"):
        with pytest.raises(SecureStoreError, match="profile"):
            KeychainSecureSessionStore(runner=KeychainRunner(), profile=bad)


# -- connections -------------------------------------------------------------------


def test_connections_lists_and_filters_by_service(broker: Broker) -> None:
    _paired(broker)
    status, answer = client.connections([], b"")
    assert status == 0
    (listed,) = answer["connections"]
    assert listed["connection_id"] == CONNECTION
    assert listed["service"] == "google.drive"
    assert "handle" not in listed
    assert client.connections(["--service", "youtube"], b"")[1]["connections"] == []


def test_connections_without_a_grant_is_12(broker: Broker) -> None:
    assert client.connections([], b"")[0] == 12


# -- invoke ------------------------------------------------------------------------


def _invoke(*extra: str, arguments: object | None = None) -> tuple[int, dict[str, Any]]:
    return client.invoke(
        ["google.drive.file.download", "--connection", CONNECTION, *extra],
        json.dumps({"file_id": "f"} if arguments is None else arguments).encode(),
        out=lambda line: None,
    )


def test_the_key_is_the_request_so_asking_again_replays(broker: Broker) -> None:
    _paired(broker)
    first = _invoke()[1]["request_key"]
    assert _invoke()[1]["request_key"] == first
    assert _invoke("--occurrence", "2")[1]["request_key"] != first
    assert _invoke(arguments={"file_id": "g"})[1]["request_key"] != first
    reordered = client.invoke(
        ["google.drive.file.download", "--connection", CONNECTION],
        b'{"file_id": "f"}',
    )[1]["request_key"]
    assert reordered == first
    assert [request.idempotency_key for request in broker.requests[:2]] == [first] * 2


def test_a_confirmed_call_answers_its_artifact_descriptor(broker: Broker) -> None:
    _paired(broker)
    status, answer = _invoke()
    assert status == 0
    assert answer["ok"] is True
    assert answer["status"] == "confirmed"
    assert answer["artifact"]["artifact_id"] == "art_selected_file"


def _refused(code: NormalizedErrorCode, message: str = "no") -> dict[str, Any]:
    return {
        "status": "failed_safe",
        "execution_id": "exe_x",
        "normalized_error": NormalizedError(code=code, message=message).model_dump(
            mode="json"
        ),
    }


APPROVAL = {
    "status": "approval_required",
    "execution_id": "exe_x",
    "approval_url": "https://connect.zeo.ac/approve/exe_x",
}


@pytest.mark.parametrize(
    ("answer", "status", "retry"),
    [
        (APPROVAL, 10, "same_request"),
        ({"status": "ambiguous", "execution_id": "e"}, 13, "same_request"),
        (
            {
                "status": "ambiguous",
                "execution_id": "e",
                "receipt": {"in_flight": True},
            },
            11,
            "same_request",
        ),
        (_refused(NormalizedErrorCode.PROVIDER_UNAVAILABLE), 20, "new_occurrence"),
        (
            _refused(NormalizedErrorCode.STOPPED, "stopped:dispatch:global"),
            20,
            "same_request",
        ),
        (_refused(NormalizedErrorCode.REQUEST_REFUSED), 20, "new_occurrence"),
        ({"status": "refused", "execution_id": "e"}, 20, "none"),
    ],
)
def test_each_broker_answer_has_its_exit_and_retry(
    broker: Broker, answer: dict[str, Any], status: int, retry: str
) -> None:
    _paired(broker)
    broker.answers = [answer]
    got, result = _invoke()
    assert (got, result["retry"], result["ok"]) == (status, retry, False)
    assert len(broker.requests) == 1


@pytest.mark.parametrize(
    ("error", "status", "outcome"),
    [
        (HostedUnreachableError(), 13, "ambiguous"),
        (HostedUnavailableError(), 11, "unavailable"),
        (HostedStoppedError(control="dispatch", scope="global"), 20, "stopped"),
        (HostedSessionError("paired device session is expired"), 12, "not_paired"),
        # A reworded session message can't change the exit: the type decides.
        (HostedSessionError("reworded"), 12, "not_paired"),
        (HostedClientError("paired device session is expired"), 20, "refused"),
        (HostedClientError("hosted request was refused"), 20, "refused"),
    ],
)
def test_transport_failures_have_their_exits(
    broker: Broker, error: Exception, status: int, outcome: str
) -> None:
    _paired(broker)
    broker.answers = [error]
    got, result = _invoke()
    assert (got, result["outcome"]) == (status, outcome)
    assert len(broker.requests) == 1


def test_wait_approval_announces_once_then_replays_the_same_key(broker: Broker) -> None:
    _paired(broker)
    confirmed = broker.invoke(
        HostedOperationRequest(
            connection_id=CONNECTION,
            operation_id="x.y",
            arguments={},
            idempotency_key="k",
        )
    ).model_dump(mode="json")
    broker.requests.clear()
    broker.answers = [APPROVAL, APPROVAL, confirmed]
    seen, out = _events()
    status, answer = client.invoke(
        [
            "google.drive.file.download",
            "--connection",
            CONNECTION,
            "--wait-approval",
            "60",
        ],
        b'{"file_id": "f"}',
        out=out,
    )
    assert status == 0
    assert seen == [
        {
            "event": "approval",
            "approval_url": "https://connect.zeo.ac/approve/exe_x",
            "request_key": answer["request_key"],
        }
    ]
    assert len({request.idempotency_key for request in broker.requests}) == 1
    assert len(broker.requests) == 3


def test_wait_approval_gives_up_at_its_deadline(
    broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paired(broker)
    broker.answers = [APPROVAL]
    clock = iter([0.0, 0.0, 30.0, 61.0])
    monkeypatch.setattr(client.time, "monotonic", lambda: next(clock))
    status, answer = _invoke("--wait-approval", "60")
    assert status == 10
    assert answer["approval_url"] == "https://connect.zeo.ac/approve/exe_x"


IN_FLIGHT = {"status": "ambiguous", "execution_id": "e", "receipt": {"in_flight": True}}


def _confirmed(broker: Broker) -> dict[str, Any]:
    answer = broker.invoke(
        HostedOperationRequest(
            connection_id=CONNECTION,
            operation_id="x.y",
            arguments={},
            idempotency_key="k",
        )
    ).model_dump(mode="json")
    broker.requests.clear()
    return answer


def test_wait_runs_through_approval_in_flight_and_unavailable_to_the_outcome(
    broker: Broker,
) -> None:
    _paired(broker)
    broker.answers = [
        APPROVAL,
        HostedUnavailableError(),
        IN_FLIGHT,
        IN_FLIGHT,
        _confirmed(broker),
    ]
    seen, out = _events()
    status, answer = client.invoke(
        ["google.drive.file.download", "--connection", CONNECTION, "--wait", "60"],
        b'{"file_id": "f"}',
        out=out,
    )
    assert status == 0
    key = answer["request_key"]
    # One event per kind of wait, however long it lasts.
    assert seen == [
        {
            "event": "approval",
            "approval_url": APPROVAL["approval_url"],
            "request_key": key,
        },
        {"event": "waiting", "reason": "unavailable", "request_key": key},
        {"event": "waiting", "reason": "in_flight", "request_key": key},
    ]
    assert len(broker.requests) == 5
    assert len({request.idempotency_key for request in broker.requests}) == 1


def test_wait_never_retries_an_ambiguous_answer(broker: Broker) -> None:
    _paired(broker)
    broker.answers = [{"status": "ambiguous", "execution_id": "e"}]
    status, answer = _invoke("--wait", "60")
    assert (status, answer["outcome"] if "outcome" in answer else answer["status"]) == (
        13,
        "ambiguous",
    )
    assert len(broker.requests) == 1


def test_wait_never_retries_an_unreachable_broker(broker: Broker) -> None:
    _paired(broker)
    broker.answers = [HostedUnreachableError()]
    status, _ = _invoke("--wait", "60")
    assert status == 13
    assert len(broker.requests) == 1


@pytest.mark.parametrize(
    ("answers", "status"),
    [([IN_FLIGHT], 11), ([HostedUnavailableError()], 11), ([APPROVAL], 10)],
)
def test_wait_gives_up_at_its_deadline_with_the_last_answer(
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[Any],
    status: int,
) -> None:
    _paired(broker)
    broker.answers = answers
    clock = iter([0.0, 0.0, 30.0, 61.0])
    monkeypatch.setattr(client.time, "monotonic", lambda: next(clock))
    seen, emit = _events()
    got, _ = client.invoke(
        ["google.drive.file.download", "--connection", CONNECTION, "--wait", "60"],
        b'{"file_id": "f"}',
        out=emit,
    )
    assert got == status
    # It really waited: asked at 0, 30 and 61, announced the wait once.
    assert len(broker.requests) == 3
    assert len(seen) == 1


def test_wait_cuts_its_last_sleep_to_the_time_left(
    broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paired(broker)
    broker.answers = [IN_FLIGHT]
    naps: list[float] = []
    monkeypatch.setattr(client, "sleep", naps.append)
    clock = iter([0.0, 0.0, 1.0, 1.0])
    monkeypatch.setattr(client.time, "monotonic", lambda: next(clock))
    status, _ = _invoke("--wait", "1")
    assert status == 11
    assert naps == [1.0]


@pytest.mark.parametrize(
    ("answers", "words"),
    [([IN_FLIGHT], "still in flight after waiting 60s"), ([APPROVAL], "awaiting")],
)
def test_wait_out_of_time_says_what_to_do_next(
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[Any],
    words: str,
) -> None:
    _paired(broker)
    broker.answers = answers
    clock = iter([0.0, 0.0, 61.0])
    monkeypatch.setattr(client.time, "monotonic", lambda: next(clock))
    _, answer = _invoke("--wait", "60")
    assert words in answer["message"]
    assert "ask the same request again" in answer["message"]


def test_wait_interrupted_is_json_with_the_key_not_a_traceback(
    broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paired(broker)
    broker.answers = [IN_FLIGHT]

    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(client, "sleep", interrupt)
    status, answer = _invoke("--wait", "60")
    assert (status, answer["outcome"], answer["retry"]) == (
        13,
        "interrupted",
        "same_request",
    )
    assert answer["request_key"]


def test_wait_approval_still_returns_an_in_flight_answer_at_once(
    broker: Broker,
) -> None:
    # --wait-approval keeps its meaning: approval only.
    _paired(broker)
    broker.answers = [IN_FLIGHT]
    status, _ = _invoke("--wait-approval", "60")
    assert status == 11
    assert len(broker.requests) == 1


@pytest.mark.parametrize(
    ("argv", "stdin"),
    [
        (["x.y", "--connection", CONNECTION, "--wait", "0"], b"{}"),
        (["x.y", "--connection", CONNECTION, "--wait", "3601"], b"{}"),
        (["x.y", "--connection", CONNECTION, "--wait", "-1"], b"{}"),
        (["x.y", "--connection", CONNECTION, "--wait", "abc"], b"{}"),
        (["x.y", "--connection", CONNECTION, "--wait", "1.5"], b"{}"),
        (
            ["x.y", "--connection", CONNECTION, "--wait", "5", "--wait-approval", "5"],
            b"{}",
        ),
        (["x.y"], b"{}"),
        (["x.y", "--connection", CONNECTION], b"[]"),
        (["x.y", "--connection", CONNECTION], b"not json"),
        (["x.y", "--connection", CONNECTION, "--wait-approval", "0"], b"{}"),
        (["x.y", "--connection", CONNECTION, "--nope"], b"{}"),
        (["x.y", "--connection", ""], b"{}"),
    ],
)
def test_an_unusable_invocation_is_2_and_sends_nothing(
    broker: Broker, argv: list[str], stdin: bytes
) -> None:
    _paired(broker)
    status, answer = client.invoke(argv, stdin)
    assert (status, answer["outcome"]) == (2, "invalid_request")
    assert broker.requests == []


# -- artifact get ------------------------------------------------------------------


def _descriptor(broker: Broker) -> bytes:
    return json.dumps(
        {
            "artifact_id": "art_selected_file",
            "content_sha256": "sha256:" + hashlib.sha256(broker.content).hexdigest(),
            "size_bytes": len(broker.content),
            "media_type": "text/csv",
            "filename": "selected.csv",
        }
    ).encode()


def test_artifact_get_writes_a_new_file_and_checks_its_digest(
    broker: Broker, tmp_path: Path
) -> None:
    _paired(broker)
    out = tmp_path / "selected.csv"
    status, answer = client.artifact(["get", "--out", str(out)], _descriptor(broker))
    assert status == 0
    assert out.read_bytes() == broker.content
    assert answer["sha256"] == "sha256:" + hashlib.sha256(broker.content).hexdigest()
    assert list(tmp_path.iterdir()) == [out]
    status, answer = client.artifact(["get", "--out", str(out)], _descriptor(broker))
    assert (status, answer["outcome"]) == (2, "invalid_request")


def test_artifact_bytes_that_do_not_match_are_refused_and_not_written(
    broker: Broker, tmp_path: Path
) -> None:
    _paired(broker)
    broker.content = b"other"
    descriptor = json.loads(_descriptor(broker))
    descriptor["content_sha256"] = "sha256:" + "0" * 64
    out = tmp_path / "x.csv"
    status, answer = client.artifact(
        ["get", "--out", str(out)], json.dumps(descriptor).encode()
    )
    assert (status, answer["outcome"]) == (20, "refused")
    assert not out.exists()


def test_artifact_get_needs_a_descriptor(broker: Broker, tmp_path: Path) -> None:
    status, _ = client.artifact(["get", "--out", str(tmp_path / "x")], b"{}")
    assert status == 2


# -- through the dispatcher --------------------------------------------------------


def test_the_client_commands_are_zeocore_commands(broker: Broker) -> None:
    _paired(broker)
    assert run(["whoami"], lambda: b"")[0] == 0
    status, answer = run(
        ["invoke", "google.drive.file.download", "--connection", CONNECTION],
        lambda: b'{"file_id": "f"}',
    )
    assert (status, answer["status"]) == (0, "confirmed")


def test_a_grant_is_bound_to_the_origin_it_was_paired_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[KeychainSecureSessionStore] = []
    real = KeychainSecureSessionStore

    def store(**kwargs: Any) -> KeychainSecureSessionStore:  # noqa: ANN401
        built.append(real(runner=KeychainRunner(), **kwargs))
        return built[-1]

    monkeypatch.setattr(client, "KeychainSecureSessionStore", store)
    monkeypatch.delenv("OPENPASSWORD_URL", raising=False)
    production = client.make_store(None)
    monkeypatch.setenv("OPENPASSWORD_URL", "http://localhost:8000")
    development = client.make_store(None)
    assert production._service == "org.zeroemployee.zeocore.zeoconnect-session"  # type: ignore[attr-defined]
    assert development._service.startswith(production._service + ".origin.")  # type: ignore[attr-defined]
    monkeypatch.setenv("OPENPASSWORD_URL", "http://localhost:8001")
    assert client.make_store(None)._service != development._service  # type: ignore[attr-defined]


def test_an_unusable_origin_is_invalid_input_not_an_internal_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        client, "make_store", lambda profile: InMemorySecureSessionStore()
    )
    monkeypatch.setenv("OPENPASSWORD_URL", "http://evil.example")
    monkeypatch.delenv("OPENPASSWORD_DEVELOPMENT", raising=False)
    status, answer = client.whoami([], b"")
    assert (status, answer["outcome"]) == (2, "invalid_request")


# -- Broker contract 1.4.0's refusals (base §9) --------------------------------------


@pytest.mark.parametrize("name", sorted(ACCESS_REFUSALS))
def test_an_invoke_refusal_answers_its_name_and_the_way_back(
    broker: Broker, name: str
) -> None:
    _paired(broker)
    broker.answers = [_refused(NormalizedErrorCode.REQUEST_REFUSED, name)]
    status, answer = _invoke()
    assert (status, answer["ok"], answer["outcome"], answer["retry"]) == (
        20,
        False,
        name,
        "none",
    )
    assert answer["message"] == ACCESS_GUIDANCE[name]
    assert answer["status"] == "failed_safe"  # the Broker's answer is kept
    assert len(broker.requests) == 1


@pytest.mark.parametrize("name", sorted(ACCESS_REFUSALS))
def test_a_403_refusal_answers_its_name_from_any_command(
    broker: Broker, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paired(broker)

    def refused(session: object) -> object:
        raise HostedAccessRefusedError(name)  # type: ignore[arg-type]

    monkeypatch.setattr(broker, "list_connections", refused)
    status, answer = client.connections([], b"")
    assert (status, answer["outcome"], answer["retry"]) == (20, name, "none")
    assert answer["message"] == ACCESS_GUIDANCE[name]


def test_an_invoke_stop_carries_its_control_and_scope(broker: Broker) -> None:
    _paired(broker)
    broker.answers = [
        _refused(NormalizedErrorCode.REQUEST_REFUSED, "stopped:dispatch:global")
    ]
    status, answer = _invoke()
    assert (status, answer["retry"]) == (20, "same_request")
    assert (answer["control"], answer["scope"]) == ("dispatch", "global")


def test_a_transport_stop_carries_its_control_and_scope(broker: Broker) -> None:
    _paired(broker)
    broker.answers = [HostedStoppedError(control="admission", scope="github")]
    status, answer = _invoke()
    assert (status, answer["outcome"]) == (20, "stopped")
    assert (answer["control"], answer["scope"]) == ("admission", "github")


def test_an_old_protocol_says_upgrade(broker: Broker) -> None:
    _paired(broker)
    broker.answers = [HostedUpgradeRequiredError()]
    status, answer = _invoke()
    assert (status, answer["outcome"]) == (20, "upgrade_required")
    assert "upgrade zeocore" in answer["message"]


# -- the named session file (operator, 2026-10-12) ---------------------------------


def test_the_session_file_is_used_only_when_named(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from zeo_core.integrations.hosted.file_store import FileSecureSessionStore

    monkeypatch.delenv("ZEOCORE_SESSION_FILE", raising=False)
    from zeo_core.integrations.hosted import pairing

    monkeypatch.setattr(pairing.sys, "platform", "darwin")
    unnamed = client.make_store(None)
    assert not isinstance(unnamed, FileSecureSessionStore)
    monkeypatch.setenv("ZEOCORE_SESSION_FILE", str(tmp_path / "grant.json"))
    assert isinstance(client.make_store(None), FileSecureSessionStore)


def test_a_session_file_with_a_profile_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from zeo_core.integrations.hosted.pairing import SecureStoreError

    monkeypatch.setenv("ZEOCORE_SESSION_FILE", str(tmp_path / "grant.json"))
    with pytest.raises(SecureStoreError, match="drop --profile"):
        client.make_store("ducktyper")
