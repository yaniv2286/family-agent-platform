import pytest

from scripts.qa.core import CompositeQAWorker, QARunOptions, QAWorker, QAWorkerResult, ScriptQAWorker
from scripts.qa.registry import build_registry


def test_qa_registry_registers_product_managers():
    registry = build_registry()
    assert {"koko_tutors", "meal_coach", "us_relocation_agent", "all"} <= set(registry)
    for agent_id in ("koko_tutors", "meal_coach", "us_relocation_agent", "all"):
        assert isinstance(registry[agent_id], CompositeQAWorker)
    platform_ids = {child.worker_id for child in registry["all"].children}
    assert platform_ids == {"koko_tutors", "meal_coach", "us_relocation_agent"}


def test_relocation_qa_modes_are_explicit_and_no_cost_by_default():
    worker = build_registry()["us_relocation_agent"]
    by_id = {child.worker_id: child for child in worker.children}
    mock_commands = by_id["relocation_mock"].planned_commands("mock")
    ui_commands = by_id["relocation_ui"].planned_commands("ui")
    live_commands = by_id["relocation_live"].planned_commands("live")
    assert mock_commands and mock_commands[0][-2:] == ["--section", "all"]
    assert ui_commands and ui_commands[0][-2:] == ["--section", "ui"]
    assert live_commands and live_commands[0][-3:] == ["--section", "llm", "--live"]
    assert not by_id["relocation_mock"].planned_commands("live")


@pytest.mark.asyncio
async def test_script_worker_skips_unregistered_mode():
    worker = ScriptQAWorker("w1", "test worker", __file__, {"mock": [["--version"]]})
    results = await worker.run(QARunOptions(mode="ui"))
    assert len(results) == 1
    assert results[0].skipped
    assert results[0].ok


@pytest.mark.asyncio
async def test_composite_worker_can_manage_nested_workers():
    class FakeWorker(QAWorker):
        def __init__(self, worker_id, returncode=0):
            self.worker_id = worker_id
            self.title = worker_id
            self.returncode = returncode

        async def run(self, options):
            return [QAWorkerResult(self.worker_id, self.title, returncode=self.returncode)]

    nested = CompositeQAWorker("nested", "nested manager", [FakeWorker("child")])
    manager = CompositeQAWorker("root", "root manager", [nested, FakeWorker("other")])
    results = await manager.run(QARunOptions())
    assert [r.worker_id for r in results] == ["child", "other"]
    assert all(r.ok for r in results)
