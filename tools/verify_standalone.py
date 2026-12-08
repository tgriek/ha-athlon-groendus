#!/usr/bin/env python3
"""
Standalone verifier for Athlon Groendus.

Runs the integration's own api.py (without Home Assistant) against the live
portal: config discovery, the password + emailed-code login, the token refresh
and the AppSync queries.

Usage:
  python tools/verify_standalone.py login   [portal_url] [label]
      Password login. When the portal mails a code, type it at the prompt, or
      write it to the file named by ATHLON_GROENDUS_CODE_FILE (polled for 5 min).
      Saves the refresh token to .refresh_token (gitignored).
  python tools/verify_standalone.py refresh [portal_url] [label]
      Uses only the saved refresh token: must work without a new email.

Env (or .env):
  ATHLON_GROENDUS_EMAIL
  ATHLON_GROENDUS_PASSWORD
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
import time
import types

import aiohttp
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = ROOT / "custom_components" / "athlon_groendus"
TOKEN_FILE = ROOT / ".refresh_token"

# Load api.py and const.py as a package without running its __init__.py,
# which imports Home Assistant.
_pkg = types.ModuleType("athlon_groendus")
_pkg.__path__ = [str(PKG_DIR)]
sys.modules["athlon_groendus"] = _pkg

from athlon_groendus import api  # noqa: E402
from athlon_groendus.const import DEFAULT_LABEL, DEFAULT_PORTAL_URL  # noqa: E402


def _read_code() -> str:
    code_file = os.getenv("ATHLON_GROENDUS_CODE_FILE")
    if not code_file:
        return input("Code from the email: ")
    path = Path(code_file)
    print(f"Waiting for the code in {path} …", flush=True)
    deadline = time.time() + 300
    while time.time() < deadline:
        if path.exists() and path.read_text().strip():
            code = path.read_text().strip()
            path.unlink()
            return code
        time.sleep(1)
    raise SystemExit("No code within 5 minutes")


def _save_token(token: str) -> None:
    TOKEN_FILE.write_text(token)
    TOKEN_FILE.chmod(0o600)


async def main() -> None:
    load_dotenv(ROOT / ".env")
    mode = sys.argv[1] if len(sys.argv) > 1 else "login"
    portal_url = (sys.argv[2] if len(sys.argv) > 2 else DEFAULT_PORTAL_URL).rstrip("/") + "/"
    label = sys.argv[3] if len(sys.argv) > 3 else DEFAULT_LABEL
    email = os.getenv("ATHLON_GROENDUS_EMAIL") or ""
    password = os.getenv("ATHLON_GROENDUS_PASSWORD") or ""

    rotations: list[str] = []

    def on_refresh_token(token: str) -> None:
        rotations.append(token)
        _save_token(token)

    async with aiohttp.ClientSession() as session:
        stored = TOKEN_FILE.read_text().strip() if TOKEN_FILE.exists() else None
        client = api.AthlonGroendusClient(
            session,
            email=email,
            password=password,
            portal_url=portal_url,
            label=label,
            refresh_token=stored if mode == "refresh" else None,
            on_refresh_token=on_refresh_token,
        )
        cfg = await client.async_get_config()
        print(f"Portal: {portal_url} (label={label}) pool={cfg.user_pool_id}")

        if mode == "login":
            if not email or not password:
                raise SystemExit("Missing ATHLON_GROENDUS_EMAIL / ATHLON_GROENDUS_PASSWORD")
            try:
                await client.async_login()
                print("Signed in without a code.")
            except api.AthlonGroendusMfaRequired:
                print("Portal mailed a code.")
                while True:
                    try:
                        await client.async_submit_mfa_code(_read_code())
                        break
                    except api.AthlonGroendusInvalidCode:
                        print("Wrong code, try again.")
            print(f"Got refresh token: {bool(client.refresh_token)}")

            print("Refreshing once to check that it needs no code …")
            before = client.refresh_token
            await client.async_refresh()
            rotated = client.refresh_token != before
            print(f"Refresh OK (refresh token rotated: {rotated})")
        elif mode == "refresh":
            await client.async_refresh()
            print(f"Refresh OK (refresh token rotated: {bool(rotations)})")
        else:
            raise SystemExit(f"Unknown mode {mode}")

        driver = await client.get_driver_and_chargepoints()
        cps = driver.get("chargepoints") or []
        print(f"Driver ok, chargepoints: {[cp.get('chargepointId') for cp in cps]}")
        txs = await client.list_transactions(page=1, size=5)
        items = txs.get("items") or []
        print(f"Transactions: totalCount={txs.get('totalCount')}, newest={items[0].get('startDateTime') if items else None}")
        print("OK.")


if __name__ == "__main__":
    asyncio.run(main())
