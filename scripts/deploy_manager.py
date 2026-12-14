"""Deploy manager - dispatches each stack's self-contained deploy recipe.

Every unit in scripts/deploy/units.py owns its gates, packaging, upload and
remote commands. The manager runs ONE unit (or each one independently via
--unit all) and never touches a sibling's repo, archive, or compose project.
This is the fix for the cross-deploy incident where a Koko deploy rebuilt
and restarted NeuralTrader with uncommitted local changes.

Usage:
  python scripts/deploy_manager.py --list
  python scripts/deploy_manager.py --unit koko                (default)
  python scripts/deploy_manager.py --unit neuraltrader
  python scripts/deploy_manager.py --unit volatilityhunter
  python scripts/deploy_manager.py --unit all                 (each, isolated)
  python scripts/deploy_manager.py --unit koko --dry-run      (plan only)
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts.deploy.units import SCRIPTS, DeployUnit, build_units

SERVER = "root@207.154.218.23"
HEALTH_WAIT_SECONDS = 20


def _log(msg: str) -> None:
    print(f"[deploy:{msg}]", flush=True)


def _fail(msg: str) -> None:
    print(f"[deploy:ERROR] {msg}", flush=True)
    raise SystemExit(1)


def _run(argv, cwd, dry_run, log_prefix="local"):
    printable = " ".join(shlex.quote(str(a)) for a in argv)
    _log(f"{log_prefix}] $ {printable}")
    if dry_run:
        return
    rc = subprocess.call([str(a) for a in argv], cwd=str(cwd))
    if rc != 0:
        _fail(f"command failed (rc={rc}): {printable}")


def _ssh_opts() -> list[str]:
    key = os.environ.get("SSH_KEY_PATH")
    if not key:
        for candidate in (Path.home() / ".ssh/id_new_deploy",
                          Path.home() / ".ssh/id_ed25519"):
            if candidate.exists():
                key = str(candidate)
                break
        else:
            key = str(Path.home() / ".ssh/id_new_deploy")
    return ["-o", "IdentitiesOnly=yes", "-i", key]


def _remote(cmd: str, dry_run: bool, log_prefix="remote") -> None:
    _run(["ssh", *_ssh_opts(), SERVER, cmd], REPO_ROOT, dry_run, log_prefix)


def _scp(local: Path, remote_path: str, dry_run: bool) -> None:
    _run(["scp", *_ssh_opts(), str(local), f"{SERVER}:{remote_path}"],
         REPO_ROOT, dry_run, "upload")


def _remote_capture(cmd: str, dry_run: bool) -> str:
    if dry_run:
        return ""
    out = subprocess.run(
        ["ssh", *_ssh_opts(), SERVER, cmd],
        capture_output=True, text=True, timeout=120)
    return (out.stdout or "").strip()


def _env_enabled(flag: str) -> bool:
    return os.environ.get(flag, "1") != "0"


def _tree_hash(repo: Path) -> str:
    out = subprocess.run(
        [sys.executable, str(SCRIPTS / "hash_tree.py"), str(repo),
         ".git", "data", "logs", "reports", "__pycache__",
         ".pytest_cache", "venv", ".venv"],
        capture_output=True, text=True, cwd=str(REPO_ROOT))
    return out.stdout.strip()


def deploy_unit(unit: DeployUnit, dry_run: bool) -> bool:
    """Run one unit's full deploy. Returns False when skipped (hash match)."""
    _log(f"=== {unit.unit_id}: {unit.title} ===")

    if unit.hash_skip:
        local_hash = _tree_hash(unit.repo)
        remote_hash = _remote_capture(
            f"cat {unit.remote_dir}/.deploy_hash 2>/dev/null", dry_run)
        if local_hash and local_hash == remote_hash:
            _log(f"{unit.unit_id}: unchanged since last deploy - skipping")
            return False

    if not unit.repo.exists():
        _fail(f"{unit.unit_id} repo not found at {unit.repo}")
    if unit.env_required and not (unit.repo / ".env").exists():
        _fail(f"{unit.unit_id} .env missing at {unit.repo}")

    # Local gates
    for step in unit.gates:
        if step.env_flag and not _env_enabled(step.env_flag):
            _log(f"{step.env_flag}=0 - skipping gate {step.argv[:3]}")
            continue
        _run(list(step.argv), step.cwd or unit.repo, dry_run)

    # Metadata + package
    if unit.unit_id == "koko":
        build_info = unit.repo / "build_info.json"
        _log("writing deployment metadata")
        if not dry_run:
            build_info.write_text(json.dumps(
                {"deployed_at": datetime.now(timezone.utc).isoformat()}),
                encoding="utf-8")
    archive = Path(tempfile.gettempdir()) / f"{unit.unit_id}-deploy.tar.gz"
    _run([sys.executable, str(SCRIPTS / "create_deploy_archive.py"),
          str(unit.repo), str(archive),
          *[x for e in unit.package_excludes for x in ("--exclude", e)]],
         unit.repo, dry_run)

    # Uploads
    _remote(f"mkdir -p {unit.remote_dir}", dry_run)
    _scp(archive, f"/root/{unit.unit_id}-deploy.tar.gz", dry_run)
    if unit.env_required:
        _scp(unit.repo / ".env", f"{unit.remote_dir}/.env", dry_run)

    # Optional data seed (first deploy only)
    if unit.data_seed_check:
        check = _remote_capture(f"test -f {unit.data_seed_check} && echo yes",
                                dry_run)
        if check != "yes":
            seed_src = unit.repo / unit.data_seed_local_dir
            if seed_src.exists():
                seed_arc = Path(tempfile.gettempdir()) / f"{unit.unit_id}-data.tar.gz"
                _log(f"{unit.unit_id}: no remote data - seeding {unit.data_seed_local_dir}")
                _run(["C:/Windows/System32/tar.exe", "-czf", str(seed_arc),
                      "-C", str(unit.repo), unit.data_seed_local_dir.replace("/", "\\")],
                     unit.repo, dry_run)
                _scp(seed_arc, f"/root/{unit.unit_id}-data.tar.gz", dry_run)
                _remote(f"mkdir -p {unit.remote_dir} && cd {unit.remote_dir} && "
                        f"tar -xzf /root/{unit.unit_id}-data.tar.gz && "
                        f"rm -f /root/{unit.unit_id}-data.tar.gz", dry_run)
            else:
                _log(f"{unit.unit_id}: {unit.data_seed_local_dir} not found locally, skipping seed")

    # Remote deploy - quoted shell, fully inside unit.remote_dir
    remote_arc = f"/root/{unit.unit_id}-deploy.tar.gz"
    parts = [
        "set -e",
        f"gzip -t {remote_arc}",
        "docker network inspect family-agents-net >/dev/null 2>&1 || "
        "docker network create family-agents-net",
        f"cd {unit.remote_dir}",
    ]
    if unit.remote_cleanup:
        parts.append(f"rm -rf {unit.remote_cleanup}")
    parts.append(f"tar -xzf {remote_arc} && rm -f {remote_arc}")
    parts.extend(unit.remote_after)
    compose = f"docker compose -f docker-compose.yml -p {unit.compose_project}"
    if unit.remote_down_first:
        parts.append(f"{compose} down")
    parts.append(f"{compose} up -d --build")
    parts.append(f"{compose} ps")
    _remote(" && ".join(parts), dry_run)

    if unit.hash_skip:
        _remote(f"echo {_tree_hash(unit.repo)} > {unit.remote_dir}/.deploy_hash",
                dry_run)

    # Post-deploy smoke
    _log("waiting for services to start")
    if not dry_run:
        time.sleep(HEALTH_WAIT_SECONDS)
    for url in unit.smoke_urls:
        _remote(f"curl -fsS --max-time 10 {url}", dry_run, "smoke")
    _remote(f"docker compose -p {unit.compose_project} ps", dry_run, "smoke")
    _log(f"{unit.unit_id}: deploy complete")
    return True


def main() -> int:
    units = build_units()
    parser = argparse.ArgumentParser(description="Per-unit deploy manager")
    parser.add_argument("--unit", choices=[*units, "all"], default="koko")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan without executing anything")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()

    if args.list:
        for u in units.values():
            print(f"{u.unit_id}: {u.title} ({u.repo} -> {u.remote_dir})")
        return 0

    _log(f"using SSH options {_ssh_opts()}")
    _remote("echo ok", args.dry_run, "ssh-check")

    selected = list(units.values()) if args.unit == "all" else [units[args.unit]]
    results = {}
    for unit in selected:
        results[unit.unit_id] = deploy_unit(unit, args.dry_run)

    skipped = [u for u, ran in results.items() if not ran]
    deployed = [u for u, ran in results.items() if ran]
    _log(f"done. deployed={deployed or 'none'} skipped={skipped or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
