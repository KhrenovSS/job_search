"""Select leads for a digest and record what was sent. Telegram I/O lives in bot/digest.py."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from hh_scout.config import Settings
from hh_scout.db import transaction
from hh_scout.llm import company_research
from hh_scout.pipeline import dedup, defense, repo
from hh_scout.pipeline.rows import contact_email, is_defense, needs_email

log = logging.getLogger(__name__)


def promote_floor(conn: sqlite3.Connection, settings: Settings) -> int:
    """The daily floor (decision #52): if fewer than `DAILY_LETTERS_FLOOR` leads went out in the last 24 hours,
    take the best below-threshold vacancies into the queue so the digest has something to write to.

    Runs right before the digest's scoring pass, so the same pass writes their letters. The company rules hold
    as for any lead: a company the owner answered or that already has a lead is skipped, one vacancy per company.
    Returns how many were taken.
    """
    if settings.daily_letters_floor <= 0:
        return 0
    since = repo.iso_utc(datetime.now(timezone.utc) - timedelta(hours=24))
    short = settings.daily_letters_floor - repo.leads_sent_since(conn, since)
    if short <= 0:
        return 0
    chosen: list[sqlite3.Row] = []
    links = repo.contact_links(conn)
    for row in repo.floor_candidates(conn, threshold=settings.score_threshold, min_total=settings.floor_min_total,
                                     min_role=settings.floor_min_role, lookback_days=settings.floor_lookback_days):
        if len(chosen) >= short:
            break
        # `exclude_self=False`: a row the owner already answered himself is not a candidate either
        if (dedup.answered_employer(conn, settings, row, exclude_self=False) is not None
                or dedup.covering_lead(conn, settings, row) is not None):
            continue
        if any(dedup.same_company(c, row, links, cross_kind=True) for c in chosen):   # one firm per batch, any kind (#84)
            continue
        chosen.append(row)
    if chosen:
        with transaction(conn):
            repo.promote_floor(conn, [int(r["id"]) for r in chosen])
        log.info("Дневной минимум %d не набран (%d за сутки) — добрано ниже порога: %s", settings.daily_letters_floor,
                 settings.daily_letters_floor - short, ", ".join(f"{r['hh_id']} ({r['total']})" for r in chosen))
    return len(chosen)


def _researched(conn: sqlite3.Connection, settings: Settings, row: sqlite3.Row) -> bool:
    """Whether the dossier has had its chance to find the company's address (v9.48): a lead the research limit has
    not reached yet keeps waiting — its e-mail may be one web read away."""
    if not settings.company_research_enabled or not row["employer_id"]:
        return True
    return company_research.cached(conn, row["employer_id"], settings.company_research_ttl_days) is not None


def skip_unreachable(conn: sqlite3.Connection, settings: Settings) -> int:
    """Catalogue companies with no e-mail leave the queue as `skipped/no_email` (decision #56).

    The letter writer applies the rule as it goes; this pass catches what it could not — a letter written before
    the rule existed, or a lead whose address the owner has since removed — right before a send. Returns how many.
    """
    rows = [r for r in repo.lead_queue(conn, settings.score_threshold, None, wait_bonus_max=settings.queue_wait_bonus_max)
            if needs_email(r) and not contact_email(r) and (r["letter"] or _researched(conn, settings, r))]
    if rows:
        with transaction(conn):
            for r in rows:
                repo.set_status(conn, r["hh_id"], "skipped", "no_email")
        log.info("Без e-mail из очереди убрано компаний каталога: %d (%s)", len(rows),
                 ", ".join(r["hh_id"] for r in rows[:10]))
    return len(rows)


def hold_stale(conn: sqlite3.Connection, settings: Settings) -> int:
    """Take out of the queue the hh.ru leads whose vacancy page is older than `DETAILS_STALE_DAYS` (v9.62,
    decision #93): they come back when a sitting has re-read the page. Called at every door to the chat."""
    with conn:
        held = repo.mark_stale_details(conn, settings.details_stale_days, settings.score_threshold)
    if held:
        log.info("Придержано до перечитывания страницы (старше %d дн.): %d", settings.details_stale_days, held)
    return held


def skip_defense(conn: sqlite3.Connection, settings: Settings) -> int:
    """Defence enterprises leave the queue right before a send (decision #72) — the send-side guard behind the name
    rule, the model flags and the dossier: a lead evaluated before the rule existed, a dossier researched after the
    letter, a word the owner has just added to the dictionary. Returns how many."""
    rows = []
    for r in repo.lead_queue(conn, settings.score_threshold, None, wait_bonus_max=settings.queue_wait_bonus_max):
        hit = defense.match(r["employer"])
        if hit:
            rows.append((r, defense.name_reason(hit)))
        elif is_defense(r):
            rows.append((r, "defense:dossier"))
    if rows:
        with transaction(conn):
            for r, reason in rows:
                repo.set_status(conn, r["hh_id"], "skipped", reason)
        log.info("Оборонка: из очереди перед отправкой убрано %d (%s)", len(rows),
                 ", ".join(f"{r['hh_id']} {reason}" for r, reason in rows[:10]))
    return len(rows)


def daily_quota_left(settings: Settings, sent_today: int) -> int | None:
    """How many more leads may go out today. `None` means no limit — the default since v9.14 (decision #54).

    `DIGEST_MAX_ITEMS` survives as a fuse: set it above zero and the old ceiling is back.
    """
    if settings.digest_max_items <= 0:
        return None
    return max(0, settings.digest_max_items - sent_today)


@dataclass
class DigestPlan:
    leads: list[sqlite3.Row]        # what is left of today's quota, best first by queue priority
    checked: int
    waiting: list[sqlite3.Row]      # the next ones in the queue, listed by name in the tail
    waiting_total: int = 0          # how many are waiting altogether
    sent_today: int = 0             # leads already delivered today by the instant sends (v9.8)


def plan_digest(conn: sqlite3.Connection, settings: Settings) -> DigestPlan:
    """The day's quota off the top of the lead queue, plus the tail that keeps waiting.

    The queue outlives the day on purpose (v9.1): a strong vacancy found tomorrow goes before a weak one that
    waited, and the weak one is not written off — it waits its turn or expires after `QUEUE_TTL_DAYS`.
    """
    dedup.dedupe_evaluated(conn, settings)  # one lead per company (writes skipped/duplicate_employer; idempotent)
    skip_unreachable(conn, settings)        # a catalogue company without an e-mail is no lead (decision #56)
    skip_defense(conn, settings)            # a defence enterprise is no lead (decision #72)
    hold_stale(conn, settings)              # a page read long ago is re-read first (decision #93)
    with conn:
        gone = repo.expire_queue(conn, settings.queue_ttl_days)
    if gone:
        log.info("Из очереди выбыло по сроку (%d дн.): %d", settings.queue_ttl_days, gone)
    # Since v9.8 leads go out right after every sitting, so by noon most of the quota is usually spent.
    # What is left here is the catch-up: leads whose letter was not ready in time, or that arrived while
    # the quota was momentarily full.
    sent_today = repo.leads_sent_today(conn)
    quota = daily_quota_left(settings, sent_today)
    leads = ([] if quota == 0 else
             repo.lead_queue(conn, settings.score_threshold, quota, wait_bonus_max=settings.queue_wait_bonus_max))
    waiting = repo.lead_queue(conn, settings.score_threshold, settings.digest_tail_items,
                              wait_bonus_max=settings.queue_wait_bonus_max, offset=len(leads))
    total = repo.queue_size(conn, settings.score_threshold)
    return DigestPlan(leads=leads, checked=repo.evaluations_since_last_digest(conn, daily_only=True),
                      waiting=waiting, waiting_total=max(0, total - len(leads)), sent_today=sent_today)


def open_digest(conn: sqlite3.Connection, checked: int, note: str | None = None) -> int:
    """Start a digest before the first message goes out, so every delivered lead can be recorded as it lands.

    v9.14: without a daily quota a send can be dozens of leads, and recording them all at the end meant that
    a Telegram error halfway through left the delivered ones in the queue — to be sent a second time.
    """
    with conn:
        return repo.create_digest(conn, 0, checked, note)


def record_sent_lead(conn: sqlite3.Connection, digest_id: int, position: int, row: sqlite3.Row,
                     card_message_id: int | None, letter_message_id: int | None = None) -> None:
    """Mark one lead delivered (`repo.add_digest_item` also moves the vacancy to `sent`)."""
    with conn:
        repo.add_digest_item(conn, digest_id, row["id"], position, card_message_id, letter_message_id)


def close_digest(conn: sqlite3.Connection, settings: Settings, digest_id: int, checked: int,
                 reject: bool = True) -> int:
    """Finish a digest: store how many leads it carried and (unless `reject=False`) write off what is below
    the threshold. `reject=False` is for instant sends between digests — the noon digest owns that cleanup.

    The count is read back from `digest_items`, not passed in, so a send cut short is recorded for what it
    really delivered. Returns that number.
    """
    with conn:
        count = repo.digest_item_count(conn, digest_id)
        repo.update_digest_count(conn, digest_id, count)
        rejected = repo.reject_below(conn, settings.score_threshold) if reject else 0
    log.info("Дайджест #%d: отправлено %d, отклонено ниже порога %d, проверено %d", digest_id, count, rejected, checked)
    return count


def finalize_digest(conn: sqlite3.Connection, settings: Settings, sent: list[tuple],
                    checked: int, note: str | None = None, reject: bool = True) -> int:
    """Record a whole digest at once — for sends short enough that nothing can break in the middle
    (`/letter`, the first-start preview). Long sends use open_digest/record_sent_lead/close_digest.

    `sent` items are (row, card_message_id) or (row, card_message_id, letter_message_id).
    """
    digest_id = open_digest(conn, checked, note)
    for pos, item in enumerate(sent, 1):
        row, msg_id = item[0], item[1]
        letter_id = item[2] if len(item) > 2 else None
        record_sent_lead(conn, digest_id, pos, row, msg_id, letter_id)
    close_digest(conn, settings, digest_id, checked, reject)
    return digest_id


def record_manual_letter(conn: sqlite3.Connection, settings: Settings, row: sqlite3.Row,
                         card_message_id: int | None, letter_message_id: int | None) -> None:
    """`/letter <id>` on a lead still in the queue: the owner now holds its card and letter, so it is a sent lead
    like any other — closable with «✅ Написал», counted by /stats, and never delivered a second time (v9.11).
    """
    if row["status"] != "evaluated":
        return
    finalize_digest(conn, settings, [(row, card_message_id, letter_message_id)], checked=0,
                    note="manual:/letter", reject=False)


def mark_previewed_as_sent(conn: sqlite3.Connection, settings: Settings, note: str) -> int:
    """First-start helper: leads the owner already saw as previews must not be re-sent."""
    leads = repo.evaluated_leads(conn, settings.score_threshold)
    if not leads:
        return 0
    finalize_digest(conn, settings, [(r, None) for r in leads], checked=repo.evaluations_since_last_digest(conn), note=note)
    return len(leads)
