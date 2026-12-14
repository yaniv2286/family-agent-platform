"""Configuration for the Relocate USA agent."""
import os
from pathlib import Path

AGENT_ID = "us_relocation_agent"
MONITOR_EMAIL = os.getenv("RELOC_MONITOR_EMAIL", "yaniv2286@gmail.com")
APPLICATION_EMAIL = os.getenv("RELOC_APPLICATION_EMAIL", "yaniv.lugassy@gmail.com")
DEFAULT_BASE_SALARY = int(os.getenv("RELOC_BASE_SALARY", "250000"))
START_AVAILABILITY_DAYS = int(os.getenv("RELOC_START_AVAILABILITY_DAYS", "60"))
PREFERRED_STATES = {"TX", "AZ"}
MIN_NOTIFY_JOBS = int(os.getenv("RELOC_MAX_NOTIFY_JOBS", os.getenv("RELOCATION_MAX_NOTIFY_JOBS", "12")))
AUTOSUBMIT_ENABLED = os.getenv("RELOC_AUTOSUBMIT_ENABLED", os.getenv("RELOCATION_AUTOSUBMIT_ENABLED", "1")) != "0"
LLM_REFINEMENT_ENABLED = os.getenv("RELOC_LLM_REFINEMENT_ENABLED", "0") == "1"
LLM_MAX_JOBS_PER_SCAN = int(os.getenv("RELOC_LLM_MAX_JOBS_PER_SCAN", "20"))


def csv_env(name: str) -> list[str]:
    return [v.strip() for v in os.getenv(name, "").split(",") if v.strip()]


def resume_path() -> Path:
    configured = os.getenv("RELOC_RESUME_PATH") or os.getenv("RELOCATION_RESUME_PATH")
    if configured:
        return Path(configured)
    return Path.home() / "Downloads" / "Yaniv Lugassy - US Resume" / "Yaniv_Lugassy_Resume.pdf"


def gmail_configured() -> bool:
    return bool(
        os.getenv("GMAIL_ACCESS_TOKEN")
        or (
            os.getenv("GMAIL_CLIENT_ID")
            and os.getenv("GMAIL_CLIENT_SECRET")
            and os.getenv("GMAIL_REFRESH_TOKEN")
        )
    )


def configured_sources() -> dict:
    return {
        "greenhouse": csv_env("RELOC_GREENHOUSE_COMPANIES") or csv_env("RELOCATION_GREENHOUSE_COMPANIES"),
        "lever": csv_env("RELOC_LEVER_COMPANIES") or csv_env("RELOCATION_LEVER_COMPANIES"),
        "rss": csv_env("RELOC_JOB_RSS_FEEDS") or csv_env("RELOCATION_JOB_RSS_FEEDS"),
        "seed_file": os.getenv("RELOC_SEED_FILE") or os.getenv("RELOCATION_JOB_SEED_FILE", ""),
        "kla_feed": os.getenv("RELOC_KLA_FEED_URL") or os.getenv("RELOCATION_KLA_FEED_URL", ""),
        "arbeitnow": os.getenv("RELOC_ARBEITNOW", "0") == "1",
    }


PROFILE_ANSWERS = {
    "full_name": "Yaniv Lugassy",
    "first_name": "Yaniv",
    "last_name": "Lugassy",
    "email": APPLICATION_EMAIL,
    "phone": "+1 (754) 348-9370",
    "secondary_phone": "+972-52-645-4874",
    "location": "Kiryat Gat, Israel",
    "linkedin": "https://www.linkedin.com/in/yaniv-lugassy-a2a97851",
    "website": "https://www.linkedin.com/in/yaniv-lugassy-a2a97851",
    "base_salary": str(DEFAULT_BASE_SALARY),
    "total_compensation": "250000-300000",
    "start_date": "60 days after work visa approval",
    "work_authorization": "I require employer-sponsored U.S. work authorization.",
    "visa_sponsorship": "Yes, I require work visa sponsorship.",
    "relocation": "Yes, I require an international relocation package.",
    "cover_letter": (
        "I am a senior software engineer and technical lead with nearly 15 years "
        "of experience in performance-sensitive software, distributed systems, AWS, "
        "and AI engineering tools. I am relocating from Israel to the United States "
        "and require work visa sponsorship and an international relocation package."
    ),
}
