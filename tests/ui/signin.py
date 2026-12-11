"""Sign in to the console the way an administrator does: user name, password, then a fresh authenticator code.
Needs GW_ADMIN_USER, GW_ADMIN_PW and GW_ADMIN_TOTP (the account's authenticator secret) in the environment."""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from gateway import totp  # noqa: E402

STEP_FILE = Path(os.environ.get("GW_TOTP_STEP_FILE", "/tmp/gw-ui-totp-step"))


def fresh_code() -> str:
    """A code works once, so wait for a 30-second step no earlier sign-in of this account has used."""
    last = int(STEP_FILE.read_text() or 0) if STEP_FILE.exists() else 0
    while int(time.time() // 30) <= last:
        time.sleep(0.5)
    step = int(time.time() // 30)
    STEP_FILE.write_text(str(step))
    return totp.code_at(os.environ["GW_ADMIN_TOTP"], step)


def sign_in(page, ready="#ovStats .tile"):
    page.wait_for_selector("#pw")
    page.fill("#un", os.environ["GW_ADMIN_USER"])
    page.fill("#pw", os.environ["GW_ADMIN_PW"])
    page.click("#pwBtn")
    page.wait_for_selector("#otp")  # the second step appears only after the password is right
    page.fill("#otp", fresh_code())  # the sixth digit sends the form
    if ready:
        page.wait_for_selector(ready)
