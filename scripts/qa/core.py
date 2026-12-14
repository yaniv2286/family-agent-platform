"""Reusable QA worker primitives.

Every worker implements the same interface. A CompositeQAWorker is itself a
worker, so a QA manager can delegate to a worker that manages other workers.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except Exception:
    pass

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class QARunOptions:
    mode: str = "mock"
    timeout_seconds: int = 900
    verbose: bool = False
    extra_env: Mapping[str, str] = field(default_factory=dict)


@dataclass
class QAWorkerResult:
    worker_id: str
    title: str
    command: str = ""
    returncode: Optional[int] = None
    duration_seconds: float = 0.0
    output_tail: str = ""
    skipped: bool = False
    skip_reason: str = ""

    @property
    def ok(self) -> bool:
        return self.skipped or self.returncode == 0


class QAWorker:
    """One QA executor or manager. Composite workers use the same contract."""

    worker_id: str
    title: str

    async def run(self, options: QARunOptions) -> list[QAWorkerResult]:
        raise NotImplementedError


class ScriptQAWorker(QAWorker):
    """Runs an existing QA bot script for one or more mode-specific commands."""

    def __init__(
        self,
        worker_id: str,
        title: str,
        script: Path,
        commands: Mapping[str, Sequence[Sequence[str]]],
        cwd: Optional[Path] = None,
    ):
        self.worker_id = worker_id
        self.title = title
        self.script = script
        self.commands = {mode: [list(args) for args in runs] for mode, runs in commands.items()}
        self.cwd = cwd or REPO_ROOT

    def planned_commands(self, mode: str) -> list[list[str]]:
        return [[sys.executable, str(self.script), *args] for args in self.commands.get(mode, [])]

    async def run(self, options: QARunOptions) -> list[QAWorkerResult]:
        commands = self.planned_commands(options.mode)
        if not commands:
            return [QAWorkerResult(
                worker_id=self.worker_id,
                title=self.title,
                skipped=True,
                skip_reason=f"no {options.mode} QA command registered",
            )]
        results = []
        for command in commands:
            results.append(await self._run_command(command, options))
        return results

    async def _run_command(self, command: list[str], options: QARunOptions) -> QAWorkerResult:
        env = os.environ.copy()
        env.update(options.extra_env)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        start = time.monotonic()
        printable = " ".join(command)
        if options.verbose:
            print(f"[qa-worker:{self.worker_id}] $ {printable}", flush=True)
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(self.cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=options.timeout_seconds)
            timed_out = False
        except asyncio.TimeoutError:
            process.kill()
            stdout, _ = await process.communicate()
            timed_out = True
        text = stdout.decode("utf-8", errors="replace")
        if timed_out:
            text += f"\n[qa-manager] timeout after {options.timeout_seconds}s"
        returncode = 124 if timed_out else process.returncode
        if options.verbose or returncode != 0:
            print(text, end="" if text.endswith("\n") else "\n", flush=True)
        return QAWorkerResult(
            worker_id=self.worker_id,
            title=self.title,
            command=printable,
            returncode=returncode,
            duration_seconds=time.monotonic() - start,
            output_tail="\n".join(text.splitlines()[-80:]),
        )


class CompositeQAWorker(QAWorker):
    """A QA manager that delegates to child workers.

    Because CompositeQAWorker implements QAWorker, children can themselves be
    managers. This gives the platform a uniform manager->worker->worker tree.
    """

    def __init__(self, worker_id: str, title: str, children: Iterable[QAWorker]):
        self.worker_id = worker_id
        self.title = title
        self.children = list(children)

    async def run(self, options: QARunOptions) -> list[QAWorkerResult]:
        results: list[QAWorkerResult] = []
        for child in self.children:
            results.extend(await child.run(options))
        if not results:
            return [QAWorkerResult(
                worker_id=self.worker_id,
                title=self.title,
                skipped=True,
                skip_reason="QA manager has no workers",
            )]
        return results
