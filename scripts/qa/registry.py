"""Registered QA workers for each product agent."""
from pathlib import Path

from .core import CompositeQAWorker, QAWorker, REPO_ROOT, ScriptQAWorker

SCRIPTS = REPO_ROOT / "scripts"


def _script(name: str) -> Path:
    return SCRIPTS / name


def build_registry() -> dict[str, QAWorker]:
    koko = CompositeQAWorker(
        worker_id="koko_tutors",
        title="Koko tutors QA manager",
        children=[
            ScriptQAWorker(
                "koko_smoke",
                "Koko smoke/auth/latency worker",
                _script("simulate_children.py"),
                {
                    "mock": [["--section", "smoke"]],
                    "full": [["--section", "smoke"]],
                },
            ),
            ScriptQAWorker(
                "koko_live",
                "Koko live child-simulation worker",
                _script("simulate_children.py"),
                {
                    "live": [[]],
                },
            ),
        ],
    )
    meal = CompositeQAWorker(
        worker_id="meal_coach",
        title="Meal coach QA manager",
        children=[
            ScriptQAWorker(
                "meal_mock",
                "Meal coach/child/persona mock workers",
                _script("simulate_meal_flow.py"),
                {
                    "mock": [
                        ["--section", "coach"],
                        ["--section", "child"],
                        ["--section", "persona"],
                    ],
                },
            ),
            ScriptQAWorker(
                "meal_ui",
                "Meal browser worker",
                _script("simulate_meal_flow.py"),
                {
                    "full": [["--section", "all"]],
                    "ui": [["--section", "ui"]],
                },
            ),
            ScriptQAWorker(
                "meal_live",
                "Meal live assistant worker",
                _script("simulate_meal_flow.py"),
                {
                    "live": [["--section", "llm"]],
                },
            ),
        ],
    )
    relocation = CompositeQAWorker(
        worker_id="us_relocation_agent",
        title="Relocate USA QA manager",
        children=[
            ScriptQAWorker(
                "relocation_mock",
                "Relocation API/scan/approval/Gmail workers",
                _script("simulate_relocation_flow.py"),
                {
                    "mock": [["--section", "all"]],
                    "full": [["--section", "all", "--ui"]],
                },
            ),
            ScriptQAWorker(
                "relocation_ui",
                "Relocation management-page browser worker",
                _script("simulate_relocation_flow.py"),
                {
                    "ui": [["--section", "ui"]],
                },
            ),
            ScriptQAWorker(
                "relocation_live",
                "Relocation live evidence/draft worker",
                _script("simulate_relocation_flow.py"),
                {
                    "live": [["--section", "llm", "--live"]],
                },
            ),
        ],
    )
    platform = CompositeQAWorker(
        worker_id="all",
        title="Platform QA manager",
        children=[koko, meal, relocation],
    )
    return {
        "koko_tutors": koko,
        "meal_coach": meal,
        "us_relocation_agent": relocation,
        "all": platform,
    }
