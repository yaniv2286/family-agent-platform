"""Declarative deploy units - each stack deploys itself, never a sibling.

A DeployUnit is a self-contained recipe: local gate checks, packaging,
uploads, remote deploy commands, and post-deploy smoke checks. The deploy
manager (scripts/deploy_manager.py) picks one unit and runs only its steps -
no unit can touch another unit's repo, archive, compose project, or remote
directory.

Adding a new deployable stack = adding one DeployUnit entry here.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"


@dataclass(frozen=True)
class LocalStep:
    """A local command: argv list run from `cwd` (default REPO_ROOT)."""
    argv: tuple
    cwd: Optional[Path] = None
    env_flag: Optional[str] = None  # run only when this env var is not "0"


@dataclass(frozen=True)
class DeployUnit:
    """One independently deployable stack."""
    unit_id: str
    title: str
    repo: Path
    remote_dir: str                      # e.g. /root/koko
    compose_project: str                 # docker compose -p name
    env_required: bool = True
    gates: tuple = ()                    # tuple[LocalStep] run before packaging
    package_excludes: tuple = ()
    extra_uploads: tuple = ()            # extra (local_path, remote_path) pairs
    remote_prepare: tuple = ()           # remote shell snippets before extract
    remote_cleanup: str = ""             # rm -rf list run inside remote_dir
    remote_after: tuple = ()             # remote shell snippets after compose up
    remote_down_first: bool = False      # compose down before up (fresh recreate)
    smoke_urls: tuple = ()               # URLs curled from the VPS after deploy
    data_seed_check: str = ""            # remote file tested before seeding data
    data_seed_local_dir: str = ""        # local dir shipped when the check fails
    hash_skip: bool = False              # skip whole unit when tree hash matches


def build_units() -> dict[str, DeployUnit]:
    """All deployable stacks. 'koko' is the default deploy unit."""
    koko = DeployUnit(
        unit_id="koko",
        title="Family Agent Platform (Koko)",
        repo=REPO_ROOT,
        remote_dir="/root/koko",
        compose_project="koko",
        gates=(
            LocalStep(("python", "-m", "pytest", "tests", "-q",
                       "--ignore=tests/test_live_llm.py")),
            LocalStep(("python", str(SCRIPTS / "qa_manager.py"),
                       "--agent", "all", "--mode", "mock"),
                      env_flag="DEPLOY_QA_MOCK"),
            LocalStep(("python", str(SCRIPTS / "startup_validator.py"))),
            LocalStep(("docker", "compose", "-f", "docker-compose.yml", "config")),
        ),
        package_excludes=(".git", "data", "__pycache__", ".pytest_cache", "logs",
                          "venv", ".venv", "*.db", "*.sqlite3", ".env",
                          "cert.pem", "key.pem"),
        remote_cleanup="venv .venv __pycache__ .pytest_cache logs",
        remote_after=(
            # One-time data-dir migration from the legacy /root/data layout.
            'if [ -d /root/data/koko ] && [ ! -d /root/koko/data/koko ]; then '
            'mkdir -p /root/koko/data && mv /root/data/koko /root/koko/data/koko; fi',
        ),
        smoke_urls=("https://lugassy-agents.duckdns.org/api/health",),
    )

    neuraltrader = DeployUnit(
        unit_id="neuraltrader",
        title="NeuralTrader trading stack",
        repo=Path(os.environ.get("NEURALTRADER_REPO", r"D:\GitHub\NeuralTrader")),
        remote_dir="/root/neuraltrader",
        compose_project="neuraltrader",
        hash_skip=True,
        gates=(
            LocalStep(("python", "-m", "py_compile",
                       "main_orchestrator_ist.py", "scripts/run_full_backtest.py",
                       "scripts/run_simulation.py", "core/utils/notifier.py",
                       "core/utils/telegram_notifier.py")),
            LocalStep(("python", "scripts/startup_validator.py")),
            LocalStep(("docker", "compose", "-f", "docker-compose.yml", "config")),
        ),
        package_excludes=(".git", "data", "logs", "reports", "__pycache__",
                          ".pytest_cache", "venv", ".venv", "*.db", "*.sqlite3",
                          ".env", ".env.*"),
        remote_cleanup="core scripts models docs temp *.py *.toml *.txt *.sh *.yml *.md",
        remote_down_first=True,
        data_seed_check="/root/neuraltrader/data/raw/AAPL.parquet",
        data_seed_local_dir="data/raw",
    )

    volatilityhunter = DeployUnit(
        unit_id="volatilityhunter",
        title="VolatilityHunter monitoring stack",
        repo=Path(os.environ.get("VOLATILITYHUNTER_REPO",
                                 r"D:\GitHub\VolatilityHunter")),
        remote_dir="/root/volatilityhunter",
        compose_project="volatilityhunter",
        gates=(
            LocalStep(("python", "-m", "py_compile",
                       "scripts/daily_trading_loop.py", "scripts/update_data.py",
                       "scripts/functional_health_check.py",
                       "scripts/live_reconciliation.py",
                       "src/brokerage_interface.py", "src/email_notifier.py",
                       "src/telegram_notifier.py", "src/strategy_engine.py")),
            LocalStep(("python", "scripts/startup_validator.py")),
            LocalStep(("docker", "compose", "-f", "docker-compose.yml", "config")),
        ),
        package_excludes=(".git", "data", "logs", "reports", "archive",
                          "__pycache__", ".pytest_cache", "venv", ".venv",
                          "*.db", "*.sqlite3", ".env", ".env.*"),
        remote_cleanup="src scripts config *.py *.toml *.txt *.sh *.yml *.md",
        remote_down_first=True,
        data_seed_check="/root/volatilityhunter/data/portfolio.json",
        data_seed_local_dir="data/raw",
    )

    return {
        "koko": koko,
        "neuraltrader": neuraltrader,
        "volatilityhunter": volatilityhunter,
    }
