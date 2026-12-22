"""Daily schedule: digest at DIGEST_TIME, one crawl ("sitting") per window in CRAWL_WINDOWS.

Pure helpers (`next_sitting`, `sittings_left`) are unit-tested; `Scheduler` wires them into APScheduler
and the bot. State survives restarts through the `kv` table (next_crawl_at, crawl_window_idx,
crawl_window_date, sitting_done, paused). Each sitting gets its share of what is left of today's page-load cap.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Awaitable, Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from hh_scout import health
from hh_scout.config import TZ, Settings
from hh_scout import db as dbmod
from hh_scout.db import kv_get, kv_set, open_db
from hh_scout.pipeline import repo
from hh_scout.pipeline.budget import daily_cap
from hh_scout.pipeline.run import CrawlReport, run_crawl

log = logging.getLogger(__name__)

MIN_LEAD_MINUTES = 20
MIN_SITTING_MINUTES = 60   # a sitting starts no later than this before its window closes
SITTING_GRACE_MIN = health.WINDOW_GRACE_MIN  # ...and stops this long after the window closes, budget or not
MANUAL_SITTING_MINUTES = 90   # /crawl browses at most this long: an owner's command, but not an open-ended one

Window = tuple[time, time]


# Nightly, between the last sitting and the first one of the next day.
BACKUP_HOUR, BACKUP_MINUTE = 3, 40   # v9.15: the 00-03 window may run until 03:30 (grace), the next opens at 04:00
# The ОВЕН integrator catalogue changes slowly: once a week, Sunday night, is plenty (v9.13).
OWEN_DAY, OWEN_HOUR, OWEN_MINUTE = "sun", 4, 0
# How late a job may still run after its planned time (v9.20, decision #62): APScheduler's default is 1 s, and a
# suspended computer delays every timer by the length of the sleep. The sitting's own grace is computed per window.
DIGEST_GRACE_SEC = 3 * 3600      # a late digest is still the day's digest
PRECHECK_GRACE_SEC = 10 * 60     # later than that the sitting itself is about to start
BACKUP_GRACE_SEC = 6 * 3600
OWEN_GRACE_SEC = 12 * 3600
ZAKUPKI_GRACE_SEC = 12 * 3600    # a day's feeds read at noon are still that day's feeds
DISCOVERY_GRACE_SEC = 12 * 3600
DISCOVERY_WAIT_STEP_SEC, DISCOVERY_WAIT_MAX_SEC = 5 * 60, 60 * 60   # a sitting still running: wait, then skip the day


def _at(d: date, t: time) -> datetime:
    return datetime.combine(d, t.replace(tzinfo=None), tzinfo=TZ)


def next_sitting(now: datetime, windows: list[Window], done_idx_today: int | None = None,
                 rng: random.Random | None = None) -> tuple[datetime, int]:
    """Random start inside the next usable window; returns (when, window index).

    Usable today: index greater than `done_idx_today` (the sitting already started or skipped today; None = none)
    and at least MIN_SITTING_MINUTES of the window remain after now + MIN_LEAD_MINUTES. Otherwise the first window
    tomorrow. The start is drawn from [window start, window end − MIN_SITTING_MINUTES] so a sitting always has an hour.
    """
    rng = rng or random.Random()
    earliest = now + timedelta(minutes=MIN_LEAD_MINUTES)
    tail = timedelta(minutes=MIN_SITTING_MINUTES)
    for idx, (start, end) in enumerate(windows):
        if done_idx_today is not None and idx <= done_idx_today:
            continue
        lo, hi = max(_at(now.date(), start), earliest), _at(now.date(), end) - tail
        if lo <= hi:
            return lo + timedelta(seconds=rng.uniform(0, (hi - lo).total_seconds())), idx
    d = now.date() + timedelta(days=1)
    start, end = windows[0]
    lo, hi = _at(d, start), max(_at(d, start), _at(d, end) - tail)
    return lo + timedelta(seconds=rng.uniform(0, (hi - lo).total_seconds())), 0


def sitting_deadline(day: date, windows: list[Window], idx: int) -> datetime:
    """When a sitting planned for window `idx` on `day` must stop browsing: window end + SITTING_GRACE_MIN."""
    return _at(day, windows[idx][1]) + timedelta(minutes=SITTING_GRACE_MIN)


def in_window(now: datetime, windows: list[Window]) -> bool:
    """Is `now` inside one of the day's browsing windows?"""
    return any(_at(now.date(), start) <= now < _at(now.date(), end) for start, end in windows)


def sitting_share(now: datetime, windows: list[Window], weights: list[float], current_idx: int | None = None) -> float:
    """The current sitting's part of what is left of the daily cap: its weight over the weights of the sittings
    still ahead today, itself included (v9.58, decision #86). Equal weights give `1 / sittings_left`."""
    ahead = [idx for idx, (_, end) in enumerate(windows) if idx == current_idx or _at(now.date(), end) > now]
    if not ahead:
        return 1.0
    # no window is known as "current" (a restored plan without its index): the earliest one still ahead is next
    mine = current_idx if current_idx in ahead else ahead[0]
    return weights[mine] / sum(weights[i] for i in ahead)


def sittings_left(now: datetime, windows: list[Window], current_idx: int | None = None) -> int:
    """How many sittings (the current one included) are still ahead today — for sharing the daily cap."""
    n = 0
    for idx, (_, end) in enumerate(windows):
        if idx == current_idx or _at(now.date(), end) > now:
            n += 1
    return max(1, n)


def _port_open(host: str, port: int) -> bool:
    import socket

    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


def _bridge_ok(url: str) -> bool:
    import httpx

    try:
        return httpx.get(f"{url}/health", timeout=5).status_code == 200
    except Exception:  # noqa: BLE001
        return False


def _bridge_probe(settings: Settings) -> bool | str:
    """True when the bridge really answers a request; False when it is down; the reason when it is up but a
    request fails (v9.59, decision #90).

    `/health` only says the HTTP service runs. On 28.11–01.12.2026 the Claude CLI login behind it had expired:
    `/health` answered ok while every `/complete` came back 502 «Failed to authenticate», and four days of sittings
    collected vacancies that nobody triaged. One short request before a sitting costs a few seconds."""
    from hh_scout.llm.bridge_client import BridgeClient, BridgeError

    if not _bridge_ok(settings.bridge_url):
        return False
    try:
        BridgeClient(settings, retries=0).complete("Это проверка связи.", "Ответь одним словом: ok", timeout_s=90)
    except BridgeError as e:
        return str(e)[:300]
    except Exception as e:  # noqa: BLE001 — a probe never takes the scheduler down
        return f"{type(e).__name__}: {e}"[:300]
    return True


def _fmt_windows(windows: list[Window]) -> str:
    return ", ".join(f"{a.strftime('%H:%M')}–{b.strftime('%H:%M')}" for a, b in windows)


class Scheduler:
    def __init__(self, settings: Settings, conn, notify: Callable[[str], Awaitable[None]],
                 send_digest: Callable[[], Awaitable[int]], after_crawl: Callable[[], Awaitable[None]] | None = None) -> None:
        self.s = settings
        self.conn = conn
        self.notify = notify
        self.send_digest = send_digest
        self.after_crawl = after_crawl
        self.rng = random.Random()
        self.aps = AsyncIOScheduler(timezone=TZ)
        self.crawl_lock = asyncio.Lock()
        self.last_report: CrawlReport | None = None
        self.windows = settings.crawl_windows_parsed
        self.window_weights = settings.crawl_window_weights_parsed   # raises on a count that does not match the windows
        self.alerter = health.Alerter(conn, notify)
        self.probe_marionette: Callable[[], bool] = lambda: _port_open(settings.marionette_host, settings.marionette_port)
        self.probe_bridge: Callable[[], bool | str] = lambda: _bridge_probe(settings)

    # -- lifecycle -----------------------------------------------------------------

    def start(self) -> None:
        dt = self.s.digest_time_parsed
        # Misfire grace (v9.20, decision #62): APScheduler drops a job that is more than 1 s late, and a suspended
        # computer makes every timer late by the length of the sleep (25.09: a precheck was "missed by 0:09:34").
        # A sitting, a digest or a backup is still worth running after a nap; `crawl_job` itself skips a sitting
        # whose window has closed, so its grace can be generous.
        self.aps.add_job(self.digest_job, CronTrigger(hour=dt.hour, minute=dt.minute, timezone=TZ), id="digest",
                         replace_existing=True, misfire_grace_time=DIGEST_GRACE_SEC, coalesce=True)
        with self.conn:
            kv_set(self.conn, "crawl_attempts", None)  # v5 leftover
            # A scheduled run lives only inside this process: whatever is still 'running' was killed with it,
            # and waiting STALE_RUN_HOURS for that row would block the next sittings (v9.11).
            stale = repo.fail_stale_runs(self.conn, 0.0, trigger="schedule")
            repaired = repo.repair_open_digests(self.conn)
            kv_set(self.conn, "sending_since", None)   # a send cut off with the process is over now
        if stale:
            log.warning("Плановых прогонов, прерванных вместе с сервисом: %d", stale)
        if repaired:
            log.warning("Дайджестов, прерванных вместе с сервисом (счётчик досчитан): %d", repaired)
        self._restore_crawl()
        self.aps.add_job(self.watchdog_job, IntervalTrigger(minutes=health.WATCHDOG_INTERVAL_MIN, timezone=TZ), id="watchdog",
                         replace_existing=True, misfire_grace_time=health.WATCHDOG_INTERVAL_MIN * 60 - 60, coalesce=True)
        self.aps.add_job(self.backup_job, CronTrigger(hour=BACKUP_HOUR, minute=BACKUP_MINUTE, timezone=TZ), id="backup",
                         replace_existing=True, misfire_grace_time=BACKUP_GRACE_SEC, coalesce=True)
        self._add_source_jobs()
        self.aps.start()
        nxt = self.next_crawl_at()
        log.info("Планировщик запущен: дайджест ежедневно в %s, окна сбора %s, следующий подход %s",
                 self.s.digest_time, _fmt_windows(self.windows), nxt.strftime("%d.%m %H:%M") if nxt else "не назначен")

    def _add_source_jobs(self) -> None:
        """Browser-free sources on their own timers: the ОВЕН catalogue weekly, the procurement register daily.

        The daily procurement job was promised by decision #68 (v9.26) but never registered — the channel ran only by
        hand (`python -m hh_scout.sources.zakupki`) until the documentation audit of 28.09 found the gap (v9.29).
        """
        if "owen_si" in self.s.company_channels_set:
            self.aps.add_job(self.owen_job, CronTrigger(day_of_week=OWEN_DAY, hour=OWEN_HOUR, minute=OWEN_MINUTE, timezone=TZ),
                             id="owen", replace_existing=True, misfire_grace_time=OWEN_GRACE_SEC, coalesce=True)
        if self.s.zakupki_enabled:
            self.aps.add_job(self.zakupki_job, CronTrigger(hour=self.s.zakupki_hour, minute=self.s.zakupki_minute, timezone=TZ),
                             id="zakupki", replace_existing=True, misfire_grace_time=ZAKUPKI_GRACE_SEC, coalesce=True)
        if self.s.discovery_enabled:
            self.aps.add_job(self.discovery_job, CronTrigger(hour=self.s.discovery_hour, minute=self.s.discovery_minute, timezone=TZ),
                             id="discovery", replace_existing=True, misfire_grace_time=DISCOVERY_GRACE_SEC, coalesce=True)

    def shutdown(self) -> None:
        self.aps.shutdown(wait=False)

    # -- state ---------------------------------------------------------------------

    def paused(self) -> bool:
        return kv_get(self.conn, "paused") == "1"

    def set_paused(self, value: bool) -> None:
        with self.conn:
            kv_set(self.conn, "paused", "1" if value else None)

    def next_crawl_at(self) -> datetime | None:
        raw = kv_get(self.conn, "next_crawl_at")
        return datetime.fromisoformat(raw).astimezone(TZ) if raw else None

    def next_window_idx(self) -> int | None:
        raw = kv_get(self.conn, "crawl_window_idx")
        return int(raw) if raw not in (None, "") else None

    def daily_cap(self) -> int:
        return daily_cap(self.conn, self.s, self.rng)

    def _set_next_crawl(self, when: datetime | None, idx: int | None) -> None:
        with self.conn:
            kv_set(self.conn, "next_crawl_at", when.isoformat() if when else None)
            kv_set(self.conn, "crawl_window_idx", str(idx) if idx is not None else None)
            if when is not None:
                kv_set(self.conn, "crawl_window_date", when.date().isoformat())

    def _schedule_crawl(self, when: datetime) -> None:
        # late by up to the window's end plus grace: `crawl_job` checks the deadline itself and skips a closed window
        idx = self.next_window_idx()
        deadline = self.planned_deadline(self._planned_day(when), idx if idx is not None else self._window_idx_for(when))
        grace = max(int((deadline - when).total_seconds()), 60)
        self.aps.add_job(self.crawl_job, DateTrigger(run_date=when), id="crawl", replace_existing=True, kwargs={"trigger": "schedule"},
                         misfire_grace_time=grace, coalesce=True)
        pre = when - timedelta(minutes=health.PRECHECK_LEAD_MIN)
        if pre > datetime.now(TZ):
            self.aps.add_job(self.precheck_job, DateTrigger(run_date=pre), id="precheck", replace_existing=True, kwargs={"when": when},
                             misfire_grace_time=PRECHECK_GRACE_SEC, coalesce=True)
        log.info("Подход запланирован на %s", when.strftime("%d.%m %H:%M"))

    def _done_idx_today(self, now: datetime) -> int | None:
        """Index of the last sitting started/skipped today (kv `sitting_done` = 'YYYY-MM-DD:idx'), or None."""
        raw = kv_get(self.conn, "sitting_done") or ""
        day, _, idx = raw.partition(":")
        return int(idx) if day == now.date().isoformat() and idx.isdigit() else None

    def _mark_sitting_done(self, now: datetime) -> None:
        """Remember that today's planned window was used — unless this run is a carried-over sitting from another day."""
        idx = self.next_window_idx()
        if idx is not None and kv_get(self.conn, "crawl_window_date") == now.date().isoformat():
            with self.conn:
                kv_set(self.conn, "sitting_done", f"{now.date().isoformat()}:{idx}")

    def _window_idx_for(self, when: datetime) -> int:
        for idx, (start, end) in enumerate(self.windows):
            if _at(when.date(), start) <= when < _at(when.date(), end):
                return idx
        return 0

    def _restore_crawl(self, now: datetime | None = None) -> None:
        now = now or datetime.now(TZ)
        when = self.next_crawl_at()
        if when is None:
            self.plan_next_crawl(now)
            return
        if self.next_window_idx() is None or kv_get(self.conn, "crawl_window_date") is None:  # plan saved by v5
            self._set_next_crawl(when, self._window_idx_for(when))
        if when > now:
            if when.date() > now.date():
                # plan for a later day while today still has an unused window (old single-sitting plan, or windows
                # were added in .env): today's sitting must not be lost
                today, idx = next_sitting(now, self.windows, self._done_idx_today(now), self.rng)
                if today.date() == now.date():
                    log.info("План %s отложен: сегодня ещё есть окно — подход в %s", when.strftime("%d.%m %H:%M"), today.strftime("%H:%M"))
                    self._set_next_crawl(today, idx)
                    self._schedule_crawl(today)
                    return
            self._schedule_crawl(when)
        else:
            # missed while the service was down. Its window may still be open (a short outage): then run soon.
            # If the window has closed — yesterday's evening restored at 02:00 — the sitting is simply lost:
            # browsing happens only inside the windows, never "as soon as the service is back" (v9.11, decision #17).
            idx = self.next_window_idx()
            deadline = self.planned_deadline(when.date(), idx if idx is not None else self._window_idx_for(when))
            if deadline <= now:
                nxt = self.plan_next_crawl(now)
                log.info("Пропущенный подход (%s): его окно уже закрылось — следующий %s",
                         when.strftime("%d.%m %H:%M"), nxt.strftime("%d.%m %H:%M"))
                return
            soon = now + timedelta(minutes=self.rng.uniform(2, 5))
            log.info("Пропущенный подход (%s) — запускаю в %s", when.strftime("%d.%m %H:%M"), soon.strftime("%H:%M"))
            self._set_next_crawl(soon, idx)
            with self.conn:  # keep the planned day: the window we are catching up on is that day's
                kv_set(self.conn, "crawl_window_date", when.date().isoformat())
            self._schedule_crawl(soon)

    def plan_next_crawl(self, now: datetime | None = None) -> datetime:
        now = now or datetime.now(TZ)
        when, idx = next_sitting(now, self.windows, self._done_idx_today(now), self.rng)
        self._set_next_crawl(when, idx)
        self._schedule_crawl(when)
        return when

    def planned_deadline(self, day: date, idx: int) -> datetime:
        return sitting_deadline(day, self.windows, idx)

    def _planned_day(self, now: datetime) -> date:
        raw = kv_get(self.conn, "crawl_window_date")
        try:
            return date.fromisoformat(raw) if raw else now.date()
        except ValueError:
            return now.date()

    def _budget_share(self, now: datetime) -> int:
        used = repo.page_loads_today(self.conn)
        remaining = max(0, self.daily_cap() - used)
        return math.ceil(remaining * sitting_share(now, self.windows, self.window_weights, self.next_window_idx()))

    # -- jobs ----------------------------------------------------------------------

    async def backup_job(self) -> None:
        """Nightly copy of the database (see db.backup). Silent on success — a failure is worth an alert."""
        try:
            target = await asyncio.to_thread(dbmod.backup, self.s.db_path, self.s.backup_dir, self.s.backup_keep)
            kv_set(self.conn, "last_backup", f"{dbmod.utcnow()}|{target.name}")
        except Exception as e:
            log.exception("Резервная копия БД не создана")
            await self.alerter.send([health.Alert("backup_failed", f"⚠️ Не удалось сделать резервную копию БД: {e}")])

    def _with_own_db(self, fn: Callable[..., object], *args: object) -> object:
        """Run a blocking source job in the worker thread on its own connection: `fn(conn, settings, *args)`.

        `self.conn` belongs to the event-loop thread (the bot, the kv writes of the crawl job). Sharing it with a
        worker thread meant one thread's `with conn:` committed the other's open transaction (03.10, v9.44); like
        `_evaluate_pending` in bot/digest.py, a job gets a connection of its own and closes it.
        """
        conn = open_db(self.s.db_path)
        try:
            return fn(conn, self.s, *args)
        finally:
            conn.close()

    async def owen_job(self) -> None:
        """Weekly: new companies in the ОВЕН integrator catalogue become `new` company leads (no browser, no hh)."""
        from hh_scout.sources import owen

        try:
            new, total = await asyncio.to_thread(self._with_own_db, owen.refresh)
            kv_set(self.conn, "owen_last", f"{dbmod.utcnow()}|{total}|{new}")
        except Exception as e:  # noqa: BLE001
            log.exception("Каталог ОВЕН не обновился")
            await self.alerter.send([health.Alert("owen_failed", f"⚠️ Каталог интеграторов ОВЕН не прочитался: {e}")])

    async def zakupki_job(self) -> None:
        """Daily: completed 44-ФЗ automation procurements → their winners as `tender` company leads (decision #68).

        ~25 minutes at one request a minute, no browser; `run_job` writes kv `zakupki_last` itself. Runs inside the
        04–07 sitting window on a connection of its own (`_with_own_db`), and its writes are short autocommits between
        the requests — never a transaction around the network (03.10: one held across a minute-long gap was committed
        by the sitting's `with conn:` on the shared connection, and the job died on its own COMMIT; v9.44).
        """
        from hh_scout.sources import zakupki

        try:
            await asyncio.to_thread(self._with_own_db, zakupki.run_job)
        except Exception as e:  # noqa: BLE001
            log.exception("Реестр закупок не прочитался")
            await self.alerter.send([health.Alert("zakupki_failed", f"⚠️ Реестр закупок (zakupki.gov.ru) не прочитался: {e}")])

    async def discovery_job(self) -> None:
        """Daily: a few web searches for panel builders through the bridge (v9.41, decision #75) → `new` company leads.

        Minutes of bridge time per task; it waits for a running sitting to finish (the letters stage uses the same
        bridge) and gives up on the day after an hour.
        """
        from hh_scout.sources import web_discovery

        waited = 0
        while (self.crawl_lock.locked() or repo.running_run(self.conn)) and waited < DISCOVERY_WAIT_MAX_SEC:
            await asyncio.sleep(DISCOVERY_WAIT_STEP_SEC)
            waited += DISCOVERY_WAIT_STEP_SEC
        if self.crawl_lock.locked() or repo.running_run(self.conn):
            log.info("Поиск щитовиков: подход всё ещё идёт — сегодня пропускаю")
            return
        try:
            await asyncio.to_thread(self._with_own_db, web_discovery.run_job)
        except Exception as e:  # noqa: BLE001
            log.exception("Поиск щитовиков упал")
            await self.alerter.send([health.Alert("discovery_failed", f"⚠️ Поиск щитовиков через мост не удался: {e}")])

    async def digest_job(self) -> None:
        try:
            await self.send_digest()
        except Exception as e:  # noqa: BLE001
            log.exception("Дайджест упал")
            await self.notify(f"⚠️ Дайджест не отправлен: {e}")

    async def watchdog_job(self, now: datetime | None = None) -> list[health.Alert]:
        """Every 30 min: is the day going to plan? Alerts once per condition per day; re-plans if nothing is planned."""
        now = now or datetime.now(TZ)
        try:
            stale = repo.running_run(self.conn)
            stale_since = datetime.fromisoformat(stale["started_at"]) if stale and not self.crawl_lock.locked() else None
            alerts = health.schedule_checks(
                now, self.windows, repo.run_starts_today(self.conn), next_crawl_at=self.next_crawl_at(),
                crawl_running=self.crawl_lock.locked(), paused=self.paused(), page_loads_today=repo.page_loads_today(self.conn),
                stale_running_since=stale_since,
            )
            if any(a.key == "noplan" for a in alerts):
                self.plan_next_crawl(now)
            last_end = _at(now.date(), self.windows[-1][1]) + timedelta(minutes=health.WINDOW_GRACE_MIN)
            if (now >= last_end and not self.paused() and not self.crawl_lock.locked()
                    and not self.alerter.already_sent("day_summary", now.date())):
                t = repo.day_totals(self.conn, self.s.score_threshold)
                summary = health.day_summary_alert(
                    now, self.windows, repo.run_starts_today(self.conn), page_loads_today=t["page_loads"], daily_cap=self.daily_cap(),
                    new_vacancies=t["new_vacancies"], leads=t["leads"])
                if summary is not None:
                    alerts.append(summary)
                else:  # a full day is routine: remember it was tallied, tell nobody (the noon digest reports the work)
                    self.alerter.mark_sent("day_summary", now)
            await self.alerter.send(alerts, now)
        except Exception as e:  # noqa: BLE001
            log.exception("Сторож упал")
            await self.notify(f"⚠️ Сторож расписания упал: {e}")
            return []
        try:  # bookkeeping: a crawl thread writing a big batch may hold the lock past busy_timeout — journal only
            kv_set(self.conn, "watchdog_last", now.isoformat())
            if now.hour == 0 or kv_get(self.conn, "alerts_cleaned") != now.date().isoformat():
                self.alerter.forget_old(now.date())
                kv_set(self.conn, "alerts_cleaned", now.date().isoformat())
                kv_set(self.conn, "awaiting_reason", None)   # a 👎 reason nobody typed by the next day is dropped
        except sqlite3.OperationalError as e:
            log.warning("Сторож: отметка в kv не записана (%s), повторим через 30 мин", e)
        return alerts

    async def precheck_job(self, when: datetime) -> list[health.Alert]:
        """30 min before a sitting: Firefox/Marionette and the bridge must be up."""
        if self.paused():
            return []
        m_ok, b_ok = await asyncio.gather(asyncio.to_thread(self.probe_marionette), asyncio.to_thread(self.probe_bridge))
        alerts = health.precheck(when, marionette_ok=m_ok, bridge_ok=b_ok is True,
                                 bridge_error=b_ok if isinstance(b_ok, str) else "")
        await self.alerter.send(alerts)
        return alerts

    async def crawl_job(self, trigger: str = "schedule", manual_budget: int | None = None) -> CrawlReport | None:
        now = datetime.now(TZ)
        if trigger == "schedule" and self.paused():
            self._mark_sitting_done(now)
            when = self.plan_next_crawl(now)
            log.info("Подход пропущен: бот на паузе. Следующий: %s", when.strftime("%d.%m %H:%M"))
            return None
        if self.crawl_lock.locked():
            log.warning("Сбор уже идёт — новый не стартую")
            if trigger == "schedule":
                # The DateTrigger has fired and is gone: without a new plan the schedule would be dead until
                # the next restart, and the watchdog only re-plans when nothing is planned at all (v9.11).
                self._mark_sitting_done(now)
                when = self.plan_next_crawl(now)
                log.info("Плановый подход совпал с ручным — следующий %s", when.strftime("%d.%m %H:%M"))
            return None
        async with self.crawl_lock:
            budget = None if trigger == "schedule" else manual_budget
            deadline: datetime | None = None
            if trigger == "schedule":
                idx = self.next_window_idx()
                # The deadline belongs to the window this sitting was planned for — on its planned day. A sitting
                # carried over from yesterday therefore has a deadline in the past and is skipped (decision #17).
                deadline = self.planned_deadline(self._planned_day(now), idx if idx is not None else self._window_idx_for(now))
                self._mark_sitting_done(now)  # a restart mid-run must not plan this window again
                self._set_next_crawl(None, idx)
                if deadline <= now:  # e.g. restored long after the window closed: the night is for sleeping
                    when = self.plan_next_crawl(now)
                    log.info("Подход пропущен: окно уже закрылось (%s). Следующий: %s", f"{deadline:%d.%m %H:%M}", when.strftime("%d.%m %H:%M"))
                    return None
                budget = self._budget_share(now)
            else:
                deadline = now + timedelta(minutes=MANUAL_SITTING_MINUTES)
            start_note = (f"Начинаю сбор ({trigger}" + (f", до {budget} страниц" if budget is not None else "")
                          + (f", не позже {deadline:%H:%M}" if deadline else "") + ")")
            if trigger == "schedule":
                log.info("%s", start_note)  # quiet mode: a scheduled sitting is routine, the owner hears only about trouble
            else:
                note = "▶️ " + start_note + ". Листаю сериями по ~10 мин с паузами ~5 мин."
                if not in_window(now, self.windows):
                    note += f"\n⚠️ Сейчас не окно подхода ({_fmt_windows(self.windows)}) — листаю по вашей команде."
                await self.notify(note)
            try:
                report = await asyncio.to_thread(run_crawl, self.s, self.s.db_path, trigger, budget=budget, deadline=deadline)
            except Exception as e:  # noqa: BLE001
                log.exception("Прогон упал")
                await self.notify(f"❌ Сбор упал: {e}")
                report = None
        when = self.plan_next_crawl(datetime.now(TZ)) if trigger == "schedule" else self.next_crawl_at()
        if report is None:
            return None
        self.last_report = report
        text = report.as_text()
        if when is not None:
            text += f"\nСледующий подход: {when.strftime('%d.%m %H:%M')}"
        if report.browser_error and not report.blocked:   # a block is hh.ru's doing, not Firefox's (v9.35)
            text += "\nПроверьте, что Firefox запущен с --marionette."
        alerts_sent = 0
        try:
            alerts_sent = await self.alerter.send(health.analyze_report(report))
        except Exception as e:  # noqa: BLE001
            log.exception("Разбор отчёта упал: %s", e)
        # Quiet mode: /crawl always gets its report; a scheduled sitting reports only when something went wrong
        # and no alert with concrete advice has already covered it (one event — one message).
        if trigger != "schedule" or (not report.ok and alerts_sent == 0):
            await self.notify(text)
        if self.after_crawl is not None:
            try:
                await self.after_crawl()
            except Exception as e:  # noqa: BLE001
                log.exception("after_crawl упал")
                await self.notify(f"⚠️ Автозакрытие лидов не выполнено: {e}")
        return report

    async def trigger_manual_crawl(self, budget: int | None = None) -> None:
        """/crawl [N]: run now; N caps this run's page loads (default: everything left of today's cap)."""
        asyncio.create_task(self.crawl_job(trigger="manual", manual_budget=budget))
