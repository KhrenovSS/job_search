"""Collect fresh vacancies from hh.ru through the owner's Firefox, gently.

A collection is a list of page-load *tasks* (one per search query × pass, paginated lazily)
executed in short *bursts*: attach to Firefox, load a few pages with human pauses, detach,
sleep tens of minutes, repeat. Everything is idempotent — vacancies are keyed by hh_id and a
re-run only adds what is new.

CLI:  python -m hh_scout.pipeline.collector [--budget N] [--gap-scale 0.3] [--no-gaps]
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import random
import sqlite3
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Callable

from hh_scout.browser import pacing
from hh_scout.browser.bursts import run_in_bursts
from hh_scout.browser.hh_pages import SearchPage, VacancyCard, build_search_url, parse_search
from hh_scout.browser.session import BrowserSession, BrowserUnavailable, HHBlocked, NetworkDown, PageIncomplete, WindowRegistry
from hh_scout.config import COMPANY_QUERIES, LIVENESS_QUERY, SEARCH_QUERIES, TZ, Settings
from hh_scout.db import kv_get, kv_set, transaction
from hh_scout.hh.areas import RUSSIA_ID, resolve_region_ids
from hh_scout.pipeline import negotiations, repo

log = logging.getLogger(__name__)

DEEP_MAX_PAGES = 30          # --deep without --max-pages: 30 × 50 cards per query — a month of a region's vacancies
PASS_REGIONAL = "regional"   # geography pass: the whole country by default, or REGION_NAMES (see Settings.search_all_russia)
PASS_REMOTE = "remote"
PASS_PROJECT = "project"
PASS_GPH = "gph"          # hh filter "Оформление по ГПХ или по совместительству"
PASS_SIMILAR = negotiations.PASS_SIMILAR
# Company channels (v9.13, decision #53): the vacancy is not for a programmer, the company behind it is the lead.
PASS_PANEL = "panel"      # panel builders: сборщик шкафов / электромонтажник щитов / НКУ
PASS_DESIGN = "design"    # design bureaus: инженер-проектировщик АСУ ТП
COMPANY_PASSES = frozenset({PASS_PANEL, PASS_DESIGN})
# How a task walks its pages. fresh — the scheduled rule: a page with nothing new ends it. liveness (v9.59, #88) — every
# page of the narrow programmer query, to mark the known vacancies as still open. catchup (v9.59, #89) — after a break:
# on until the page reaches vacancies published before the break.
MODE_FRESH, MODE_LIVENESS, MODE_CATCHUP = "fresh", "liveness", "catchup"
SOURCE_LIVENESS = "search:liveness"
KV_LIVENESS_DONE = "liveness_done"          # the local date of the last complete liveness walk
KV_GAP_FROM = "collect_gap_from"            # ISO time of the last sighting before the break; set = a catch-up is on
KV_GAP_PROGRESS = "collect_gap_progress"    # JSON {«pass/source»: next page, {"to": ISO, "page": n} in a window, or -1 = caught up}
WINDOW_OVERLAP_CARDS = 10    # the next window starts at the newest of the last cards: one odd date must not skip a day


@dataclass
class SearchTask:
    search_pass: str
    query_idx: int
    query: str
    areas: tuple[int, ...] = ()
    work_formats: tuple[str, ...] = ()
    employment_forms: tuple[str, ...] = ()
    accept_temporary: bool = False
    next_page: int = 0
    done: bool = False
    mode: str = MODE_FRESH
    period_days: int | None = None     # None = the collector's period (SEARCH_PERIOD_DAYS or --period)
    max_pages: int | None = None       # None = the collector's page cap
    stop_before: str | None = None     # catch-up: a page whose tail was published before this ends the task
    date_from: str | None = None       # catch-up window (#98): ISO publication bounds, used instead of `period_days`
    date_to: str | None = None
    source_name: str | None = None
    search_fields: tuple[str, ...] = ()   # hh `search_field`; empty = everywhere

    @property
    def source(self) -> str:
        return self.source_name or f"search:{self.query_idx}"

    @property
    def key(self) -> str:
        return f"{self.search_pass}/{self.source}"


@dataclass
class CollectStats:
    page_loads: int = 0
    cards_seen: int = 0
    new_vacancies: int = 0
    applied_synced: int = 0
    bursts: int = 0
    stopped_reason: str | None = None
    not_logged_in: bool = False
    incomplete_pages: int = 0   # search pages that never came in whole (v9.39): their query waits for the next sitting

    def as_text(self) -> str:
        return (f"страниц {self.page_loads}, карточек {self.cards_seen}, новых {self.new_vacancies}, "
                f"откликов синхронизировано {self.applied_synced}, серий {self.bursts}"
                + (f", не дочитано {self.incomplete_pages}" if self.incomplete_pages else "")
                + (f", остановка: {self.stopped_reason}" if self.stopped_reason else ""))


ALL_PASSES = frozenset({PASS_REGIONAL, PASS_REMOTE, PASS_PROJECT, PASS_GPH})


def plan_tasks(region_ids: list[int], queries: tuple[str, ...] | None = None, rng: random.Random | None = None,
               company_channels: frozenset[str] | set[str] = frozenset(), only_pass: str | None = None,
               passes: frozenset[str] | set[str] = frozenset({PASS_REGIONAL})) -> list[SearchTask]:
    """The sitting's search tasks: the enabled passes per programmer query, plus one task per query of an enabled company channel.

    `passes` is `SEARCH_PASSES` (v9.15): with the whole country in `regional` the other three passes are its
    subsets — 6 % of the cards for a quarter of the page cap — so only `regional` runs by default.
    `only_pass` keeps just that pass — the one-off 30-day seed of a new channel (`collector --pass panel --period 30`).
    """
    rng = rng or random.Random()
    queries = SEARCH_QUERIES if queries is None else queries
    tasks: list[SearchTask] = []
    for i, q in enumerate(queries):
        if PASS_REGIONAL in passes:
            tasks.append(SearchTask(PASS_REGIONAL, i, q, areas=tuple(region_ids)))
        if PASS_REMOTE in passes:
            tasks.append(SearchTask(PASS_REMOTE, i, q, work_formats=("REMOTE",)))
        if PASS_PROJECT in passes:
            tasks.append(SearchTask(PASS_PROJECT, i, q, employment_forms=("PROJECT", "PART")))
        if PASS_GPH in passes:
            tasks.append(SearchTask(PASS_GPH, i, q, accept_temporary=True))
    for j, (channel, q) in enumerate(COMPANY_QUERIES):   # several pairs per channel are fine (v9.58)
        if channel in company_channels:
            tasks.append(SearchTask(channel, len(queries) + j, q, areas=tuple(region_ids)))
    if only_pass:
        tasks = [t for t in tasks if t.search_pass == only_pass]
    rng.shuffle(tasks)
    return tasks


class Collector:
    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection,
        *,
        session_factory: Callable[[int], BrowserSession] | None = None,
        rng: random.Random | None = None,
        gap_scale: float = 1.0,
        page_budget: int = 0,
        should_stop: Callable[[], bool] | None = None,
        page_loads_before: int = 0,
        only_pass: str | None = None,
        period_days: int | None = None,
        deep: bool = False,
        max_pages: int | None = None,
    ) -> None:
        self.s = settings
        self.conn = conn
        self.rng = rng or random.Random()
        self.gap_scale = gap_scale
        self.page_budget = page_budget
        self.only_pass = only_pass                 # seed run of one channel (CLI); None = the full plan
        self.period_days = period_days or settings.search_period_days
        # Seed mode (v9.45, CLI --deep): walk every page of every query up to `max_pages`, ignoring the «a page with
        # nothing new ends the task» rule. hh sorts by date, so after a geography or query change the unseen vacancies
        # sit on pages 2–25 behind a first page that is already known — the 03.10 seed of the home regions stopped at
        # 13 pages for 8 new cards exactly because of that rule. Never for the scheduled sittings: there the rule saves
        # the page budget for vacancy pages.
        self.deep = deep
        self.max_pages = max_pages if max_pages is not None else (DEEP_MAX_PAGES if deep else settings.max_pages_per_query)
        self.policy = pacing.policy_from_settings(settings)
        registry = WindowRegistry(conn, reap=True)
        self._session_factory = session_factory or (
            lambda budget: BrowserSession(settings, page_budget=budget, rng=self.rng, registry=registry))
        self._should_stop = should_stop or (lambda: False)
        # pages the run already loaded in earlier stages: `runs.page_loads` is the run's total, not this stage's
        self.page_loads_before = page_loads_before
        self.stats = CollectStats()

    # -- public ------------------------------------------------------------------

    def run(self, run_id: int | None = None) -> CollectStats:
        if self.s.home_region_names:   # home regions only while the owner is away (decision #77)
            region_ids = resolve_region_ids(self.conn, self.s, self.s.home_region_names)
        else:
            region_ids = [RUSSIA_ID] if self.s.search_all_russia else resolve_region_ids(self.conn, self.s)
        tasks = plan_tasks(region_ids, rng=self.rng, company_channels=self.s.company_channels_set, only_pass=self.only_pass,
                           passes=self.s.search_passes_set)
        if not self.only_pass and not self.deep:   # the scheduled sitting only; a seed run is about its one job
            tasks += self._liveness_tasks(region_ids)
            tasks += self._catchup_tasks(tasks)
        log.info("План сбора: %d задач, бюджет %d загрузок, регионы %s", len(tasks), self.page_budget, region_ids)
        # A one-pass seed run (CLI --pass) is about one channel only: no responses sync, no extra loads.
        sync = negotiations.NegotiationsSync(pages=self.s.negotiations_pages, done=bool(self.only_pass))

        def step(session: BrowserSession) -> bool:
            # One page per step, exactly like `_one_page`: the burst deadline and `should_stop` are checked
            # between steps (bursts.py), and a page that fails never leaves the cursor where it was.
            if not sync.done:
                negotiations.sync_page(self.conn, session, sync, self._store_cards)
                self.stats.applied_synced = sync.synced
                self.stats.not_logged_in = sync.not_logged_in
                return True
            return self._one_page(session, tasks)

        def after_burst(bs) -> None:
            self.stats.page_loads = bs.page_loads
            self.stats.bursts = bs.bursts
            if run_id is not None:
                repo.update_run(self.conn, run_id, collected=self.stats.new_vacancies,
                                page_loads=self.page_loads_before + self.stats.page_loads)
            log.info("Сделано %d/%d задач", len(tasks) - len(self._pending(tasks)), len(tasks))

        try:
            bs = run_in_bursts(step, session_factory=self._session_factory, budget=self.page_budget, policy=self.policy,
                               rng=self.rng, gap_scale=self.gap_scale, should_stop=self._should_stop,
                               after_burst=after_burst, label="сбор")
            self.stats.page_loads, self.stats.bursts, self.stats.stopped_reason = bs.page_loads, bs.bursts, bs.stopped_reason
        except BrowserUnavailable as e:
            self.stats.stopped_reason = f"браузер недоступен: {e}"
            log.error("Сбор прерван: %s", e)
            raise
        except NetworkDown as e:   # v9.67: the unfinished queries wait for the next sitting
            self.stats.stopped_reason = str(e)
            log.warning("Сбор остановлен: %s", e)
            raise
        except HHBlocked as e:
            # Not swallowed (v9.11): the orchestrator must know, or it opens a fresh session for vacancy
            # pages straight into the block and the owner never hears about the captcha.
            self.stats.stopped_reason = f"hh.ru не отдал страницу: {e}"
            log.error("Сбор остановлен: %s", e)
            raise
        log.info("Сбор завершён: %s", self.stats.as_text())
        return self.stats

    # -- internals ---------------------------------------------------------------

    @staticmethod
    def _pending(tasks: list[SearchTask]) -> list[SearchTask]:
        return [t for t in tasks if not t.done]

    def _one_page(self, session: BrowserSession, tasks: list[SearchTask]) -> bool:
        """Load one search page for the first pending task. Returns True while tasks remain."""
        pending = self._pending(tasks)
        if not pending:
            return False
        task = pending[0]
        url = build_search_url(
            task.query, areas=task.areas, work_formats=task.work_formats, employment_forms=task.employment_forms,
            accept_temporary=task.accept_temporary, search_fields=task.search_fields,
            period_days=task.period_days or self.period_days, page=task.next_page, items_on_page=self.s.items_per_page,
            date_from=_parse(task.date_from) if task.date_to and task.date_from else None,   # only as a window
            date_to=_parse(task.date_to) if task.date_to else None,
        )
        try:
            state = session.open(url)  # may raise PageBudgetExceeded -> handled by run_in_bursts
        except PageIncomplete as e:
            # v9.39: one page that never came in whole is that page's trouble, not a block (#106 stopped on the
            # second page of a query with the state cut at 419 KB). The rest of this query waits for the next sitting.
            log.warning("%s q%d стр.%d: %s — запрос откладываю до следующего подхода", task.search_pass, task.query_idx,
                        task.next_page, e)
            task.done = True   # for this sitting only: a catch-up or liveness task keeps its place in kv
            self.stats.incomplete_pages += 1
            return bool(self._pending(tasks))
        page = parse_search(state)
        if page.user_type != "applicant" and not self.stats.not_logged_in:
            self.stats.not_logged_in = True
            log.warning("hh.ru видит нас как %r — вход в аккаунт в Firefox не выполнен", page.user_type)
        new_here = self._store_cards(page.cards, task.source, task.search_pass)
        label = {MODE_LIVENESS: "liveness", MODE_CATCHUP: f"добор {task.search_pass}"}.get(task.mode, task.search_pass)
        log.info("%s q%d стр.%d: карточек %d, новых %d, всего %d, есть след.: %s",
                 label, task.query_idx, task.next_page, len(page.cards), new_here, page.total, page.has_next)
        if task.date_to and not page.criteria.get("date_to"):
            # The whole point of the window is lost, and its pages would be the fresh ones again: leave the place in kv.
            log.warning("%s q%d: hh.ru не принял окно дат (date_to) — добор этого запроса отложен", label, task.query_idx)
            task.done = True
            return bool(self._pending(tasks))
        self._advance(task, page, new_here)
        self._remember(task)
        return bool(self._pending(tasks))

    # -- liveness and catch-up (v9.59) ---------------------------------------------

    def _liveness_tasks(self, region_ids: list[int]) -> list[SearchTask]:
        """Once a day: the narrow programmer query over `LIVENESS_PERIOD_DAYS`, walked to its end (decision #88)."""
        if self.s.liveness_period_days <= 0 or kv_get(self.conn, KV_LIVENESS_DONE) == datetime.now(TZ).date().isoformat():
            return []
        return [SearchTask(PASS_REGIONAL, len(SEARCH_QUERIES) + len(COMPANY_QUERIES), LIVENESS_QUERY, areas=tuple(region_ids),
                           mode=MODE_LIVENESS, period_days=self.s.liveness_period_days,
                           max_pages=self.s.liveness_max_pages, source_name=SOURCE_LIVENESS,
                           search_fields=("name",))]

    def _catchup_tasks(self, tasks: list[SearchTask]) -> list[SearchTask]:
        """After a break in collection: one more task per query that reads back to the break (decision #89).

        The break is noticed here, before this sitting stores anything: the newest sighting in the base is older than
        the search period. Its time goes to kv and stays there until every query has walked back to it — a sitting's
        search budget is a few dozen pages, so the walk takes several sittings and resumes from the page it reached
        (new vacancies only push the old ones deeper, so nothing is skipped). Programmer queries go first."""
        if self.s.catchup_max_days <= 0:
            return []
        now = datetime.now(timezone.utc)
        gap_from = kv_get(self.conn, KV_GAP_FROM)
        if not gap_from:
            last = repo.last_search_sighting(self.conn)
            if not last or (now - _parse(last)).total_seconds() <= self.s.search_period_days * 86400:
                return []
            gap_from = last
            kv_set(self.conn, KV_GAP_FROM, gap_from)
            kv_set(self.conn, KV_GAP_PROGRESS, "{}")
            log.warning("Перерыв в сборе с %s — включён добор (не глубже %d дн.)", gap_from, self.s.catchup_max_days)
        progress = self._gap_progress()
        period = min(self.s.catchup_max_days, math.ceil((now - _parse(gap_from)).total_seconds() / 86400) + 1)
        base = sorted((t for t in tasks if t.mode == MODE_FRESH and progress.get(t.key) != -1),
                      key=lambda t: (t.search_pass in COMPANY_PASSES, t.query_idx))
        if not base:
            kv_set(self.conn, KV_GAP_FROM, None)
            kv_set(self.conn, KV_GAP_PROGRESS, None)
            log.info("Добор после перерыва завершён: все запросы дочитаны до %s", gap_from)
            return []
        # page 0 of the long period is page 0 of the fresh task (same order, newest first) — no need to load it twice
        date_from = max(_parse(gap_from), now - timedelta(days=self.s.catchup_max_days)).isoformat()
        out = []
        for t in base:
            at = progress.get(t.key, 0)
            window = isinstance(at, dict)
            out.append(replace(t, mode=MODE_CATCHUP, period_days=period, max_pages=DEEP_MAX_PAGES, stop_before=gap_from,
                               date_from=date_from, date_to=at["to"] if window else None,
                               next_page=int(at["page"]) if window else max(1, int(at)), done=False))
        return out

    def _gap_progress(self) -> dict[str, int | dict]:
        try:
            got = json.loads(kv_get(self.conn, KV_GAP_PROGRESS) or "{}")
        except json.JSONDecodeError:
            return {}
        return got if isinstance(got, dict) else {}

    def _remember(self, task: SearchTask) -> None:
        """Keep across sittings what a liveness or catch-up task has done."""
        if task.mode == MODE_LIVENESS and task.done:
            kv_set(self.conn, KV_LIVENESS_DONE, datetime.now(TZ).date().isoformat())
        elif task.mode == MODE_CATCHUP:
            progress = self._gap_progress()
            progress[task.key] = (-1 if task.done else {"to": task.date_to, "page": task.next_page} if task.date_to
                                  else task.next_page)
            kv_set(self.conn, KV_GAP_PROGRESS, json.dumps(progress, ensure_ascii=False))

    def _advance(self, task: SearchTask, page: SearchPage, new_here: int) -> None:
        task.next_page += 1
        if not page.has_next or not page.cards:
            task.done = True
        elif task.mode == MODE_CATCHUP:
            self._advance_catchup(task, page)
        elif task.next_page >= (task.max_pages or self.max_pages):
            task.done = True
        elif task.mode == MODE_LIVENESS:
            return   # every page: the point is to see the known vacancies again
        elif self.deep:
            return   # a seed walks on: the known pages are the fresh ones, the unseen lie behind them
        elif new_here == 0 and task.next_page >= 1:
            # sorted by publication time desc: a page with nothing new means the rest is known too — including
            # page 0 (v9.19): at night hh posts almost nothing, and the second page of every task cost two night
            # sittings 34 search pages for 13 new cards while vacancy pages were the scarce resource
            task.done = True

    @staticmethod
    def _advance_catchup(task: SearchTask, page: SearchPage) -> None:
        """Walk back to the break. At the page cap the walk goes on in a window that ends where it stopped (decision
        #98): hh.ru serves a query only so many results deep, and a broad one never reached a three-week-old break."""
        dates = [_parse(c.published_at) for c in page.cards if c.published_at]
        # The tail of the page, not its minimum: a promoted card stands on top out of date order (seen 26.12.2026).
        edge = max(dates[-WINDOW_OVERLAP_CARDS:], default=None)
        if edge and task.stop_before and edge < _parse(task.stop_before):
            task.done = True   # back in the days we had collected before the break
        elif task.next_page >= (task.max_pages or DEEP_MAX_PAGES):
            if edge is None or (task.date_to and edge >= _parse(task.date_to)):
                log.warning("Добор %s: окно дат не сдвигается (%s) — запрос закрыт недочитанным", task.key, task.date_to)
                task.done = True
            else:
                log.info("Добор %s: %d страниц пройдено, дальше — окно до %s", task.key, task.next_page, edge.isoformat())
                task.date_to, task.next_page = edge.isoformat(), 0

    def _store_cards(self, cards: list[VacancyCard], source: str, search_pass: str) -> int:
        new = 0
        kind = "company" if search_pass in COMPANY_PASSES else "vacancy"
        in_search = search_pass != PASS_SIMILAR   # the responses page also lists vacancies that are closed (v9.59)
        with transaction(self.conn):
            for card in cards:
                self.stats.cards_seen += 1
                if repo.insert_card(self.conn, card, source, search_pass, lead_kind=kind, seen_in_search=in_search):
                    new += 1
        self.stats.new_vacancies += new
        return new


def _parse(iso: str) -> datetime:
    dt = datetime.fromisoformat(iso)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --- CLI ----------------------------------------------------------------------------

def main() -> int:
    from hh_scout.config import load_settings
    from hh_scout.db import open_db
    from hh_scout.logging_setup import setup_logging
    from hh_scout.pipeline.budget import daily_cap

    ap = argparse.ArgumentParser(description="Collect vacancies through the owner's Firefox")
    ap.add_argument("--budget", type=int, help="page-load budget for this run (default from .env)")
    ap.add_argument("--gap-scale", type=float, default=1.0, help="multiply pauses between bursts (debug only)")
    ap.add_argument("--no-gaps", action="store_true", help="no pauses between bursts (debug only, NOT for daily use)")
    ap.add_argument("--stale-hours", type=float, default=3.0, help="treat a 'running' run older than this as killed")
    ap.add_argument("--pass", dest="only_pass", choices=sorted(COMPANY_PASSES | {PASS_REGIONAL, PASS_REMOTE, PASS_PROJECT, PASS_GPH}),
                    help="run only this pass — e.g. the one-off seed of a company channel")
    ap.add_argument("--period", type=int, help="search period in days for this run (default SEARCH_PERIOD_DAYS)")
    ap.add_argument("--deep", action="store_true",
                    help="seed mode: every page of every query up to --max-pages, even when a page brings nothing new")
    ap.add_argument("--max-pages", type=int, help=f"pages per query (default MAX_PAGES_PER_QUERY; with --deep {DEEP_MAX_PAGES})")
    args = ap.parse_args()

    settings = load_settings()
    setup_logging(settings.log_level)
    conn = open_db(settings.db_path)
    with conn:
        stale = repo.fail_stale_runs(conn, args.stale_hours)
    if stale:
        log.warning("Помечено как прерванных прогонов: %d", stale)
    if repo.running_run(conn):
        log.error("Уже есть незавершённый прогон (runs.status=running) — выходим")
        return 2
    used_today = repo.page_loads_today(conn)
    cap = daily_cap(conn, settings)
    budget = args.budget if args.budget is not None else max(0, cap - used_today)
    log.info("Загрузок сегодня уже %d из %d, бюджет на этот прогон %d", used_today, cap, budget)
    run_id = repo.start_run(conn, "manual")
    started = time.monotonic()
    collector = Collector(settings, conn, gap_scale=0.0 if args.no_gaps else args.gap_scale, page_budget=budget,
                          only_pass=args.only_pass, period_days=args.period, deep=args.deep, max_pages=args.max_pages)
    try:
        stats = collector.run(run_id)
    except Exception as e:  # noqa: BLE001 — report and mark the run failed
        repo.finish_run(conn, run_id, "failed", error=str(e)[:500], collected=collector.stats.new_vacancies,
                        page_loads=collector.stats.page_loads)
        log.exception("Сбор упал")
        return 1
    repo.finish_run(conn, run_id, "ok", collected=stats.new_vacancies, page_loads=stats.page_loads)
    log.info("Готово за %.0f мин. Статусы в БД: %s", (time.monotonic() - started) / 60, repo.count_by_status(conn))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
