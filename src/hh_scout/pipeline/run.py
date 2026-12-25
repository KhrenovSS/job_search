"""One full crawl: collect → prefilter → triage → details → evaluate → cover letters.

Blocking (Selenium); the bot calls it via asyncio.to_thread with its own DB connection.
Every step is isolated: a browser failure skips the browser steps but the AI steps still run
on whatever is already in the DB, and vice versa.

A sitting (the scheduler's trigger 'schedule') gets `budget` = its share of what is left of today's cap;
a manual run takes everything that is left.

CLI:  python -m hh_scout.pipeline.run [--trigger manual] [--budget N] [--gap-scale X]
"""

from __future__ import annotations

import argparse
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from hh_scout.browser import pacing
from hh_scout.browser.session import BrowserUnavailable, HHBlocked, NetworkDown
from hh_scout.config import TZ, Settings
from hh_scout.db import open_db
from hh_scout.llm.bridge_client import BridgeError
from hh_scout.llm.cover_letter import CoverLetterWriter
from hh_scout.llm.evaluator import Evaluator
from hh_scout.llm.triage import Triager
from hh_scout.pipeline import dedup, plant, prefilter, repo
from hh_scout.pipeline.budget import daily_cap
from hh_scout.pipeline.collector import Collector
from hh_scout.pipeline.details import DetailsFetcher
from hh_scout.pipeline.digest_builder import hold_stale
from hh_scout.pipeline.profi_collector import ProfiCollector
from hh_scout.profi.pages import ProfiBlocked
from hh_scout.sources import trudvsem

log = logging.getLogger(__name__)


@dataclass
class CrawlReport:
    trigger: str
    page_loads: int = 0
    used_today: int = 0     # after this run, all processes
    daily_cap: int = 0
    expired_low_priority: int = 0
    new_vacancies: int = 0
    search_pages: int = 0       # for health.analyze_report
    cards_seen: int = 0
    not_logged_in: bool = False
    format_errors: int = 0
    rechecked: int = 0                 # stale vacancy pages re-read before the lead goes out (v9.62)
    recheck_gone: int = 0              # ... of which archived or already answered
    incomplete_pages: int = 0          # hh.ru pages that never came in whole (search + vacancy; v9.39) — a remark, not an error
    prefiltered_pass: int = 0
    triage_open: int = 0
    details: int = 0
    evaluated: int = 0
    leads: int = 0
    letters: int = 0
    bridge_calls: int = 0
    browser_error: str | None = None
    blocked: bool = False              # hh.ru answered without data (captcha / login): browsing stopped for this run
    bridge_error: str | None = None
    errors: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    deadline: datetime | None = None   # browsing must stop by this time (sitting: window end + grace)
    deadline_hit: bool = False         # the deadline actually cut the browsing short
    profi_orders: int | None = None    # profi.ru: orders seen in the feed (None = source disabled / not reached)
    profi_new: int = 0
    profi_error: str | None = None     # profi.ru feed without the cabinet (login/captcha) — hh.ru is unaffected
    trudvsem_seen: int | None = None   # «Работа России» (v9.25): vacancies in the API answer (None = source disabled)
    trudvsem_new: int = 0
    trudvsem_waiting: int = 0          # passed the rules, wait for a later sync (TRUDVSEM_PER_RUN)
    trudvsem_company_new: int = 0      # panel builders found by their assembler vacancies (v9.40, channel `panel`)
    trudvsem_error: str | None = None  # the API did not answer — hh.ru is unaffected
    duplicate_employers: int = 0       # vacancies skipped because the company already has a lead (all stages)
    revived_duplicates: int = 0        # twins put back into the queue: their covering vacancy is no lead

    @property
    def ok(self) -> bool:
        return not self.errors and not self.browser_error and not self.bridge_error

    def as_text(self) -> str:
        head = "✅ Сбор завершён" if self.ok else "⚠️ Сбор завершён с замечаниями"
        lines = [f"{head} ({self.trigger}, {self.duration_s / 60:.0f} мин)"
                 + (f" · остановлен по концу окна в {self.deadline.astimezone(TZ):%H:%M}" if self.deadline_hit and self.deadline else ""),
                 f"Страниц: {self.page_loads} (за день {self.used_today}/{self.daily_cap}) · новых вакансий: {self.new_vacancies} · описаний: {self.details}"
                 + (f" · списано слабых: {self.expired_low_priority}" if self.expired_low_priority else "")
                 + (f" · дублей компаний: {self.duplicate_employers}" if self.duplicate_employers else "")
                 + (f" · дублей вернулось: {self.revived_duplicates}" if self.revived_duplicates else ""),
                 f"Оценено: {self.evaluated} · новых лидов: {self.leads} · писем: {self.letters} · вызовов ИИ: {self.bridge_calls}"]
        if self.profi_orders is not None:
            lines.append(f"profi.ru: заказов в ленте {self.profi_orders} · новых {self.profi_new}")
        if self.profi_error:
            lines.append(f"profi.ru: {self.profi_error}")
        if self.trudvsem_seen is not None:
            lines.append(f"Работа России: в выдаче {self.trudvsem_seen} · новых {self.trudvsem_new}"
                         + (f" · ждут {self.trudvsem_waiting}" if self.trudvsem_waiting else "")
                         + (f" · щитовиков новых {self.trudvsem_company_new}" if self.trudvsem_company_new else ""))
        if self.trudvsem_error:
            lines.append(f"Работа России: {self.trudvsem_error}")
        if self.rechecked:
            lines.append(f"Перечитано старых страниц: {self.rechecked} · уже в архиве: {self.recheck_gone}")
        if self.incomplete_pages:
            lines.append(f"⚠️ страниц не дочитано: {self.incomplete_pages}")
        if self.browser_error:
            lines.append(("🚫 hh.ru: " if self.blocked else "Браузер: ") + self.browser_error)
        if self.bridge_error:
            lines.append(f"Мост Claude: {self.bridge_error}")
        lines += [f"Ошибка: {e}" for e in self.errors]
        return "\n".join(lines)


def _rest_between_stages(report: CrawlReport, settings: Settings, rng: random.Random, gap_scale: float,
                         stop: Callable[[], bool], loaded_before: int) -> None:
    """A pause between two browser stages of one run, the same one bursts keep between themselves.

    `run_in_bursts` sleeps only while *its own* work remains, so the hand-off collect → details used to be
    gapless: every sitting browsed ~20 minutes without a break, twice the burst it claims to keep (v9.11).
    """
    if report.page_loads <= loaded_before or report.browser_error or stop():
        return
    gap = pacing.gap_between_bursts(pacing.policy_from_settings(settings), rng) * gap_scale
    log.info("Пауза перед следующей стадией %.0f мин", gap / 60)
    pacing.sleep(gap)


def run_crawl(settings: Settings, db_path: Path | str, trigger: str = "manual", *, budget: int | None = None,
              gap_scale: float = 1.0, should_stop: Callable[[], bool] | None = None, stale_hours: float = 3.0,
              deadline: datetime | None = None) -> CrawlReport:
    """One crawl. `deadline` (aware datetime) ends browsing — bursts stop, evaluation/letters still run."""
    conn = open_db(db_path)
    report = CrawlReport(trigger=trigger, deadline=deadline)
    started = time.monotonic()
    rng = random.Random()

    def stop() -> bool:
        if should_stop and should_stop():
            return True
        if deadline is not None and datetime.now(TZ) >= deadline:
            if not report.deadline_hit:
                log.info("Дедлайн подхода %s наступил — браузер больше не открываем", deadline.astimezone(TZ).strftime("%H:%M"))
            report.deadline_hit = True
            return True
        return False

    def blocked(e: HHBlocked) -> None:
        report.browser_error = str(e)
        report.blocked = True

    def network_down(e: NetworkDown) -> None:
        """Not a `browser_error`: the pause before the next stage is long enough for the network to come back."""
        log.warning("Стадия остановлена: %s", e)
        if str(e) not in report.errors:
            report.errors.append(str(e))

    def loaded(stage, result) -> int:
        """Pages a stage loaded: from its result, or from its own tally when it raised half-way."""
        stats = result if result is not None else getattr(stage, "stats", None)
        return int(getattr(stats, "page_loads", 0) or 0)

    def stage_outcomes(stage, result) -> dict:
        """What a stage did with its pages — kept even when it raised half-way (v9.34: a details stage stopped
        by a block had opened 13 pages and the report still said «описаний: 0»)."""
        stats = result if result is not None else getattr(stage, "stats", None)
        return dict(getattr(stats, "outcomes", None) or {})

    with conn:
        repo.fail_stale_runs(conn, stale_hours)
    if repo.running_run(conn):
        report.errors.append("уже идёт другой прогон")
        return report
    run_id = repo.start_run(conn, trigger)
    cap = daily_cap(conn, settings)
    used = repo.page_loads_today(conn)
    remaining = max(0, cap - used)
    budget = remaining if budget is None else max(0, min(budget, remaining))
    report.daily_cap = cap
    log.info("Прогон #%d (%s): загрузок сегодня %d из %d, бюджет прогона %d", run_id, trigger, used, cap, budget)
    bridge_calls = 0

    # 1a. profi.ru orders feed (one page, read-only) — before hh.ru so a rare order is never starved by the budget
    if settings.profi_enabled and budget > 0:
        pc = ProfiCollector(settings, conn, gap_scale=gap_scale, page_budget=min(settings.profi_pages_per_run, budget),
                            should_stop=stop, page_loads_before=report.page_loads)
        ps = None
        try:
            ps = pc.run(run_id)
            report.profi_orders, report.profi_new = ps.orders_seen, ps.new_orders
        except BrowserUnavailable as e:
            report.browser_error = str(e)
        except ProfiBlocked as e:
            report.profi_error = str(e)
        except Exception as e:  # noqa: BLE001
            # A secondary source must never fail an hh.ru run: the message goes to profi_error (health.py
            # turns it into a soft alert), not to errors. Keep it short — a Marionette stacktrace would
            # otherwise land whole in runs.error and in the alert text.
            log.exception("profi.ru упал")
            report.profi_error = f"лента недоступна ({e.__class__.__name__})"
        report.page_loads += loaded(pc, ps)   # counted even when the feed had no cabinet: it was loaded all the same

    # 1b. «Работа России» open API (v9.25): no browser, no page budget — the rows land as `prefiltered` and are
    # evaluated in step 5 with the hh.ru ones. A failure is a soft alert (health.py), never an error of the run.
    if settings.trudvsem_enabled:
        try:
            ts = trudvsem.sync(conn, settings)
            report.trudvsem_seen, report.trudvsem_new = ts.seen, ts.new
            report.trudvsem_company_new = ts.company_new
            report.trudvsem_waiting = trudvsem.waiting(conn)
        except trudvsem.TrudvsemUnavailable as e:
            report.trudvsem_error = str(e)
        except Exception as e:  # noqa: BLE001
            log.exception("Работа России: синхронизация упала")
            report.trudvsem_error = f"синхронизация упала ({e.__class__.__name__})"

    # 1. collect — hold back a share of the budget so step 4 always has pages left for vacancy descriptions.
    # Without it a wide search eats the whole sitting and nothing is ever opened (no evaluations, no leads).
    details_reserve = int(round(budget * settings.details_budget_share))
    hh_budget = max(0, budget - report.page_loads - details_reserve)
    if hh_budget > 0 and report.browser_error is None:
        _rest_between_stages(report, settings, rng, gap_scale, stop, loaded_before=0)
        c = Collector(settings, conn, gap_scale=gap_scale, page_budget=hh_budget, should_stop=stop,
                      page_loads_before=report.page_loads)
        loaded_before = report.page_loads
        st = None
        try:
            st = c.run(run_id)
            report.new_vacancies = st.new_vacancies
            report.search_pages, report.cards_seen, report.not_logged_in = st.page_loads, st.cards_seen, st.not_logged_in
            report.incomplete_pages += int(getattr(st, "incomplete_pages", 0) or 0)
        except BrowserUnavailable as e:
            report.browser_error = str(e)
        except HHBlocked as e:
            blocked(e)
            cs = getattr(c, "stats", None)
            report.new_vacancies = int(getattr(cs, "new_vacancies", 0) or 0)
        except NetworkDown as e:
            network_down(e)
            report.new_vacancies = int(getattr(getattr(c, "stats", None), "new_vacancies", 0) or 0)
        except Exception as e:  # noqa: BLE001
            log.exception("Сбор упал")
            report.errors.append(f"сбор: {e}")
        report.page_loads = loaded_before + loaded(c, st)
    elif budget - report.page_loads <= 0:
        # Genuinely out of pages. A zero hh_budget caused only by the reserve is not an error:
        # the whole budget then goes to vacancy pages in step 4.
        report.browser_error = "дневной лимит загрузок исчерпан до начала прогона"

    # 2. prefilter (no I/O)
    try:
        outcomes = prefilter.run(conn, settings)
        report.prefiltered_pass = outcomes.get("passed", 0)
    except Exception as e:  # noqa: BLE001
        log.exception("Префильтр упал")
        report.errors.append(f"префильтр: {e}")

    # 2b. one lead per company: revive twins whose covering vacancy turned out to be no lead, then skip the covered ones
    try:
        report.revived_duplicates = dedup.revive_orphans(conn, settings)
        report.duplicate_employers += dedup.skip_covered(conn, settings, "triage")
        report.duplicate_employers += dedup.collapse_batch(conn, settings, "triage")
    except Exception as e:  # noqa: BLE001
        log.exception("Отсев дублей компаний упал")
        report.errors.append(f"дубли: {e}")

    # 3. triage (bridge)
    try:
        t = Triager(settings, conn).run()
        report.triage_open = t.opened
        bridge_calls += t.bridge_calls
    except BridgeError as e:
        report.bridge_error = str(e)
    except Exception as e:  # noqa: BLE001
        log.exception("Триаж упал")
        report.errors.append(f"триаж: {e}")

    # 4. details (browser): drop stale low-priority cards first, then spend what is left of this run's budget
    try:
        with conn:
            report.expired_low_priority = repo.expire_low_priority(conn, settings.low_priority_ttl_days)
        if report.expired_low_priority:
            log.info("Списано слабых карточек (приоритет 3 старше %d дн.): %d", settings.low_priority_ttl_days, report.expired_low_priority)
    except Exception as e:  # noqa: BLE001
        log.exception("Списание слабых карточек упало")
        report.errors.append(f"списание: {e}")
    remaining = max(0, budget - report.page_loads)
    if report.browser_error is None and remaining > 0:
        _rest_between_stages(report, settings, rng, gap_scale, stop, loaded_before=0)
        d = DetailsFetcher(settings, conn, gap_scale=gap_scale, page_budget=remaining, should_stop=stop,
                           page_loads_before=report.page_loads)
        loaded_before = report.page_loads
        ds = None
        try:
            ds = d.run(run_id)
        except BrowserUnavailable as e:
            report.browser_error = str(e)
        except HHBlocked as e:
            blocked(e)
        except NetworkDown as e:
            network_down(e)
        except Exception as e:  # noqa: BLE001
            log.exception("Описания упали")
            report.errors.append(f"описания: {e}")
        report.page_loads = loaded_before + loaded(d, ds)
        done = stage_outcomes(d, ds)
        report.details = done.get("prefiltered", 0)
        report.format_errors = done.get("format_error", 0)
        report.incomplete_pages += done.get("incomplete", 0)
        report.recheck_gone = sum(n for k, n in done.items() if k.startswith("recheck_") and k != "recheck_open")
        report.rechecked = done.get("recheck_open", 0) + report.recheck_gone
        report.duplicate_employers += done.get("duplicate_employer", 0)

    # 4b. company leads from the ОВЕН catalogue enter evaluation a few per day (v9.13) — DB only
    if "owen_si" in settings.company_channels_set:
        try:
            with conn:
                rows = repo.admit_company_leads(conn, settings.company_leads_per_day)
                # a catalogue firm already reached through hh.ru (shared e-mail / domain) is a duplicate, not a lead (v9.22)
                admitted = sum(1 for r in rows
                               if dedup.skip_if_covered(conn, settings, repo.vacancy_by_id(conn, r["id"])) is None)
            if rows:
                log.info("Каталог ОВЕН: допущено в оценку %d компаний (%d уже достигнуты через hh.ru)", admitted,
                         len(rows) - admitted)
        except Exception as e:  # noqa: BLE001
            log.exception("Допуск компаний из каталога упал")
            report.errors.append(f"каталог: {e}")
    # 4b′. panel builders the web search found (v9.41): the same daily gate, their own budget
    if repo.DISCOVERY_PASS in settings.company_channels_set:
        try:
            with conn:
                rows = repo.admit_company_leads(conn, settings.discovery_leads_per_day, search_pass=repo.DISCOVERY_PASS)
                admitted = sum(1 for r in rows
                               if dedup.skip_if_covered(conn, settings, repo.vacancy_by_id(conn, r["id"])) is None)
            if rows:
                log.info("Поиск щитовиков: допущено в оценку %d компаний (%d уже достигнуты другим путём)", admitted,
                         len(rows) - admitted)
        except Exception as e:  # noqa: BLE001
            log.exception("Допуск найденных поиском компаний упал")
            report.errors.append(f"поиск щитовиков: {e}")

    # 4c. plant companies leave the pool for the page queue a few per day (v9.15, decision #55) — DB only.
    # After details on purpose: today's admissions wait for the next sitting's pages, behind the fresh vacancies.
    if repo.PLANT_PASS in settings.company_channels_set:
        try:
            plant.admit(conn, settings)
        except Exception as e:  # noqa: BLE001
            log.exception("Допуск эксплуатантов из пула упал")
            report.errors.append(f"эксплуатанты: {e}")

    # 4d. a page read long ago is no ground for a letter (v9.62, decision #93): hold such rows before the bridge sees
    # them — the pool admissions of 4c included; the next sitting's details stage re-reads their pages first.
    try:
        hold_stale(conn, settings)
    except Exception as e:  # noqa: BLE001
        log.exception("Удержание лидов со старой страницей упало")
        report.errors.append(f"старые страницы: {e}")

    # 5. evaluate + 6. letters (bridge)
    if report.bridge_error is None:
        try:
            ev = Evaluator(settings, conn).run()
            report.evaluated = ev.evaluated
            bridge_calls += ev.bridge_calls
            report.duplicate_employers += dedup.dedupe_evaluated(conn, settings)  # before letters: no letter for a twin
            report.leads = len(repo.evaluated_leads(conn, settings.score_threshold))
            lw = CoverLetterWriter(settings, conn).run()
            report.letters = lw.written
            bridge_calls += lw.bridge_calls
        except BridgeError as e:
            report.bridge_error = str(e)
        except Exception as e:  # noqa: BLE001
            log.exception("Оценка/письма упали")
            report.errors.append(f"оценка: {e}")

    report.bridge_calls = bridge_calls
    report.used_today = used + report.page_loads
    report.duration_s = time.monotonic() - started
    status = "ok" if report.ok else "failed"
    err = "; ".join(filter(None, [report.browser_error, report.bridge_error, *report.errors]))[:500] or None
    with conn:
        repo.finish_run(conn, run_id, status, error=err, collected=report.new_vacancies, prefiltered=report.details,
                        evaluated=report.evaluated, bridge_calls=bridge_calls, page_loads=report.page_loads)
    log.info("Прогон #%d завершён: %s", run_id, report.as_text().replace("\n", " | "))
    conn.close()
    return report


def main() -> int:
    from hh_scout.config import load_settings
    from hh_scout.logging_setup import setup_logging

    ap = argparse.ArgumentParser()
    ap.add_argument("--trigger", default="manual")
    ap.add_argument("--budget", type=int, help="page-load budget for this run (default: today's remaining)")
    ap.add_argument("--gap-scale", type=float, default=1.0)
    args = ap.parse_args()
    settings = load_settings()
    setup_logging(settings.log_level)
    report = run_crawl(settings, settings.db_path, args.trigger, budget=args.budget, gap_scale=args.gap_scale)
    print(report.as_text())
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
