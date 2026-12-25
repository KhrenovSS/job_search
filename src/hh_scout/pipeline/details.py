"""Open vacancy pages for `to_fetch` vacancies (approved by triage) and store full descriptions.

Order: triage priority 1-2 first; the priority-3 rest is shared between channels by `DETAILS_CHANNEL_SHARES`
(v9.17): each page goes to the channel furthest behind its share, newest card first inside a channel, and a
share with nothing to open flows to the others. Runs in bursts like the collector; whatever does
not fit into today's page budget stays `to_fetch` for the next sitting. Priority-3 cards that wait longer than
`LOW_PRIORITY_TTL_DAYS` are dropped (`repo.expire_low_priority`, called by the orchestrator and the CLI).
A page without `HH-Lux-InitialState` stops the stage as a block (`HHBlocked`) unless the window title is a vacancy's:
then it is one odd page → `evaluation_failed/no_vacancy_view`, and the stage goes on (v9.34). A page that landed
outside hh.ru (a «Работа России» vacancy hh.ru redirects to trudvsem.ru) is `skipped/redirect:<host>` (v9.35).
A page that never came in whole (`PageIncomplete`, v9.39) stays `to_fetch` for the next sitting; the stage goes on.
Before any new page the stage re-reads the pages of leads held as stale (`recheck = 1`, v9.62, decision #93): a lead
whose page was read more than `DETAILS_STALE_DAYS` ago does not reach the chat until its vacancy is seen open again.

CLI:  python -m hh_scout.pipeline.details [--budget N] [--gap-scale X] [--no-gaps]
"""

from __future__ import annotations

import argparse
import logging
import random
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

from hh_scout.browser import pacing
from hh_scout.browser.bursts import run_in_bursts
from hh_scout.browser.hh_pages import PageFormatError, looks_like_vacancy_page, parse_vacancy, redirect_host, vacancy_url
from hh_scout.browser.session import BrowserSession, BrowserUnavailable, HHBlocked, NetworkDown, PageIncomplete, WindowRegistry
from hh_scout.config import Settings
from hh_scout.hh.areas import blocked_region
from hh_scout.pipeline import dedup, home_region, repo

log = logging.getLogger(__name__)


@dataclass
class DetailsStats:
    page_loads: int = 0
    bursts: int = 0
    outcomes: Counter = field(default_factory=Counter)  # prefiltered / skipped / format_error
    channels: Counter = field(default_factory=Counter)  # pages opened per channel (DETAILS_CHANNEL_SHARES keys)
    stopped_reason: str | None = None

    def as_text(self) -> str:
        return f"страниц {self.page_loads}, серий {self.bursts}, итоги {dict(self.outcomes)}, по каналам {dict(self.channels)}" + (
            f", остановка: {self.stopped_reason}" if self.stopped_reason else "")


class DetailsFetcher:
    def __init__(self, settings: Settings, conn: sqlite3.Connection, *, session_factory: Callable[[int], BrowserSession] | None = None,
                 rng: random.Random | None = None, gap_scale: float = 1.0, page_budget: int = 0,
                 should_stop: Callable[[], bool] | None = None, page_loads_before: int = 0) -> None:
        self.s = settings
        self.conn = conn
        self.rng = rng or random.Random()
        self.gap_scale = gap_scale
        self.page_budget = page_budget
        self.policy = pacing.policy_from_settings(settings)
        registry = WindowRegistry(conn, reap=True)
        self._session_factory = session_factory or (
            lambda budget: BrowserSession(settings, page_budget=budget, rng=self.rng, registry=registry))
        self._should_stop = should_stop or (lambda: False)
        self._home: home_region.Home | None = None   # home regions (decision #77), loaded on the first page
        self.page_loads_before = page_loads_before   # the run's earlier stages; `runs.page_loads` is a total
        self.stats = DetailsStats()
        self._done: set[str] = set()
        self._recheck: set[str] = set()              # hh_ids handed out as re-reads this stage (v9.62)
        self._shares = settings.details_channel_shares_map
        if self._shares and "vacancy" not in self._shares:
            self._shares["vacancy"] = max(0.0, 1.0 - sum(self._shares.values()))

    def _channel(self, row: sqlite3.Row) -> str:
        return row["search_pass"] if row["search_pass"] in self._shares else "vacancy"

    def _pick(self, rows: list[sqlite3.Row]) -> sqlite3.Row:
        """The next row to open from `rows` (already in priority, newest-first order)."""
        if not self._shares or (rows[0]["triage_priority"] or 3) < 3:
            return rows[0]   # a hot card from triage goes first whatever its channel
        heads: dict[str, sqlite3.Row] = {}
        for row in rows:
            heads.setdefault(self._channel(row), row)
        total = sum(self.stats.channels.values()) + 1
        # smooth weighted round-robin: the channel furthest behind its share of the pages opened so far
        best = max(heads, key=lambda ch: (self._shares[ch] * total - self.stats.channels[ch], self._shares[ch]))
        return heads[best]

    def _next(self) -> sqlite3.Row | None:
        # v9.62: a held lead first — it is one page away from the chat, a new card is three stages away
        for row in repo.stale_details(self.conn):
            if row["hh_id"] not in self._done:
                self._recheck.add(row["hh_id"])
                return row
        # `site='hh'`: only an hh.ru row has a vacancy page; a catalogue company here would burn a page load
        # on a URL that cannot exist (v9.14).
        rows = [r for r in repo.list_vacancies(self.conn, "to_fetch", site="hh") if r["hh_id"] not in self._done]
        while rows:
            row = self._pick(rows)
            rows.remove(row)
            with self.conn:  # one lead per company: a twin of an existing lead is not worth a page load
                if dedup.skip_if_covered(self.conn, self.s, row) is not None:
                    self.stats.outcomes["duplicate_employer"] += 1
                    continue
            return row
        return None

    def _step(self, session: BrowserSession) -> bool:
        row = self._next()
        if row is None:
            return False
        hh_id = row["hh_id"]
        try:
            state = session.open(vacancy_url(hh_id))
        except PageIncomplete as e:
            # v9.39: the transfer was cut short — a passing thing, unlike a page without the template (v9.34);
            # the row keeps its place in the queue and is tried again next sitting.
            self._done.add(hh_id)
            log.warning("Вакансия %s: %s — оставляю в очереди до следующего подхода", hh_id, e)
            self.stats.outcomes["incomplete"] += 1
            return self._next() is not None
        except HHBlocked as e:
            # v9.35: the browser left hh.ru — an external vacancy (hh 137929021 went to trudvsem.ru, 30.09–01.10,
            # and stopped four sittings as a «captcha»); its own source brings the same vacancy in by itself.
            host = redirect_host(e.url)
            if host:
                self._done.add(hh_id)
                self._count_page(row)
                log.warning("Вакансия %s: hh.ru перенаправил на %s — внешняя вакансия, помечаю skipped", hh_id, host)
                with self.conn:
                    repo.set_status(self.conn, hh_id, "skipped", f"redirect:{host}")
                self.stats.outcomes["redirect"] += 1
                return self._next() is not None
            # v9.34: a vacancy page rendered without the state template is that page's defect, not a captcha —
            # a block would not carry the vacancy's title. Left as `to_fetch` it would head its channel's queue
            # and stop every sitting.
            if not looks_like_vacancy_page(e.title):
                raise
            self._done.add(hh_id)
            self._count_page(row)
            log.warning("Вакансия %s: страница без HH-Lux-InitialState (заголовок %r) — помечаю evaluation_failed", hh_id, e.title)
            return self._fail_format(hh_id)
        self._done.add(hh_id)
        self._count_page(row)
        try:
            detail = parse_vacancy(state)
        except PageFormatError as e:
            log.warning("Вакансия %s: %s — помечаю evaluation_failed", hh_id, e)
            return self._fail_format(hh_id)
        if hh_id in self._recheck:
            with self.conn:
                verdict = repo.confirm_details(self.conn, detail)
            self.stats.outcomes["recheck_open" if verdict == "open" else f"recheck_{verdict}"] += 1
            log.info("Вакансия %s «%s»: страница перечитана → %s", hh_id, detail.title[:50],
                     "открыта, лид идёт дальше" if verdict == "open" else f"skipped/{verdict}")
            return self._next() is not None
        with self.conn:
            status = repo.save_details(self.conn, detail)
            region = blocked_region(detail.area_path) if status == "prefiltered" else None
            if region:   # the card had no `area.path`, the page has — decision #65 holds before any evaluation
                status = "skipped"
                repo.set_status(self.conn, hh_id, status, repo.REGION_PREFIX + region)
            elif status == "prefiltered":
                if self._home is None:
                    self._home = home_region.Home.load(self.conn, self.s)
                place = self._home.hh_place(detail.area_path, detail.area_name)
                if place:   # same for the home regions (decision #77)
                    status = "skipped"
                    repo.set_status(self.conn, hh_id, status, home_region.PREFIX + place)
        self.stats.outcomes[status] += 1
        log.info("Вакансия %s «%s» → %s (описание %d симв., навыков %d)", hh_id, detail.title[:50], status,
                 len(detail.description_text), len(detail.key_skills))
        return self._next() is not None

    def _count_page(self, row: sqlite3.Row) -> None:
        """Channel shares divide the pages of new cards; a re-read is outside them."""
        if row["hh_id"] not in self._recheck:
            self.stats.channels[self._channel(row)] += 1

    def _fail_format(self, hh_id: str) -> bool:
        """The page is not a usable vacancy view: park the row, count it, and say whether the queue goes on."""
        with self.conn:
            repo.set_status(self.conn, hh_id, "evaluation_failed", "no_vacancy_view")
        self.stats.outcomes["format_error"] += 1
        return self._next() is not None

    def run(self, run_id: int | None = None) -> DetailsStats:
        with self.conn:
            held = repo.mark_stale_details(self.conn, self.s.details_stale_days, self.s.score_threshold)
        stale = len(repo.stale_details(self.conn))
        if stale:
            log.info("Страницы старше %d дн. — перечитать перед отправкой: %d (новых в этом подходе %d)",
                     self.s.details_stale_days, stale, held)
        pending = len(repo.list_vacancies(self.conn, "to_fetch")) + stale
        log.info("Описаний к загрузке: %d, бюджет %d", pending, self.page_budget)
        if pending == 0:
            return self.stats

        def after_burst(bs) -> None:
            self.stats.page_loads, self.stats.bursts = bs.page_loads, bs.bursts
            if run_id is not None:
                repo.update_run(self.conn, run_id, prefiltered=self.stats.outcomes["prefiltered"],
                                page_loads=self.page_loads_before + self.stats.page_loads)

        try:
            bs = run_in_bursts(self._step, session_factory=self._session_factory, budget=self.page_budget, policy=self.policy,
                               rng=self.rng, gap_scale=self.gap_scale, should_stop=self._should_stop,
                               after_burst=after_burst, label="описания")
            self.stats.page_loads, self.stats.bursts, self.stats.stopped_reason = bs.page_loads, bs.bursts, bs.stopped_reason
        except BrowserUnavailable as e:
            self.stats.stopped_reason = f"браузер недоступен: {e}"
            log.error("Загрузка описаний прервана: %s", e)
            raise
        except NetworkDown as e:   # v9.67: the row that failed is still `to_fetch`, like the rest of the queue
            self.stats.stopped_reason = str(e)
            log.warning("Загрузка описаний остановлена: %s", e)
            raise
        except HHBlocked as e:
            self.stats.stopped_reason = f"hh.ru не отдал страницу: {e}"
            log.error("Загрузка описаний остановлена: %s", e)
            raise   # v9.11: the orchestrator reports the block; a swallowed one never reached the owner
        log.info("Описания: %s", self.stats.as_text())
        return self.stats


def main() -> int:
    from hh_scout.config import load_settings
    from hh_scout.db import open_db
    from hh_scout.logging_setup import setup_logging
    from hh_scout.pipeline.budget import daily_cap

    ap = argparse.ArgumentParser()
    ap.add_argument("--budget", type=int, help="page-load budget for this run (default: today's remaining)")
    ap.add_argument("--gap-scale", type=float, default=1.0)
    ap.add_argument("--no-gaps", action="store_true")
    ap.add_argument("--stale-hours", type=float, default=3.0)
    args = ap.parse_args()
    settings = load_settings()
    setup_logging(settings.log_level)
    conn = open_db(settings.db_path)
    with conn:
        repo.fail_stale_runs(conn, args.stale_hours)
    if repo.running_run(conn):
        log.error("Уже есть незавершённый прогон — выходим")
        return 2
    used_today = repo.page_loads_today(conn)
    cap = daily_cap(conn, settings)
    budget = args.budget if args.budget is not None else max(0, cap - used_today)
    log.info("Загрузок сегодня уже %d из %d, бюджет на этот прогон %d", used_today, cap, budget)
    with conn:
        expired = repo.expire_low_priority(conn, settings.low_priority_ttl_days)
    if expired:
        log.info("Списано слабых карточек (приоритет 3 старше %d дн.): %d", settings.low_priority_ttl_days, expired)
    run_id = repo.start_run(conn, "manual")
    started = time.monotonic()
    fetcher = DetailsFetcher(settings, conn, gap_scale=0.0 if args.no_gaps else args.gap_scale, page_budget=budget)
    try:
        stats = fetcher.run(run_id)
    except Exception as e:  # noqa: BLE001
        repo.finish_run(conn, run_id, "failed", error=str(e)[:500], prefiltered=fetcher.stats.outcomes["prefiltered"],
                        page_loads=fetcher.stats.page_loads)
        log.exception("Загрузка описаний упала")
        return 1
    repo.finish_run(conn, run_id, "ok", prefiltered=stats.outcomes["prefiltered"], page_loads=stats.page_loads)
    log.info("Готово за %.0f мин. Статусы: %s", (time.monotonic() - started) / 60, repo.count_by_status(conn))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
