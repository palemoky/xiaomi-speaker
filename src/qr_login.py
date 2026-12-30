"""One-time Xiaomi login by QR code.

Run inside the container:

    python -m src.qr_login

It asks Xiaomi for a login QR code, waits until it is confirmed in the Mi Home
app, and stores the passToken Xiaomi issues. That token belongs to this
machine's deviceId, unlike one copied from a browser, which Xiaomi revokes when
it shows up on another device.

It then tells the running service to log in with the new credentials and
prints whether that worked.
"""

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import qrcode
import qrcode.constants
from aiohttp import ClientError, ClientSession, ClientTimeout

from src.config import settings
from src.services.speaker import USER_AGENT, CredentialStore

SID = "micoapi"
LOGIN_URL = "https://account.xiaomi.com/longPolling/loginUrl"
JSON_PREFIX = "&&&START&&&"


def _parse(text: str) -> dict[str, Any]:
    data = json.loads(text.replace(JSON_PREFIX, "", 1))
    return data if isinstance(data, dict) else {}


def credential_store() -> CredentialStore:
    token_path = Path(settings.mi_token_path)
    return CredentialStore(
        token_path.with_name(f"{token_path.name}.credentials"),
        user_id=settings.mi_user_id,
        pass_token=settings.mi_pass_token,
    )


async def request_qr(session: ClientSession, device_id: str) -> dict[str, Any]:
    """Ask Xiaomi for a login QR code and its long-polling URL."""
    params = {
        "_qrsize": "480",
        "qs": f"%3Fsid%3D{SID}%26_json%3Dtrue",
        "callback": "https://api2.mina.mi.com/sts",
        "_hasLogo": "false",
        "sid": SID,
        "serviceParam": "",
        "_locale": "zh_CN",
        "_dc": str(int(time.time() * 1000)),
    }
    cookies = {"sdkVersion": "3.9", "deviceId": device_id}
    async with session.get(LOGIN_URL, params=params, cookies=cookies) as r:
        data = _parse(await r.text())
    if not (data.get("qr") and data.get("lp")):
        raise RuntimeError(f"Xiaomi did not return a QR code (fields: {sorted(data)})")
    return data


async def wait_for_scan(session: ClientSession, poll_url: str, timeout: float) -> dict[str, Any]:
    """Wait on Xiaomi's long poll until the QR code is confirmed or expires.

    The poll is sent once and held open. Xiaomi answers a reconnect to the same
    poll with HTTP 403, so a dropped wait cannot be resumed: ask for a new code.
    """
    try:
        async with session.get(poll_url, timeout=ClientTimeout(total=timeout + 10)) as r:
            status, text = r.status, await r.text()
    except TimeoutError:
        raise RuntimeError("The QR code expired before it was confirmed") from None
    if status != 200:
        raise RuntimeError(f"Xiaomi ended the wait with HTTP {status}; run the command again")

    data = _parse(text)
    if not (data.get("passToken") and data.get("userId")):
        raise RuntimeError(
            f"QR login not confirmed: code={data.get('code')} desc={data.get('desc')} "
            f"(fields: {sorted(data)})"
        )
    return data


async def notify_service(session: ClientSession) -> str:
    """Have the running service log in with the stored credentials; describe the result.

    The service is a separate process and does not watch the credential store.
    """
    host = settings.server_host
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    url = f"http://{host}:{settings.server_port}/login/check"
    headers = {"Speaker-API-Secret": settings.api_secret} if settings.api_secret else {}
    try:
        async with session.post(url, headers=headers, timeout=ClientTimeout(total=30)) as r:
            status = r.status
    except (ClientError, TimeoutError):
        return (
            f"The service did not answer at {url}. "
            "It will log in with the new credentials when it starts or at its next login."
        )
    if status == 200:
        return "The running service is logged in to Xiaomi again."
    return f"The running service could not log in (HTTP {status}); check its logs."


def print_qr(login_url: str) -> None:
    """Draw the login URL as a QR code in the terminal."""
    # A one-module quiet zone keeps the code as small as a terminal allows.
    code = qrcode.QRCode(border=1, error_correction=qrcode.constants.ERROR_CORRECT_L)
    code.add_data(login_url)
    code.make(fit=True)
    code.print_ascii(invert=True)


async def main() -> int:
    store = credential_store()
    device_id = store.load()["deviceId"]

    async with ClientSession(headers={"User-Agent": USER_AGENT}) as session:
        qr = await request_qr(session, device_id)
        timeout = float(qr.get("timeout") or 300)
        print("Scan this QR code with the Mi Home app and confirm the login:", flush=True)
        if qr.get("loginUrl"):
            print_qr(str(qr["loginUrl"]))
        print(f"If it does not scan, open this image instead: {qr['qr']}", flush=True)
        print(f"Waiting up to {int(timeout)}s for confirmation...", flush=True)
        result = await wait_for_scan(session, str(qr["lp"]), timeout)

    store.replace(str(result["userId"]), str(result["passToken"]))
    print(f"Logged in. Credentials stored in {store.path}", flush=True)
    async with ClientSession() as session:
        print(await notify_service(session), flush=True)
    return 0


def run() -> int:
    """Entry point: turn expected failures into a short message and an exit code."""
    try:
        return asyncio.run(main())
    except KeyboardInterrupt:
        print("\nCancelled. Stored credentials were not changed.", file=sys.stderr)
        return 130
    except RuntimeError as e:
        print(f"QR login failed: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())
