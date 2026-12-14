"""Deploy-manager tests: each unit deploys itself; koko is the safe default."""
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MANAGER = REPO / "scripts" / "deploy_manager.py"


def _run_plan(*argv, env_extra=None):
    import os
    env = os.environ.copy()
    env.update(env_extra or {})
    result = subprocess.run(
        [sys.executable, str(MANAGER), *argv, "--dry-run"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    return result


def test_default_deploys_koko_only_never_trading():
    """Regression: a bare `deploy.bat` must not rebuild/restart NeuralTrader.
    The 2026-12 incident: NT went to prod with uncommitted local changes."""
    result = _run_plan()
    assert result.returncode == 0, result.stdout + result.stderr
    out = result.stdout
    assert "koko" in out
    # No NeuralTrader archive, repo path, compose project, or remote dir.
    assert "neuraltrader-deploy.tar.gz" not in out
    assert "volatilityhunter-deploy.tar.gz" not in out
    assert "-p neuraltrader" not in out
    assert "D:\\GitHub\\NeuralTrader" not in out


def test_koko_gates_all_present_in_plan():
    result = _run_plan("--unit", "koko")
    out = result.stdout
    assert "pytest" in out
    assert "qa_manager.py" in out and "--agent" in out and "mock" in out
    assert "startup_validator.py" in out
    assert "compose" in out and "config" in out
    assert "create_deploy_archive.py" in out
    assert "/root/koko/.env" in out
    assert "docker compose" in out and "up -d --build" in out


def test_qa_gate_skippable_via_env():
    result = _run_plan("--unit", "koko", env_extra={"DEPLOY_QA_MOCK": "0"})
    assert result.returncode == 0
    assert "qa_manager.py --agent" not in result.stdout


def test_each_unit_deploys_itself():
    result = _run_plan("--unit", "all")
    out = result.stdout
    assert result.returncode == 0
    for unit in ("koko", "neuraltrader", "volatilityhunter"):
        assert f"=== {unit}" in out
        assert f"/root/{unit}/.env" in out
        assert f"{unit}-deploy.tar.gz" in out
        assert f"-p {unit}" in out


def test_neuraltrader_unit_has_hash_skip_and_down_first():
    from scripts.deploy.units import build_units
    units = build_units()
    assert units["neuraltrader"].hash_skip is True
    assert units["neuraltrader"].remote_down_first is True
    assert units["koko"].hash_skip is False
    # Koko keeps its gates; trading units never run the koko pytest gate.
    nt_gates = " ".join(" ".join(s.argv) for s in units["neuraltrader"].gates)
    assert "pytest" not in nt_gates
    assert "qa_manager" not in nt_gates


def test_list_shows_all_units():
    result = _run_plan("--list")
    assert result.returncode == 0
    for unit in ("koko", "neuraltrader", "volatilityhunter"):
        assert unit in result.stdout
