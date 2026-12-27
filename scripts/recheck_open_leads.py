#!/usr/bin/env python
"""One-off: re-read the vacancy pages of the lead cards still open in the chat and fold the ones that are gone.

A card sent after a long pause (the bridge outage of December 2026) may point to a vacancy that is already in the
archive: the owner opens it and finds nothing to answer. This walks the open hh.ru cards whose page was read more
than `--min-age-days` ago, in the same bursts and pauses as a sitting; its pages count against the daily cap (a
`runs` row). An archived vacancy → the card collapses to «⌛ Устарело … · вакансия в архиве» and its letter is
deleted (`closed_stale`, reason `archived`); an open one gets a fresh `details_at`. New leads are covered by the
stale-page rule itself (v9.62, decision #93) — this is for cards that went out before it.

Browser rules apply: ONE Marionette session, so the service must not be collecting
(`bash scripts/svc.sh status` → «сбор идёт: нет»); the script refuses to start otherwise. Read-only on hh.ru.

    .venv/bin/python scripts/recheck_open_leads.py [--min-age-days 1] [--budget N] [--until ЧЧ:ММ] [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import random
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from hh_scout.browser import pacing                                                     # noqa: E402
from hh_scout.browser.bursts import run_in_bursts                                       # noqa: E402
from hh_scout.browser.hh_pages import (PageFormatError, looks_like_vacancy_page, parse_vacancy,   # noqa: E402
                                       redirect_host, vacancy_url)
from hh_scout.browser.session import BrowserSession, HHBlocked, PageIncomplete, WindowRegistry     # noqa: E402
from hh_scout.config import TZ, load_settings                                               # noqa: E402
from hh_scout.db import open_db, utcnow                                                 # noqa: E402
from hh_scout.logging_setup import setup_logging                                        # noqa: E402
from hh_scout.pipeline import repo                                                      # noqa: E402
from hh_scout.pipeline.budget import daily_cap                                          # noqa: E402

log = logging.getLogger("recheck_open_leads")


def stale_open_leads(conn, min_age_days: float) -> list:
    """Open hh.ru cards (vacancies and companies found through a vacancy) whose page is older than `min_age_days`."""
    rows = conn.execute(
        """SELECT v.id, v.hh_id, v.title, v.employer, v.lead_kind, COALESCE(v.details_at, v.first_seen_at) AS read_at
             FROM vacancies v
            WHERE v.site = 'hh' AND v.status = 'sent' AND v.raw_json IS NOT NULL
              AND EXISTS (SELECT 1 FROM digest_items di WHERE di.vacancy_id = v.id)
              AND COALESCE(v.details_at, v.first_seen_at) < datetime('now', ?)
            ORDER BY read_at""", (f"-{float(min_age_days)} days",)).fetchall()
    return [r for r in rows if repo.is_lead_open(conn, r["id"])]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--min-age-days", type=float, default=1.0, help="перечитывать страницы старше стольких суток (по умолчанию 1)")
    ap.add_argument("--budget", type=int, default=None, help="потолок загрузок страниц (по умолчанию — сколько карточек, не больше остатка дня)")
    ap.add_argument("--until", default=None, metavar="ЧЧ:ММ",
                    help="не открывать новых страниц после этого местного времени (чтобы не занять браузер к плановому подходу)")
    ap.add_argument("--dry-run", action="store_true", help="только показать, что было бы перечитано")
    args = ap.parse_args()
    settings = load_settings()
    setup_logging(settings.log_level)
    conn = open_db(settings.db_path)
    todo = stale_open_leads(conn, args.min_age_days)
    log.info("Открытых карточек hh со страницей старше %.1f сут.: %d", args.min_age_days, len(todo))
    if args.dry_run or not todo:
        for r in todo:
            log.info("  %s · %s · %s (страница от %s)", r["hh_id"], r["employer"], r["title"][:50], r["read_at"][:10])
        return 0
    if repo.running_run(conn):
        log.error("Сейчас идёт сбор (runs.status='running') — Marionette держит одну сессию. Дождитесь конца подхода.")
        return 2
    used, cap = repo.page_loads_today(conn), daily_cap(conn, settings)
    budget = max(0, min(args.budget if args.budget is not None else len(todo), cap - used))
    log.info("Загрузок сегодня уже %d из %d, бюджет на перечитывание %d", used, cap, budget)
    if budget == 0:
        log.error("Дневной лимит загрузок исчерпан — перечитывание подождёт завтра")
        return 1

    queue = list(todo)
    gone: list[tuple[int, str]] = []          # (vacancy id, reason) to fold in the chat
    counts = {"open": 0, "archived": 0, "applied": 0, "unread": 0}

    def step(session: BrowserSession) -> bool:
        if not queue:
            return False
        row = queue.pop(0)
        try:
            detail = parse_vacancy(session.open(vacancy_url(row["hh_id"])))
        except PageIncomplete as e:
            log.warning("Вакансия %s: %s — пропускаю", row["hh_id"], e)
            counts["unread"] += 1
            return bool(queue)
        except HHBlocked as e:
            if not redirect_host(e.url) and not looks_like_vacancy_page(e.title):
                raise    # neither a redirect nor a vacancy title: a captcha or a login page — stop
            log.warning("Вакансия %s: страница без данных (%r) — пропускаю, карточка остаётся", row["hh_id"], e.title)
            counts["unread"] += 1
            return bool(queue)
        except PageFormatError as e:
            log.warning("Вакансия %s: %s — пропускаю, карточка остаётся", row["hh_id"], e)
            counts["unread"] += 1
            return bool(queue)
        with conn:
            conn.execute("UPDATE vacancies SET details_at = ?, applied = MAX(applied, ?) WHERE id = ?",
                         (utcnow(), int(detail.applied), row["id"]))
        if detail.archived or detail.closed_for_applicants or detail.no_access:
            gone.append((row["id"], "archived"))
            counts["archived"] += 1
        elif detail.applied:
            counts["applied"] += 1    # the service folds it as «откликнулся на hh.ru» after its next sitting
        else:
            counts["open"] += 1
        log.info("Вакансия %s «%s» (%s) → %s", row["hh_id"], row["title"][:50], row["employer"],
                 "в архиве" if detail.archived else "нет доступа" if detail.no_access else "уже есть отклик" if detail.applied else "открыта")
        return bool(queue)

    until = None
    if args.until:
        hh, mm = (int(x) for x in args.until.split(":"))
        until = datetime.now(TZ).replace(hour=hh, minute=mm, second=0, microsecond=0)

    def should_stop() -> bool:
        return until is not None and datetime.now(TZ) >= until

    run_id = repo.start_run(conn, "manual")
    rng = random.Random()
    registry = WindowRegistry(conn, reap=True)
    loads, status, error = 0, "ok", None

    def after_burst(bs) -> None:
        nonlocal loads
        loads = bs.page_loads
        repo.update_run(conn, run_id, page_loads=loads)

    try:
        bs = run_in_bursts(step, session_factory=lambda b: BrowserSession(settings, page_budget=b, rng=rng, registry=registry),
                           budget=budget, policy=pacing.policy_from_settings(settings), rng=rng, after_burst=after_burst,
                           should_stop=should_stop, label="перечитывание")
        loads = bs.page_loads
    except Exception as e:  # noqa: BLE001 — whatever was read is still folded and counted
        status, error = "failed", str(e)[:500]
        log.error("Перечитывание остановлено: %s", e)
    repo.finish_run(conn, run_id, status, error=error, page_loads=loads)

    folded = asyncio.run(_fold(settings, conn, gone)) if gone else 0
    log.info("Готово: страниц %d · открыты %d · в архиве %d (свернуто карточек %d) · уже с откликом %d · не прочитано %d · "
             "осталось непроверенных %d", loads, counts["open"], counts["archived"], folded, counts["applied"],
             counts["unread"], len(queue))
    return 0 if status == "ok" else 1


async def _fold(settings, conn, gone: list[tuple[int, str]]) -> int:
    from hh_scout.bot.app import create_bot
    from hh_scout.bot.lead_actions import BULK_PAUSE_S, collapse_lead

    bot = create_bot(settings)
    n = 0
    try:
        for vacancy_id, reason in gone:
            if n:
                await asyncio.sleep(BULK_PAUSE_S)
            if await collapse_lead(bot, conn, settings.tg_owner_chat_id, vacancy_id, "closed_stale", reason):
                n += 1
    finally:
        await bot.session.close()
    return n


if __name__ == "__main__":
    raise SystemExit(main())
