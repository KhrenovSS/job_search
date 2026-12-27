"""Run browser work in time-boxed bursts separated by pauses (shared by collector and details).

A burst lasts `pacing.burst_duration` (about 7–13 min) or until the page budget is spent; then the browser
window is closed and the loop sleeps `pacing.gap_between_bursts` (about 4–9 min) before the next burst.
"""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass
from typing import Callable

from hh_scout.browser import pacing
from hh_scout.browser.session import BrowserSession, PageBudgetExceeded

log = logging.getLogger(__name__)

Step = Callable[[BrowserSession], bool]  # do one unit of work; return True if more work remains


@dataclass
class BurstStats:
    page_loads: int = 0
    bursts: int = 0
    stopped_reason: str | None = None


def run_in_bursts(
    step: Step,
    *,
    session_factory: Callable[[int], BrowserSession],
    budget: int,
    policy: pacing.PacingPolicy,
    rng: random.Random,
    gap_scale: float = 1.0,
    should_stop: Callable[[], bool] | None = None,
    after_burst: Callable[[BurstStats], None] | None = None,
    label: str = "",
) -> BurstStats:
    """Call `step` repeatedly inside time-boxed bursts until it reports no more work or the budget is spent.

    `after_burst` sees the totals after every burst — including one cut short by an exception (a blocked
    page, a dead driver): the pages loaded before the failure happened on hh's side and must be counted.
    """
    stats = BurstStats()
    more = True
    while more:
        if should_stop and should_stop():
            stats.stopped_reason = "остановлено"
            break
        remaining = budget - stats.page_loads
        if remaining <= 0:
            # `budget` is this stage's share of the sitting, not the daily cap
            stats.stopped_reason = f"выбран лимит страниц стадии ({budget})"
            break
        duration = pacing.burst_duration(policy, rng)
        stats.bursts += 1
        log.info("%sСерия %d: ~%.0f мин (осталось в бюджете %d)", f"[{label}] " if label else "", stats.bursts, duration / 60, remaining)
        deadline = pacing.monotonic() + duration
        try:
            with session_factory(remaining) as session:
                try:
                    while more and pacing.monotonic() < deadline:
                        if should_stop and should_stop():
                            break
                        more = step(session)
                except PageBudgetExceeded:
                    pass  # stage budget spent inside the burst; the loop above reports it
                finally:
                    stats.page_loads += session.page_loads
        finally:
            if after_burst:
                after_burst(stats)
        if more and should_stop and should_stop():
            stats.stopped_reason = "остановлено"  # e.g. the sitting's deadline passed: no point in sleeping the gap
            break
        if more:
            gap = pacing.gap_between_bursts(policy, rng) * gap_scale
            log.info("%sПауза между сериями %.0f мин", f"[{label}] " if label else "", gap / 60)
            pacing.sleep(gap)
    return stats
