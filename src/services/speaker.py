"""MiService integration for Xiaomi speaker control."""

import hashlib
import json
import logging
import secrets
import string
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiohttp import ClientSession
from miservice import MiAccount, MiNAService

from src.config import settings

logger = logging.getLogger(__name__)

# After a failed login, further attempts within this window fail fast. A burst of
# notifications must not turn into a burst of logins, which invites risk control.
LOGIN_RETRY_COOLDOWN = 300.0
# A login confirmed more recently than this is trusted without asking Xiaomi again.
READY_MAX_AGE = 300.0
# Every request to Xiaomi carries this User-Agent, the QR login included. The
# passToken is issued to one deviceId; miservice would otherwise pick a new random
# browser for each login, so that one device seems to change browser every day.
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0 Mobile Safari/537.36"
)


class CredentialStore:
    """Keeps the long-lived login credentials outside miservice's token file.

    miservice deletes its token file whenever a login fails, and with it the
    passToken and the deviceId. This store survives that, so a re-login can
    start from the passToken again and keeps presenting the same deviceId.

    MI_USER_ID / MI_PASS_TOKEN from the environment only seed the store: they
    are applied when they change, so a passToken refreshed by Xiaomi is not
    overwritten by the older value from the environment on every start.
    """

    def __init__(self, path: Path, user_id: str = "", pass_token: str = "") -> None:
        self.path = path
        self.user_id = user_id
        self.pass_token = pass_token

    def _seed(self) -> str:
        """Fingerprint of the configured credentials, to notice when they change."""
        if not (self.user_id and self.pass_token):
            return ""
        return hashlib.sha256(f"{self.user_id}:{self.pass_token}".encode()).hexdigest()

    def _read(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text())
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"Failed to read credential store {self.path}: {e}")
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict[str, str]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(data, indent=2))
            self.path.chmod(0o600)
        except OSError as e:
            logger.error(f"Failed to write credential store {self.path}: {e}")

    def load(self) -> dict[str, str]:
        """Return deviceId plus, when known, userId and passToken."""
        data = self._read()
        changed = False

        if not data.get("deviceId"):
            alphabet = string.ascii_uppercase + string.digits
            data["deviceId"] = "".join(secrets.choice(alphabet) for _ in range(16))
            changed = True

        seed = self._seed()
        if seed and data.get("seed") != seed:
            data.update(userId=self.user_id, passToken=self.pass_token, seed=seed)
            changed = True
            logger.info("Credential store seeded from MI_USER_ID and MI_PASS_TOKEN")

        if changed:
            self._write(data)
        return {k: data[k] for k in ("deviceId", "userId", "passToken") if data.get(k)}

    def remember(self, token: dict[str, Any]) -> None:
        """Keep the userId/passToken Xiaomi returned from a successful login."""
        user_id, pass_token = token.get("userId"), token.get("passToken")
        if not (user_id and pass_token):
            return
        data = self._read()
        if data.get("userId") == str(user_id) and data.get("passToken") == pass_token:
            return
        data.update(userId=str(user_id), passToken=pass_token)
        self._write(data)
        logger.info("Credential store updated with the passToken returned by Xiaomi")

    def replace(self, user_id: str, pass_token: str) -> None:
        """Store credentials from an interactive login, overriding the environment.

        The current environment fingerprint is kept as the seed, so an older
        MI_PASS_TOKEN still present in the environment does not overwrite them.
        """
        data = self._read()
        data.update(userId=str(user_id), passToken=pass_token)
        seed = self._seed()
        if seed:
            data["seed"] = seed
        self._write(data)


class LoginCooldown:
    """Remembers a failed login, so the same passToken is not tried again at once.

    It belongs to the SpeakerService, not to the account: a connect that fails
    throws its account away, and the cooldown has to outlive it.
    """

    def __init__(self) -> None:
        self._failed_at: float | None = None
        self._pass_token: str | None = None

    def blocks(self, pass_token: str | None) -> bool:
        """True while the last failure is recent and was with this same passToken.

        A passToken stored since the failure (a QR login) is tried at once.
        """
        return (
            self._failed_at is not None
            and time.monotonic() - self._failed_at < LOGIN_RETRY_COOLDOWN
            and pass_token == self._pass_token
        )

    def failed(self, pass_token: str | None) -> None:
        self._failed_at = time.monotonic()
        self._pass_token = pass_token

    def succeeded(self) -> None:
        self._failed_at = None


class _FixedUserAgent:
    """Stands in for miservice's random User-Agent generator."""

    random = USER_AGENT


class PassTokenAccount(MiAccount):
    """MiAccount that always logs in from the stored passToken.

    Stock MiAccount resets its whole token when a serviceToken expires, which
    throws the passToken away and leaves only the password login. Xiaomi now
    answers that with a verification challenge, so the account stays logged out
    until the process restarts. Re-applying the stored credentials before every
    login keeps the passToken route available.

    While a passToken is stored the password login is never attempted.

    Stock MiAccount also draws a random User-Agent for each login; this one
    always sends USER_AGENT.
    """

    token: dict[str, Any] | None

    def __init__(
        self,
        session: ClientSession,
        username: str,
        password: str,
        token_store: str,
        credentials: CredentialStore,
        cooldown: LoginCooldown | None = None,
    ) -> None:
        super().__init__(session, username, password, token_store)
        # The library reads `ua.random` before each login and sends `now_ua`
        # with every other request.
        self.ua = _FixedUserAgent()
        self.now_ua = USER_AGENT
        self.credentials = credentials
        self.cooldown = cooldown or LoginCooldown()

    async def login(self, sid: str) -> bool:
        stored = self.credentials.load()
        if self.cooldown.blocks(stored.get("passToken")):
            logger.warning("Skipping Xiaomi login: the last attempt failed moments ago")
            return False

        if not stored.get("passToken") and not (self.username and self.password):
            # Nothing to log in with yet. Do not start the cooldown, so a QR
            # login takes effect on the next attempt.
            logger.error("Not logged in to Xiaomi; run: python -m src.qr_login")
            return False

        self.token = {**(self.token or {}), **stored}
        # Start from a clean cookie jar, as a fresh process would. Cookies left by
        # an earlier login make Xiaomi answer without a passToken, which the
        # library cannot handle.
        cookie_jar = getattr(self.session, "cookie_jar", None)
        if cookie_jar is not None:
            cookie_jar.clear()
        ok = bool(await super().login(sid))
        if ok and self.token:
            self.cooldown.succeeded()
            self.credentials.remember(self.token)
        else:
            self.cooldown.failed(stored.get("passToken"))
        return ok

    async def _serviceLogin(self, uri: str, data: Any = None) -> Any:
        if uri.startswith("serviceLoginAuth2") and (self.token or {}).get("passToken"):
            # Xiaomi rejected the passToken and the library is about to try the
            # password. That login cannot complete (it asks for verification)
            # and repeated attempts put the account under risk control.
            raise RuntimeError("Xiaomi rejected the passToken; refresh MI_PASS_TOKEN")

        resp = await super()._serviceLogin(uri, data)
        # A successful answer may omit the passToken when Xiaomi considers the
        # one we sent still current; the library reads it unconditionally.
        if (
            isinstance(resp, dict)
            and resp.get("code") == 0
            and resp.get("ssecurity")
            and resp.get("location")
            and "passToken" not in resp
            and self.token
            and self.token.get("passToken")
        ):
            resp["passToken"] = self.token["passToken"]
        return resp


class SpeakerService:
    """Service for controlling Xiaomi speaker via MiService (async)."""

    def __init__(self) -> None:
        """Initialize the speaker service."""
        # 初始时，self.device_id 存储的是用户配置的值（可能是数字ID、UUID或名称）
        # 在 connect() 成功后，它会被更新为真实的 UUID
        self.device_id = str(settings.mi_did)
        logger.info(f"Configured device identifier: {self.device_id}")

        self.account: MiAccount | None = None
        self.service: MiNAService | None = None
        self.session: ClientSession | None = None
        self._login_cooldown = LoginCooldown()

        # Login state: None until the first attempt, then True/False.
        self.login_ok: bool | None = None
        self.last_login_ok_at: float | None = None

    def _record_login(self, ok: bool) -> None:
        self.login_ok = ok
        if ok:
            self.last_login_ok_at = time.time()

    def status(self) -> dict[str, str | None]:
        """Login state for the health endpoint."""
        state = {None: "unknown", True: "ok", False: "failed"}[self.login_ok]
        last_ok = (
            datetime.fromtimestamp(self.last_login_ok_at, UTC).isoformat(timespec="seconds")
            if self.last_login_ok_at
            else None
        )
        return {"xiaomi_login": state, "last_login_ok": last_ok}

    async def connect(self) -> None:
        """Connect to Xiaomi account and initialize MiNA service."""
        try:
            logger.info("Connecting to Xiaomi account...")

            if not self.session:
                self.session = ClientSession()

            # Ensure token directory exists
            token_path = Path(settings.mi_token_path)
            token_path.parent.mkdir(parents=True, exist_ok=True)
            logger.info(f"Using token file: {token_path}")

            credentials = CredentialStore(
                token_path.with_name(f"{token_path.name}.credentials"),
                user_id=settings.mi_user_id,
                pass_token=settings.mi_pass_token,
            )
            account = PassTokenAccount(
                session=self.session,
                username=settings.mi_user,
                password=settings.mi_pass,
                token_store=str(token_path),  # Enable token persistence
                credentials=credentials,
                cooldown=self._login_cooldown,
            )
            service = MiNAService(account)

            # Get device list to find the correct UUID
            try:
                devices = await service.device_list()
                logger.info(f"Found {len(devices)} devices attached to account")

                target_did = str(settings.mi_did)

                # Build lookup dictionaries for O(1) access
                devices_by_uuid = {}
                devices_by_miot_did = {}
                devices_by_name = {}

                for device in devices:
                    d_name = device.get("name", "Unknown")
                    d_uuid = device.get("deviceID", "")
                    d_miot_did = str(device.get("miotDID", ""))
                    d_hardware = device.get("hardware", "")

                    # Build lookup dictionaries
                    if d_uuid:
                        devices_by_uuid[d_uuid] = device
                    if d_miot_did:
                        devices_by_miot_did[d_miot_did] = device
                    if d_name:
                        devices_by_name[d_name] = device

                    # Debug log
                    logger.debug(
                        f"Device: Name='{d_name}', Model='{d_hardware}', MiotDID='{d_miot_did}', UUID='{d_uuid}'"
                    )

                # Try to find device (priority: UUID > MiotDID > Name)
                found_device = None

                if target_did in devices_by_uuid:
                    found_device = devices_by_uuid[target_did]
                    logger.info(f"Matched device by UUID: {target_did}")
                elif target_did in devices_by_miot_did:
                    found_device = devices_by_miot_did[target_did]
                    logger.info(f"Matched device by MiotDID (Numeric): {target_did}")
                elif target_did in devices_by_name:
                    found_device = devices_by_name[target_did]
                    logger.info(f"Matched device by Name: {target_did}")

                if found_device:
                    # Update self.device_id to UUID for API calls
                    self.device_id = found_device.get("deviceID")
                    logger.info(
                        f"Connected to: {found_device.get('name')} (UUID: {self.device_id})"
                    )
                else:
                    # Device not found, print available devices
                    logger.error(f"Target device '{target_did}' not found in account!")
                    logger.error("Available devices:")
                    for d in devices:
                        logger.error(
                            f"  - Name: {d.get('name')} | "
                            f"ID: {d.get('miotDID', 'N/A')} | "
                            f"UUID: {d.get('deviceID')}"
                        )
                    raise ValueError(f"Device '{target_did}' not found.")

            except Exception as e:
                logger.error(f"Failed to get device list or find device: {e}")
                raise

            # Only a fully resolved connection is kept, so a failed attempt is
            # retried from scratch instead of leaving a half-initialised service.
            self.account = account
            self.service = service
            self._record_login(True)

        except Exception as e:
            self._record_login(False)
            logger.error(f"Failed to connect to Xiaomi account: {e}")
            logger.error(
                "Please check MI_USER_ID, MI_PASS_TOKEN (or MI_USER, MI_PASS) and MI_DID "
                "environment variables"
            )
            raise

    async def check_login(self) -> bool:
        """Ask Xiaomi for the device list to confirm (and refresh) the login.

        Never raises: the result is recorded and returned.
        """
        try:
            if not self.service:
                await self.connect()
            else:
                await self.service.device_list()
                self._record_login(True)
        except Exception as e:
            self._record_login(False)
            logger.error(f"Xiaomi login check failed: {e}")
            return False
        return True

    async def ensure_ready(self, max_age: float = READY_MAX_AGE) -> bool:
        """Return True when the login is known to work, checking it if stale."""
        if (
            self.login_ok
            and self.last_login_ok_at is not None
            and time.time() - self.last_login_ok_at < max_age
        ):
            return True
        return await self.check_login()

    async def close(self) -> None:
        """Close the aiohttp session."""
        if self.session:
            await self.session.close()
            self.session = None

    def _note_playback_error(self, error: Exception) -> None:
        """Mark the login as failed when a playback call died on authentication."""
        if "login failed" in str(error).lower():
            self._record_login(False)

    async def play_audio_url(self, audio_url: str) -> bool:
        """Play audio from URL on the speaker."""
        # Auto-connect if not connected
        if not self.service:
            await self.connect()

        assert self.service is not None  # For mypy

        try:
            logger.info(f"Playing audio from URL: {audio_url}")
            # Use MiNAService to play audio by URL (requires UUID)
            result = await self.service.play_by_url(self.device_id, audio_url)

            logger.debug(f"play_by_url result: {result}")

            # Check result
            if result is None or result == "":
                return True
            elif isinstance(result, dict):
                if result.get("code") == 0 or result.get("status") == "success":
                    return True
                else:
                    logger.error(f"API returned error: {result}")
                    return False
            return True

        except Exception as e:
            self._note_playback_error(e)
            logger.error(f"Failed to play audio: {e}", exc_info=True)
            return False

    async def play_tts(self, text: str) -> bool:
        """Play text-to-speech on the speaker."""
        if not self.service:
            await self.connect()

        assert self.service is not None  # For mypy

        try:
            logger.info(f"Playing TTS: {text}")
            result = await self.service.text_to_speech(self.device_id, text)
            logger.info(f"TTS playback initiated: {result}")
            return True
        except Exception as e:
            self._note_playback_error(e)
            logger.error(f"Failed to play TTS: {e}")
            return False

    async def set_volume(self, volume: int) -> bool:
        """Set speaker volume."""
        if not self.service:
            await self.connect()

        assert self.service is not None  # For mypy

        if not 0 <= volume <= 100:
            logger.error(f"Invalid volume level: {volume}")
            return False

        try:
            logger.info(f"Setting volume to: {volume}")
            result = await self.service.player_set_volume(self.device_id, volume)
            logger.info(f"Volume set: {result}")
            return True
        except Exception as e:
            logger.error(f"Failed to set volume: {e}")
            return False
