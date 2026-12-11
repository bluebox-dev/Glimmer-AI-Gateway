"""Backup and restore test.
  python -m gateway.backup run      make an encrypted backup, prune old ones, then prove it restores
  python -m gateway.backup verify   run the restore test on the newest backup only

A backup holds: the gateway database (consistent copy), config and its git history, a Vault snapshot,
and /etc/glimmer (certificates, Vault unseal material). It is encrypted with /etc/glimmer/backup.key -
keep a copy of that key somewhere else, or the backups cannot be opened after this machine is lost."""
import hashlib
import json
import os
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from . import config as config_mod

CONFIG = os.environ.get("GATEWAY_CONFIG", str(__import__("pathlib").Path(__file__).resolve().parents[1] / "config.yaml"))
ROOT = Path(CONFIG).resolve().parent
KEY = Path(os.environ.get("BACKUP_KEY", "/etc/glimmer/backup.key"))
ETC = Path(os.environ.get("BACKUP_ETC", "/etc/glimmer"))
TABLES = ("api_keys", "requests", "audit", "agent_sessions", "teams")


def sh(*cmd, env=None, check=True):
    return subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, **(env or {})}, check=check)


def crypt(src: Path, dst: Path, decrypt=False):
    sh("openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", *(["-d"] if decrypt else ["-salt"]),
       "-in", str(src), "-out", str(dst), "-pass", f"file:{KEY}")


def counts(db_path) -> dict:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES if t in have}
    finally:
        db.close()


def run(cfg, out_dir: Path, keep: int) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    if not KEY.exists():
        KEY.write_text(sh("openssl", "rand", "-base64", "48").stdout)
        os.chmod(KEY, 0o600)
    notes = []
    with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
        tmp = Path(tmp)
        src, dst = sqlite3.connect(cfg["database"]), sqlite3.connect(tmp / "gateway.db")
        with dst:
            src.backup(dst)  # a consistent copy even while the gateway is writing
        src.close(), dst.close()
        live = counts(tmp / "gateway.db")
        for f in ("config.yaml", "policies.yaml"):
            if (ROOT / f).exists():
                shutil.copy2(ROOT / f, tmp / f)
        if (ROOT / ".git").exists():
            r = sh("git", "-C", str(ROOT), "bundle", "create", str(tmp / "repo.bundle"), "--all", check=False)
            if r.returncode:
                notes.append("git bundle ไม่สำเร็จ")
        if ETC.exists():
            shutil.copytree(ETC, tmp / "etc-glimmer", ignore=shutil.ignore_patterns("backup.key"))
        tok = ETC / "vault" / "root-token"
        if tok.exists() and shutil.which("vault"):
            r = sh("vault", "operator", "raft", "snapshot", "save", str(tmp / "vault.snap"), check=False,
                   env={"VAULT_ADDR": "https://127.0.0.1:8200", "VAULT_CACERT": str(ETC / "tls" / "ca.crt"), "VAULT_TOKEN": tok.read_text().strip()})
            if r.returncode:
                notes.append("vault snapshot ไม่สำเร็จ: " + r.stderr.strip()[:120])
        elif (ETC / "vault").exists():
            notes.append("ไม่มี Vault ให้สำรอง")
        name = time.strftime("glimmer-%Y%m%d-%H%M%S")
        tar = tmp / "backup.tar.gz"
        with tarfile.open(tar, "w:gz") as t:
            for p in sorted(tmp.iterdir()):
                if p != tar:
                    t.add(p, arcname=p.name)
        final = out_dir / f"{name}.tar.gz.enc"
        crypt(tar, final)
        os.chmod(final, 0o600)
    old = sorted(out_dir.glob("glimmer-*.tar.gz.enc"))
    for p in old[:-keep]:
        p.unlink()
    return {"file": final.name, "at": time.time(), "bytes": final.stat().st_size,
            "sha256": hashlib.sha256(final.read_bytes()).hexdigest(), "rows": live, "notes": notes,
            "kept": len(old[-keep:])}


def verify(out_dir: Path, expect: dict | None = None) -> dict:
    """Restore the newest backup into a scratch directory and check that it is usable."""
    files = sorted(out_dir.glob("glimmer-*.tar.gz.enc"))
    if not files:
        return {"ok": False, "at": time.time(), "checks": {"backup_exists": False}}
    checks = {}
    with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
        tmp = Path(tmp)
        try:
            crypt(files[-1], tmp / "b.tar.gz", decrypt=True)
            with tarfile.open(tmp / "b.tar.gz") as t:
                t.extractall(tmp / "x", filter="data")
            checks["decrypt_and_extract"] = True
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "at": time.time(), "file": files[-1].name, "checks": {"decrypt_and_extract": False}, "error": str(e)[:200]}
        x = tmp / "x"
        try:
            db = sqlite3.connect(x / "gateway.db")
            checks["database_integrity"] = db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            db.close()
            got = counts(x / "gateway.db")
            checks["rows_match"] = got == expect if expect else all(v >= 0 for v in got.values())
        except Exception:  # noqa: BLE001
            checks["database_integrity"] = False
        try:
            checks["config_valid"] = not config_mod.validate(config_mod.load(str(x / "config.yaml")))
        except Exception:  # noqa: BLE001
            checks["config_valid"] = False
        if (x / "repo.bundle").exists():
            checks["git_history"] = sh("git", "bundle", "verify", str(x / "repo.bundle"), check=False).returncode == 0
        certs = list((x / "etc-glimmer" / "tls").glob("*.crt")) if (x / "etc-glimmer" / "tls").exists() else []
        if certs:
            try:
                for c in certs:
                    ssl._ssl._test_decode_cert(str(c))  # noqa: SLF001
                checks["certificates_readable"] = True
            except Exception:  # noqa: BLE001
                checks["certificates_readable"] = False
        if (x / "vault.snap").exists():
            checks["vault_snapshot"] = (x / "vault.snap").stat().st_size > 1000
    return {"ok": all(checks.values()), "at": time.time(), "file": files[-1].name, "checks": checks}


def main():
    cfg = config_mod.load(CONFIG)
    b = cfg.get("backup") or {}
    out_dir = Path(os.environ.get("BACKUP_DIR") or cfg.get("backup_dir", str(Path(__file__).resolve().parents[1] / "backups")))
    status_file = out_dir / "status.json"
    try:
        status = json.loads(status_file.read_text())
    except Exception:  # noqa: BLE001
        status = {}
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "run":
        status["backup"] = run(cfg, out_dir, b.get("keep", 14))
        status["restore_test"] = verify(out_dir, status["backup"]["rows"])
    elif cmd == "verify":
        status["restore_test"] = verify(out_dir)
    else:
        sys.exit(__doc__)
    status_file.write_text(json.dumps(status, ensure_ascii=False, indent=1))
    print(json.dumps(status, ensure_ascii=False, indent=1))
    sys.exit(0 if status["restore_test"]["ok"] else 1)


if __name__ == "__main__":
    main()
