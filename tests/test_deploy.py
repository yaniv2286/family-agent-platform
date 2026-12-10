import json
import os
import re
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="Exercises the Windows batch entrypoint")
@pytest.mark.parametrize("neural_flag", ["0", "1", None])
def test_deploy_target_keeps_koko_gates_and_skips_unrequested_trading(tmp_path, neural_flag):
    project = tmp_path / "project"
    project.mkdir()
    source = Path(__file__).resolve().parents[1] / "deploy.bat"
    deploy = project / "deploy.bat"
    batch = re.sub(r"(?m)^(\s*)(python|docker|ssh|scp|ping)(?=\s)", r"\1call \2", source.read_text(encoding="utf-8"))
    deploy.write_text(batch, encoding="utf-8")
    (project / ".env").write_text("", encoding="utf-8")
    key = tmp_path / "dummy-key"
    key.write_text("test fixture, not an SSH credential", encoding="utf-8")
    log = tmp_path / "calls.jsonl"
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "with Path(os.environ['DEPLOY_TEST_LOG']).open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "args = ' '.join(sys.argv[2:])\n"
        "if 'hash_tree.py' in args or (sys.argv[1] == 'ssh' and '.deploy_hash' in args):\n"
        "    print('matching-test-hash')\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for command in ("python", "docker", "ssh", "scp", "ping"):
        (bin_dir / f"{command}.cmd").write_text(
            f'@"{sys.executable}" "{driver}" {command} %*\n', encoding="utf-8"
        )
    env = os.environ.copy()
    env.update({
        "PATH": str(bin_dir) + os.pathsep + env["PATH"],
        "DEPLOY_TEST_LOG": str(log), "SSH_KEY_PATH": str(key),
        "DEPLOY_VOLATILITYHUNTER": "0", "TEMP": str(tmp_path),
    })
    if neural_flag is None:
        env.pop("DEPLOY_NEURALTRADER", None)
    else:
        env["DEPLOY_NEURALTRADER"] = neural_flag
    result = subprocess.run(
        [env.get("COMSPEC", "cmd.exe"), "/d", "/c", str(deploy)],
        cwd=project, env=env, input="", capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert any(c[0] == "python" and c[1:3] == ["-m", "pytest"] for c in calls)
    assert any(c[0] == "python" and any(a.endswith("startup_validator.py") for a in c) for c in calls)
    assert any(c[0] == "docker" and "config" in c for c in calls)
    assert any(c[0] == "python" and any(a.endswith("create_deploy_archive.py") for a in c) for c in calls)
    assert any(c[0] == "ssh" and "docker compose up -d --build" in c[-1] for c in calls)
    assert not any("neuraltrader-deploy.tar.gz" in " ".join(c) for c in calls)
    assert not any("-p neuraltrader down" in " ".join(c) for c in calls)
    assert any("hash_tree.py" in " ".join(c) for c in calls) is (neural_flag != "0")
    if neural_flag == "0":
        assert "NeuralTrader deployment explicitly disabled" in result.stdout
        assert not any(".deploy_hash" in " ".join(c) for c in calls)
