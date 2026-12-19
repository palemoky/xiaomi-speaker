"""Tests for the one-time QR login command."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src import qr_login
from src.services.speaker import CredentialStore


class FakeResponse:
    def __init__(self, status: int = 200, text: str = "") -> None:
        self.status = status
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


def session_returning(response: object) -> MagicMock:
    session = MagicMock()
    if isinstance(response, Exception):
        session.get = MagicMock(side_effect=response)
    else:
        session.get = MagicMock(return_value=response)
    return session


def start_json(payload: dict) -> str:
    return "&&&START&&&" + json.dumps(payload)


@pytest.mark.asyncio
async def test_request_qr_sends_device_id_and_returns_urls():
    session = session_returning(
        FakeResponse(text=start_json({"qr": "https://qr", "lp": "https://lp", "timeout": 300}))
    )

    data = await qr_login.request_qr(session, "DEVICE0000000001")

    assert data["lp"] == "https://lp"
    kwargs = session.get.call_args.kwargs
    assert kwargs["cookies"]["deviceId"] == "DEVICE0000000001"
    assert kwargs["params"]["sid"] == "micoapi"


@pytest.mark.asyncio
async def test_request_qr_fails_without_qr():
    session = session_returning(FakeResponse(text=start_json({"code": 1, "desc": "no"})))

    with pytest.raises(RuntimeError, match="did not return a QR code"):
        await qr_login.request_qr(session, "D")


@pytest.mark.asyncio
async def test_wait_for_scan_returns_credentials_and_polls_once():
    session = session_returning(
        FakeResponse(text=start_json({"userId": 42, "passToken": "V1:new", "ssecurity": "s"}))
    )

    data = await qr_login.wait_for_scan(session, "https://lp", 300)

    assert (data["userId"], data["passToken"]) == (42, "V1:new")
    assert session.get.call_count == 1


@pytest.mark.asyncio
async def test_wait_for_scan_does_not_reconnect_after_refusal():
    session = session_returning(FakeResponse(status=403, text="<html>403 Forbidden</html>"))

    with pytest.raises(RuntimeError, match="HTTP 403"):
        await qr_login.wait_for_scan(session, "https://lp", 300)
    assert session.get.call_count == 1


@pytest.mark.asyncio
async def test_wait_for_scan_reports_expiry():
    session = session_returning(TimeoutError())

    with pytest.raises(RuntimeError, match="expired"):
        await qr_login.wait_for_scan(session, "https://lp", 300)


@pytest.mark.asyncio
async def test_wait_for_scan_rejects_answer_without_token():
    session = session_returning(FakeResponse(text=start_json({"code": 70016, "desc": "失败"})))

    with pytest.raises(RuntimeError, match="code=70016"):
        await qr_login.wait_for_scan(session, "https://lp", 300)


def test_print_qr_draws_a_code(capsys):
    qr_login.print_qr("https://c3.account.xiaomi.com/longPolling/login?ticket=abc")

    out = capsys.readouterr().out
    assert len(out.splitlines()) > 10
    assert "ticket" not in out


def test_replace_overrides_environment_credentials(tmp_path: Path):
    path = tmp_path / ".mi.token.credentials"
    store = CredentialStore(path, user_id="1", pass_token="V1:from-env")
    device_id = store.load()["deviceId"]

    store.replace("1", "V1:from-qr")

    # A fresh store with the same environment must keep the QR credentials.
    reloaded = CredentialStore(path, user_id="1", pass_token="V1:from-env").load()
    assert reloaded == {"deviceId": device_id, "userId": "1", "passToken": "V1:from-qr"}


def test_replace_works_without_environment_credentials(tmp_path: Path):
    path = tmp_path / ".mi.token.credentials"
    store = CredentialStore(path)
    device_id = store.load()["deviceId"]

    store.replace("7", "V1:from-qr")

    assert CredentialStore(path).load() == {
        "deviceId": device_id,
        "userId": "7",
        "passToken": "V1:from-qr",
    }


def test_changed_environment_token_still_reseeds(tmp_path: Path):
    path = tmp_path / ".mi.token.credentials"
    CredentialStore(path, user_id="1", pass_token="V1:old").replace("1", "V1:from-qr")

    reloaded = CredentialStore(path, user_id="1", pass_token="V1:newer").load()

    assert reloaded["passToken"] == "V1:newer"


@pytest.mark.parametrize(
    ("error", "code", "message"),
    [
        (KeyboardInterrupt(), 130, "Cancelled"),
        (RuntimeError("The QR code expired"), 1, "QR login failed: The QR code expired"),
    ],
)
def test_run_reports_expected_failures_without_traceback(monkeypatch, capsys, error, code, message):
    async def failing_main() -> int:
        raise error

    monkeypatch.setattr(qr_login, "main", failing_main)

    assert qr_login.run() == code
    err = capsys.readouterr().err
    assert message in err
    assert "Traceback" not in err
