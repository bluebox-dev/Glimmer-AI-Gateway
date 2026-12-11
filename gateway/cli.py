"""Admin CLI: python -m gateway.cli set-admin-password [USER] | reset-2fa USER | create-key NAME | check-config [FILE] | policy-test [FILE]"""
import os
import secrets
import sys

from . import config as config_mod
from .store import Store

PATH = os.environ.get("GATEWAY_CONFIG", str(__import__("pathlib").Path(__file__).resolve().parents[1] / "config.yaml"))
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "check-config":
    path = sys.argv[2] if len(sys.argv) > 2 else PATH
    try:
        errs = config_mod.validate(config_mod.load(path))
    except Exception as e:  # noqa: BLE001
        errs = [str(e)]
    if errs:
        sys.exit("config ไม่ถูกต้อง:\n  - " + "\n  - ".join(errs))
    print(f"{path}: OK")
    sys.exit(0)
if cmd == "policy-test":
    from .policy import Policies
    cfg0 = config_mod.load(PATH)
    pol = Policies(sys.argv[2] if len(sys.argv) > 2 else cfg0.get("policy_file") or os.path.join(os.path.dirname(os.path.abspath(PATH)), "policies.yaml"),
                   cfg0.get("timezone", "Asia/Bangkok"))
    if pol.error:
        sys.exit("policy ไม่ถูกต้อง: " + pol.error)
    bad = 0
    for name, ok, detail in pol.run_tests():
        print(("ok   " if ok else "FAIL ") + name + (f"  - {detail}" if detail else ""))
        bad += not ok
    print(f"{len(pol.rules)} rules, {len(pol.tests)} tests, {bad} failed")
    sys.exit(1 if bad else 0)
cfg = config_mod.load(PATH)
store = Store(cfg["database"])
if cmd == "set-admin-password":  # set-admin-password [USER] [PASSWORD]: creates the administrator if missing
    user = sys.argv[2] if len(sys.argv) > 2 else "admin"
    pw = sys.argv[3] if len(sys.argv) > 3 else secrets.token_urlsafe(15)
    store.set_admin_password(pw, user)
    store.audit_add("cli", None, "admin_password", user, "from the command line")
    print(pw)
elif cmd == "reset-2fa" and len(sys.argv) > 2:  # lost phone and no recovery codes: the account scans a new QR at its next sign-in
    store.x("UPDATE admins SET totp=NULL WHERE username=?", (sys.argv[2],))
    store.x("DELETE FROM sessions WHERE user=?", (sys.argv[2],))
    store.audit_add("cli", None, "admin_reset_2fa", sys.argv[2], "from the command line")
    print(f"{sys.argv[2]}: the authenticator will be set up again at the next sign-in")
elif cmd == "create-key" and len(sys.argv) > 2:
    print(store.create_key(sys.argv[2])[1])
else:
    sys.exit(__doc__)
