from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hh_scout.browser.hh_pages import extract_initial_state
from hh_scout.pipeline import repo

FIXTURES = Path(__file__).parent / "fixtures"


def days_ago(days: float) -> str:
    """A stored timestamp relative to now. Rows that must count as recent take it instead of a fixed date: the queue
    drops a lead after `queue_ttl_days` and an answer stops closing the company after `employer_repeat_days`."""
    return repo.iso_utc(datetime.now(timezone.utc) - timedelta(days=days))


@pytest.fixture(scope="session")
def search_state():
    return extract_initial_state((FIXTURES / "search_page.html").read_text(encoding="utf-8", errors="replace"))


@pytest.fixture(scope="session")
def vacancy_state():
    return extract_initial_state((FIXTURES / "vacancy_page.html").read_text(encoding="utf-8", errors="replace"))
