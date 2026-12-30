"""Tests for keeping the Xiaomi login alive across token expiry."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.services import speaker as speaker_module
from src.services.notification import NotificationService
from src.services.speaker import USER_AGENT, CredentialStore, PassTokenAccount, SpeakerService

SID = "micoapi"
LOGIN_OK = {
    "code": 0,
    "userId": "1001",
    "passToken": "pass-from-xiaomi",
    "location": "https://example.invalid/sts",
    "nonce": 1,
    "ssecurity": "ssec",
}


def make_account(tmp_path: Path, pass_token: str = "pass-from-env") -> PassTokenAccount:
    credentials = CredentialStore(tmp_path / ".mi.token.credentials", "1001", pass_token)
    account = PassTokenAccount(
        session=MagicMock(),
        username="user",
        password="secret",
        token_store=str(tmp_path / ".mi.token"),
        credentials=credentials,
    )
    account._securityTokenService = AsyncMock(return_value="service-token")
    return account


class TestCredentialStore:
    def test_seeds_from_environment(self, tmp_path):
        store = CredentialStore(tmp_path / "creds", "1001", "env-token")

        loaded = store.load()

        assert loaded["userId"] == "1001"
        assert loaded["passToken"] == "env-token"
        assert len(loaded["deviceId"]) == 16

    def test_device_id_is_stable(self, tmp_path):
        path = tmp_path / "creds"

        first = CredentialStore(path, "1001", "env-token").load()["deviceId"]
        second = CredentialStore(path, "1001", "env-token").load()["deviceId"]

        assert first == second

    def test_keeps_token_from_xiaomi_while_environment_is_unchanged(self, tmp_path):
        path = tmp_path / "creds"
        store = CredentialStore(path, "1001", "env-token")
        store.load()
        store.remember({"userId": "1001", "passToken": "newer-token"})

        # A restart with the same environment must not bring the old value back
        assert CredentialStore(path, "1001", "env-token").load()["passToken"] == "newer-token"

    def test_changed_environment_replaces_stored_token(self, tmp_path):
        path = tmp_path / "creds"
        store = CredentialStore(path, "1001", "env-token")
        device_id = store.load()["deviceId"]
        store.remember({"userId": "1001", "passToken": "newer-token"})

        loaded = CredentialStore(path, "1001", "token-pasted-by-user").load()

        assert loaded["passToken"] == "token-pasted-by-user"
        assert loaded["deviceId"] == device_id

    def test_without_configured_token_only_device_id_is_returned(self, tmp_path):
        assert set(CredentialStore(tmp_path / "creds").load()) == {"deviceId"}

    def test_remember_ignores_incomplete_token(self, tmp_path):
        store = CredentialStore(tmp_path / "creds", "1001", "env-token")
        store.load()

        store.remember({"deviceId": "X"})

        assert store.load()["passToken"] == "env-token"

    def test_corrupt_file_is_replaced(self, tmp_path):
        path = tmp_path / "creds"
        path.write_text("{not json")

        assert CredentialStore(path, "1001", "env-token").load()["passToken"] == "env-token"

    def test_file_is_private(self, tmp_path):
        path = tmp_path / "creds"
        CredentialStore(path, "1001", "env-token").load()

        assert path.stat().st_mode & 0o777 == 0o600


def library_login(*answers, account=None, seen=None):
    """Patch the library's HTTP login call; optionally record the token `account` sent."""

    calls = iter(answers)

    async def fake(uri, data=None):
        if seen is not None:
            seen.append((uri.split("?")[0], dict(account.token or {})))
        answer = next(calls)
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    mock = AsyncMock(side_effect=fake)
    return patch.object(speaker_module.MiAccount, "_serviceLogin", mock)


class TestPassTokenAccount:
    async def test_login_sends_stored_pass_token(self, tmp_path):
        account = make_account(tmp_path)
        seen: list = []

        with library_login(LOGIN_OK, account=account, seen=seen):
            assert await account.login(SID) is True

        assert seen[0][1]["passToken"] == "pass-from-env"
        assert seen[0][1]["userId"] == "1001"
        assert account.token[SID] == ("ssec", "service-token")

    async def test_relogin_after_token_reset_still_uses_pass_token(self, tmp_path):
        """The library wipes its token on an auth error; the passToken must survive that."""
        account = make_account(tmp_path)
        seen: list = []

        with library_login(LOGIN_OK, LOGIN_OK, account=account, seen=seen):
            await account.login(SID)
            device_id = account.token["deviceId"]
            account.token = None  # what MiAccount.mi_request does on a 401
            assert await account.login(SID) is True

        assert seen[1][1]["passToken"] == "pass-from-xiaomi"
        assert seen[1][1]["deviceId"] == device_id

    async def test_expired_service_token_recovers_through_mi_request(self, tmp_path):
        """End to end: a 401 on a request re-logs in by passToken and the retry succeeds."""
        account = make_account(tmp_path)

        def response(status, payload):
            resp = MagicMock()
            resp.status = status
            resp.json = AsyncMock(return_value=payload)
            resp.text = AsyncMock(return_value=str(payload))
            ctx = MagicMock()
            ctx.__aenter__ = AsyncMock(return_value=resp)
            ctx.__aexit__ = AsyncMock(return_value=False)
            return ctx

        account.session.request = MagicMock(
            side_effect=[response(401, "Unauthorized"), response(200, {"code": 0, "data": []})]
        )

        with library_login(LOGIN_OK, LOGIN_OK) as login:
            await account.login(SID)
            result = await account.mi_request(SID, "https://example.invalid/devices", None, {})

        assert result == {"code": 0, "data": []}
        assert login.await_count == 2  # one initial login, one passToken re-login
        assert all(call.args[0].startswith("serviceLogin?") for call in login.await_args_list)

    async def test_every_request_carries_the_same_user_agent(self, tmp_path):
        """Not patched at _serviceLogin: that is where the library picks a random one."""
        account = make_account(tmp_path)

        def response(payload):
            resp = MagicMock()
            resp.status = 200
            resp.read = AsyncMock(return_value=b"&&&START&&&" + json.dumps(payload).encode())
            resp.json = AsyncMock(return_value=payload)
            ctx = MagicMock()
            ctx.__aenter__ = AsyncMock(return_value=resp)
            ctx.__aexit__ = AsyncMock(return_value=False)
            return ctx

        account.session.request = MagicMock(
            side_effect=[response(LOGIN_OK), response(LOGIN_OK), response({"code": 0})]
        )

        await account.login(SID)
        account.token = None  # what MiAccount.mi_request does on a 401
        await account.mi_request(SID, "https://example.invalid/devices", None, {})

        sent = [call.kwargs["headers"]["User-Agent"] for call in account.session.request.mock_calls]
        assert sent == [USER_AGENT] * 3  # two logins and the request itself

    async def test_login_clears_cookies_left_by_earlier_login(self, tmp_path):
        account = make_account(tmp_path)

        with library_login(LOGIN_OK):
            await account.login(SID)

        account.session.cookie_jar.clear.assert_called_once()

    async def test_answer_without_pass_token_keeps_the_one_we_sent(self, tmp_path):
        """Xiaomi may omit the passToken from a successful answer."""
        account = make_account(tmp_path)
        answer = {k: v for k, v in LOGIN_OK.items() if k != "passToken"}

        with library_login(answer):
            assert await account.login(SID) is True

        assert account.token["passToken"] == "pass-from-env"

    async def test_login_stores_token_returned_by_xiaomi(self, tmp_path):
        account = make_account(tmp_path)

        with library_login(LOGIN_OK):
            await account.login(SID)

        assert account.credentials.load()["passToken"] == "pass-from-xiaomi"

    async def test_rejected_pass_token_never_falls_back_to_password(self, tmp_path):
        account = make_account(tmp_path)
        device_id = account.credentials.load()["deviceId"]
        rejected = {"code": 70016, "qs": "", "sid": SID, "_sign": "", "callback": ""}

        with library_login(rejected) as login:
            assert await account.login(SID) is False

        login.assert_awaited_once()  # serviceLoginAuth2 (password) was never sent
        assert not (tmp_path / ".mi.token").exists()  # the library removed its own file
        kept = account.credentials.load()
        assert kept["passToken"] == "pass-from-env"
        assert kept["deviceId"] == device_id

    async def test_password_login_still_used_without_pass_token(self, tmp_path):
        credentials = CredentialStore(tmp_path / ".mi.token.credentials")
        account = PassTokenAccount(
            MagicMock(), "user", "secret", str(tmp_path / ".mi.token"), credentials
        )
        account._securityTokenService = AsyncMock(return_value="service-token")
        challenge = {"code": 70016, "qs": "", "sid": SID, "_sign": "", "callback": ""}

        with library_login(challenge, LOGIN_OK) as login:
            assert await account.login(SID) is True

        assert login.await_args_list[1].args[0] == "serviceLoginAuth2"

    async def test_failed_login_is_not_retried_during_cooldown(self, tmp_path):
        account = make_account(tmp_path)

        with library_login(RuntimeError("rejected")) as login:
            assert await account.login(SID) is False
            assert await account.login(SID) is False

        login.assert_awaited_once()

    async def test_new_pass_token_is_tried_during_cooldown(self, tmp_path):
        """The cooldown guards the passToken that failed, not one from a QR login since."""
        account = make_account(tmp_path)
        seen: list = []

        with library_login(RuntimeError("rejected"), LOGIN_OK, account=account, seen=seen):
            assert await account.login(SID) is False
            CredentialStore(account.credentials.path).replace("1001", "token-from-qr")
            assert await account.login(SID) is True

        assert seen[1][1]["passToken"] == "token-from-qr"

    async def test_login_is_retried_after_cooldown(self, tmp_path):
        account = make_account(tmp_path)

        with library_login(RuntimeError("rejected"), LOGIN_OK):
            await account.login(SID)
            later = speaker_module.time.monotonic() + speaker_module.LOGIN_RETRY_COOLDOWN + 1
            with patch.object(speaker_module.time, "monotonic", return_value=later):
                assert await account.login(SID) is True


@pytest.fixture
def speaker_settings(tmp_path):
    with patch("src.services.speaker.settings") as mock_settings:
        mock_settings.mi_user = "user"
        mock_settings.mi_pass = "secret"
        mock_settings.mi_did = "uuid-1"
        mock_settings.mi_user_id = "1001"
        mock_settings.mi_pass_token = "env-token"
        mock_settings.mi_token_path = str(tmp_path / ".mi.token")
        yield mock_settings


def mina(device_list):
    service = MagicMock()
    service.device_list = device_list
    service.play_by_url = AsyncMock(return_value={"code": 0})
    return service


DEVICES = [{"name": "Speaker", "deviceID": "uuid-1", "miotDID": "42"}]


class TestSpeakerLoginState:
    async def test_status_is_unknown_before_first_attempt(self, speaker_settings):
        assert SpeakerService().status() == {"xiaomi_login": "unknown", "last_login_ok": None}

    async def test_connect_records_success(self, speaker_settings):
        service = SpeakerService()
        with (
            patch("src.services.speaker.ClientSession", return_value=MagicMock()),
            patch(
                "src.services.speaker.MiNAService",
                return_value=mina(AsyncMock(return_value=DEVICES)),
            ),
        ):
            await service.connect()

        status = service.status()
        assert status["xiaomi_login"] == "ok"
        assert status["last_login_ok"] is not None

    async def test_failed_connect_is_retried_from_scratch(self, speaker_settings):
        """A failed connect must not leave a half-initialised service behind."""
        service = SpeakerService()
        failing = mina(AsyncMock(side_effect=Exception("Login failed")))
        with (
            patch("src.services.speaker.ClientSession", return_value=MagicMock()),
            patch("src.services.speaker.MiNAService", return_value=failing),
        ):
            assert await service.check_login() is False
            assert service.service is None
            assert service.status()["xiaomi_login"] == "failed"

        working = mina(AsyncMock(return_value=DEVICES))
        with patch("src.services.speaker.MiNAService", return_value=working):
            assert await service.check_login() is True

        assert service.service is working
        assert service.device_id == "uuid-1"
        assert service.status()["xiaomi_login"] == "ok"

    async def test_check_login_detects_login_lost_after_connect(self, speaker_settings):
        service = SpeakerService()
        service.service = mina(AsyncMock(side_effect=Exception("Login failed")))
        service._record_login(True)

        assert await service.check_login() is False
        assert service.status()["xiaomi_login"] == "failed"

    async def test_ensure_ready_trusts_recent_success(self, speaker_settings):
        service = SpeakerService()
        service.service = mina(AsyncMock(return_value=DEVICES))
        service._record_login(True)

        assert await service.ensure_ready() is True
        service.service.device_list.assert_not_awaited()

    async def test_ensure_ready_rechecks_stale_success(self, speaker_settings):
        service = SpeakerService()
        service.service = mina(AsyncMock(return_value=DEVICES))
        service._record_login(True)
        service.last_login_ok_at -= speaker_module.READY_MAX_AGE + 1

        assert await service.ensure_ready() is True
        service.service.device_list.assert_awaited_once()

    async def test_ensure_ready_rechecks_after_failure(self, speaker_settings):
        service = SpeakerService()
        service.service = mina(AsyncMock(side_effect=Exception("Login failed")))
        service._record_login(False)

        assert await service.ensure_ready() is False

    async def test_playback_login_failure_marks_login_failed(self, speaker_settings):
        service = SpeakerService()
        service.service = mina(AsyncMock(return_value=DEVICES))
        service.service.play_by_url = AsyncMock(side_effect=Exception("Error x: Login failed"))
        service._record_login(True)

        assert await service.play_audio_url("http://example.invalid/a.wav") is False
        assert service.status()["xiaomi_login"] == "failed"

    async def test_other_playback_errors_leave_login_state_alone(self, speaker_settings):
        service = SpeakerService()
        service.service = mina(AsyncMock(return_value=DEVICES))
        service.service.play_by_url = AsyncMock(side_effect=Exception("timeout"))
        service._record_login(True)

        assert await service.play_audio_url("http://example.invalid/a.wav") is False
        assert service.status()["xiaomi_login"] == "ok"


class TestLoginWithoutConnection:
    """Logins while no connection was ever established, as after a failed start.

    Every such attempt builds a new account, so nothing here may live on it.
    """

    @pytest.fixture
    def xiaomi(self):
        """A session that answers the device list; the login itself is set per test."""
        devices = MagicMock()
        devices.status = 200
        devices.json = AsyncMock(return_value={"code": 0, "data": DEVICES})
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=devices)
        ctx.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.request = MagicMock(return_value=ctx)
        with (
            patch("src.services.speaker.ClientSession", return_value=session),
            patch.object(
                speaker_module.MiAccount,
                "_securityTokenService",
                AsyncMock(return_value="service-token"),
            ),
        ):
            yield session

    async def test_failed_login_is_not_repeated_during_cooldown(self, speaker_settings, xiaomi):
        """A burst of notifications after a failed start must not be a burst of logins."""
        service = SpeakerService()

        with library_login(RuntimeError("rejected")) as login:
            assert await service.check_login() is False
            assert await service.check_login() is False
            assert await service.check_login() is False

        login.assert_awaited_once()

    async def test_login_is_tried_again_after_cooldown(self, speaker_settings, xiaomi):
        service = SpeakerService()

        with library_login(RuntimeError("rejected"), LOGIN_OK) as login:
            assert await service.check_login() is False
            later = speaker_module.time.monotonic() + speaker_module.LOGIN_RETRY_COOLDOWN + 1
            with patch.object(speaker_module.time, "monotonic", return_value=later):
                assert await service.check_login() is True

        assert login.await_count == 2

    async def test_credentials_from_a_qr_login_are_tried_at_once(
        self, speaker_settings, xiaomi, tmp_path
    ):
        service = SpeakerService()

        with library_login(RuntimeError("rejected"), LOGIN_OK) as login:
            assert await service.check_login() is False
            CredentialStore(tmp_path / ".mi.token.credentials").replace("1001", "token-from-qr")
            assert await service.check_login() is True

        assert login.await_count == 2
        assert service.status()["xiaomi_login"] == "ok"


class TestKeepalive:
    @pytest.fixture
    def service(self):
        with (
            patch("src.services.notification.TTSService"),
            patch("src.services.notification.SpeakerService") as speaker_cls,
        ):
            speaker_cls.return_value.check_login = AsyncMock(return_value=True)
            speaker_cls.return_value.close = AsyncMock()
            yield NotificationService()

    async def test_checks_login_at_startup_and_on_interval(self, service):
        with patch("src.services.notification.settings") as mock_settings:
            mock_settings.mi_keepalive_interval = 0.01
            service.start_keepalive()
            await asyncio.sleep(0.05)
            await service.cleanup()

        assert service.speaker.check_login.await_count >= 2
        assert service.keepalive_task.done()

    async def test_failed_check_does_not_stop_the_loop(self, service):
        service.speaker.check_login = AsyncMock(return_value=False)
        with patch("src.services.notification.settings") as mock_settings:
            mock_settings.mi_keepalive_interval = 0.01
            service.start_keepalive()
            await asyncio.sleep(0.05)
            await service.cleanup()

        assert service.speaker.check_login.await_count >= 2

    async def test_zero_interval_disables_keepalive(self, service):
        with patch("src.services.notification.settings") as mock_settings:
            mock_settings.mi_keepalive_interval = 0
            service.start_keepalive()

        assert service.keepalive_task is None
        service.speaker.check_login.assert_not_awaited()


class TestFailureIsReported:
    @pytest.fixture
    def client(self):
        from src.server import app

        return TestClient(app)

    @pytest.fixture
    def notification(self):
        with patch("src.api.webhooks.notification") as mock:
            mock.send_custom_notification = AsyncMock(return_value=True)
            mock.speaker.ensure_ready = AsyncMock(return_value=True)
            mock.speaker.status = MagicMock(
                return_value={"xiaomi_login": "ok", "last_login_ok": "2026-01-01T00:00:00+00:00"}
            )
            yield mock

    def test_custom_notification_rejected_when_login_failed(self, client, notification):
        notification.speaker.ensure_ready = AsyncMock(return_value=False)
        with patch("src.api.webhooks.settings") as mock_settings:
            mock_settings.api_secret = "s"
            response = client.post(
                "/webhook/custom", json={"message": "hi"}, headers={"Speaker-API-Secret": "s"}
            )

        assert response.status_code == 503
        assert "Xiaomi login failed" in response.json()["detail"]
        notification.send_custom_notification.assert_not_awaited()

    def test_custom_notification_checks_auth_before_login(self, client, notification):
        with patch("src.api.webhooks.settings") as mock_settings:
            mock_settings.api_secret = "s"
            response = client.post("/webhook/custom", json={"message": "hi"})

        assert response.status_code == 401
        notification.speaker.ensure_ready.assert_not_awaited()

    def test_health_reports_login_state(self, client, notification):
        response = client.get("/health")

        assert response.status_code == 200
        assert response.json() == {
            "status": "healthy",
            "xiaomi_login": "ok",
            "last_login_ok": "2026-01-01T00:00:00+00:00",
        }

    def test_health_reports_degraded_but_stays_200_when_login_failed(self, client, notification):
        """The container health check must keep passing: the tunnel depends on it."""
        notification.speaker.status.return_value = {"xiaomi_login": "failed", "last_login_ok": None}

        response = client.get("/health")

        assert response.status_code == 200
        assert response.json()["status"] == "degraded"
        assert response.json()["xiaomi_login"] == "failed"

    def test_health_stays_healthy_before_first_login_attempt(self, client, notification):
        notification.speaker.status.return_value = {
            "xiaomi_login": "unknown",
            "last_login_ok": None,
        }

        assert client.get("/health").json()["status"] == "healthy"

    def test_readiness_is_200_while_login_works(self, client, notification):
        response = client.get("/health/ready")

        assert response.status_code == 200
        assert response.json() == client.get("/health").json()

    def test_readiness_is_503_when_login_failed(self, client, notification):
        notification.speaker.status.return_value = {"xiaomi_login": "failed", "last_login_ok": None}

        response = client.get("/health/ready")

        assert response.status_code == 503
        assert response.json() == {
            "status": "degraded",
            "xiaomi_login": "failed",
            "last_login_ok": None,
        }

    def test_login_check_logs_in_now_and_reports_the_result(self, client, notification):
        with patch("src.api.webhooks.settings") as mock_settings:
            mock_settings.api_secret = "s"
            response = client.post("/login/check", headers={"Speaker-API-Secret": "s"})

        notification.speaker.ensure_ready.assert_awaited_once()
        assert response.status_code == 200
        assert response.json()["xiaomi_login"] == "ok"

    def test_login_check_is_503_when_the_login_still_fails(self, client, notification):
        notification.speaker.ensure_ready = AsyncMock(return_value=False)
        notification.speaker.status.return_value = {"xiaomi_login": "failed", "last_login_ok": None}
        with patch("src.api.webhooks.settings") as mock_settings:
            mock_settings.api_secret = "s"
            response = client.post("/login/check", headers={"Speaker-API-Secret": "s"})

        assert response.status_code == 503
        assert response.json()["status"] == "degraded"

    def test_login_check_requires_the_api_secret(self, client, notification):
        with patch("src.api.webhooks.settings") as mock_settings:
            mock_settings.api_secret = "s"
            response = client.post("/login/check")

        assert response.status_code == 401
        notification.speaker.ensure_ready.assert_not_awaited()

    def test_readiness_is_200_before_first_login_attempt(self, client, notification):
        notification.speaker.status.return_value = {
            "xiaomi_login": "unknown",
            "last_login_ok": None,
        }

        assert client.get("/health/ready").status_code == 200


def test_credential_store_file_holds_no_service_tokens(tmp_path):
    """Only the long-lived fields belong in the store."""
    store = CredentialStore(tmp_path / "creds", "1001", "env-token")
    store.load()
    store.remember({"userId": "1001", "passToken": "t", "micoapi": ("ssec", "service-token")})

    assert set(json.loads((tmp_path / "creds").read_text())) == {
        "deviceId",
        "userId",
        "passToken",
        "seed",
    }


@pytest.mark.asyncio
async def test_login_without_any_credentials_does_not_contact_xiaomi(tmp_path):
    """With no passToken and no password there is nothing to send to Xiaomi."""
    from unittest.mock import MagicMock

    from src.services.speaker import CredentialStore, PassTokenAccount

    session = MagicMock()
    account = PassTokenAccount(
        session=session,
        username="",
        password="",
        token_store=str(tmp_path / ".mi.token"),
        credentials=CredentialStore(tmp_path / ".mi.token.credentials"),
    )

    assert await account.login("micoapi") is False
    session.request.assert_not_called()
    assert account.cooldown.blocks(None) is False
