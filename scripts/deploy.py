#!/usr/bin/env python3
"""Deploy the tested, clean origin/main commit to /opt/argus with rollback.

The SQLite database remains in ~/.argus, outside the installed code tree.
"""
import argparse
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path


REPO = "https://github.com/al-munazzim/argus.git"


def run(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()


def promote(stage, target, restart, health):
    """Swap code trees, retaining the previous one; restore it on failed health."""
    stage, target = Path(stage), Path(target)
    backup = target.with_name(target.name + ".previous")
    if backup.exists():
        raise FileExistsError(f"Previous backup exists: {backup}; inspect it before deploying again")
    had_previous = target.exists()
    stage.chmod(0o755)  # mkdtemp creates 0700, but the service runs as a non-root user.
    if had_previous:
        target.rename(backup)
    try:
        stage.rename(target)
        restart()
        health()
    except Exception:
        if target.exists():
            target.rename(stage)
        if had_previous:
            backup.rename(target)
        try:
            restart()
        except Exception as exc:
            print(f"Rollback restart failed; manual intervention required: {exc}")
        raise
    return backup if had_previous else None


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    p.add_argument("--target", type=Path, default=Path("/opt/argus"))
    p.add_argument("--service", default="argus-dashboard.service")
    args = p.parse_args()
    source, target = args.source.resolve(), args.target.absolute()
    if not source.is_dir() or target.is_symlink():
        p.error("Source must be a checkout and target must not be a symlink")
    if run("git", "remote", "get-url", "origin", cwd=source) != REPO:
        p.error("Source origin is not the expected Argus repository")
    run("git", "fetch", "origin", "main", cwd=source)
    revision = run("git", "rev-parse", "HEAD", cwd=source)
    if revision != run("git", "rev-parse", "origin/main", cwd=source):
        p.error("Checkout is not the current origin/main HEAD")
    if run("git", "status", "--porcelain", cwd=source):
        p.error("Checkout is dirty; deploy only a clean committed release")
    if target.with_name(target.name + ".previous").exists():
        p.error("Previous backup exists; inspect and remove it before another deployment")
    stage = Path(tempfile.mkdtemp(prefix="argus-stage-", dir=target.parent))
    try:
        archive = subprocess.Popen(["git", "archive", "HEAD"], cwd=source, stdout=subprocess.PIPE)
        assert archive.stdout is not None
        subprocess.run(["tar", "-x", "-C", str(stage)], stdin=archive.stdout, check=True)
        archive.stdout.close()
        if archive.wait() != 0:
            raise RuntimeError("git archive failed")
        run("python3", "-m", "unittest", "discover", "-s", "tests", "-v", cwd=stage)
        # A release that serves private GitHub data must pass the loopback test.
        (stage / ".deploy-commit").write_text(revision + "\n")
        def restart():
            cmd = ["systemctl", "restart", args.service]
            run(*(cmd if os.geteuid() == 0 else ["sudo", "-n", *cmd]))
        def health():
            service_user = run("systemctl", "show", "-p", "User", "--value", args.service)
            status_cmd = [str(target / "bin" / "argus"), "status"]
            if os.geteuid() == 0 and service_user and service_user != "root":
                status_cmd = ["runuser", "-u", service_user, "--", *status_cmd]
            run(*status_cmd)
            for _ in range(10):
                try:
                    with urllib.request.urlopen("http://127.0.0.1:8100/", timeout=2) as response:
                        if response.status == 200:
                            return
                except Exception:
                    time.sleep(1)
            raise RuntimeError("Argus dashboard did not become healthy on localhost:8100")
        backup = promote(stage, target, restart, health)
        print(f"Deployed {revision} to {target}; previous tree: {backup}")
    finally:
        if stage.exists():
            shutil.rmtree(stage)


if __name__ == "__main__":
    main()
