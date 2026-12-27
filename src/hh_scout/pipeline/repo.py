"""Thin DAO over SQLite for the pipeline. SQL only — the analytics over these rows live in `pipeline/outcomes.py`."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime, time, timedelta, timezone
from typing import Any

from hh_scout.browser.hh_pages import VacancyCard, VacancyDetail
from hh_scout.config import KIND_PRIORITY_BONUS, TZ
from hh_scout.db import utcnow
from hh_scout.pipeline import defense
from hh_scout.pipeline.contacts import contact_keys
from hh_scout.hh.salary import normalize


def iso_utc(when: datetime) -> str:
    """An aware datetime as the ISO text every timestamp column is compared with (UTC, no microseconds).

    SQLite compares ISO strings as text: a Moscow-local `…+03:00` next to stored `…+00:00` values is off by
    three hours, silently (v9.11).
    """
    return when.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _ago(days: float) -> str:
    return iso_utc(datetime.now(timezone.utc) - timedelta(days=days))


def _today_start_utc() -> str:
    return iso_utc(datetime.combine(datetime.now(TZ).date(), time(0, 0), tzinfo=TZ))


# --- vacancies ------------------------------------------------------------------

def vacancy_exists(conn: sqlite3.Connection, hh_id: str) -> bool:
    return conn.execute("SELECT 1 FROM vacancies WHERE hh_id = ?", (hh_id,)).fetchone() is not None


def insert_card(conn: sqlite3.Connection, card: VacancyCard, source: str, search_pass: str,
                lead_kind: str = "vacancy", *, seen_in_search: bool = True) -> bool:
    """Insert a freshly seen vacancy. Returns False if it was already known — then only the «still open» mark is
    refreshed (`last_seen_at`, v9.59), and only for a card the search showed (`seen_in_search`): the list of the
    owner's responses shows closed vacancies too.

    `lead_kind='company'` (v9.13): the card comes from a company channel — the vacancy is the way to see the
    company, the lead is the company. A card already known as a vacancy lead keeps its kind.
    """
    if vacancy_exists(conn, card.hh_id):
        if card.applied:
            mark_applied(conn, card.hh_id, has_chat=False)
        if seen_in_search and not card.archived:
            # v9.59 (decision #88): the vacancy is still open. `updated_at` stays — the daily gates read it.
            conn.execute("UPDATE vacancies SET last_seen_at = ?, published_last = COALESCE(?, published_last) WHERE hh_id = ?",
                         (utcnow(), card.published_at, card.hh_id))
        return False
    sal = normalize(card.compensation)
    now = utcnow()
    status, reason = ("new", None)
    if card.applied:
        status, reason = ("skipped", "applied")
    elif card.archived:
        status, reason = ("skipped", "archived")
    conn.execute(
        """INSERT INTO vacancies(hh_id, title, employer, employer_id, url, area_name, area_path, work_format, employment,
                                 accept_temporary, civil_law_contracts,
                                 salary_from, salary_to, salary_raw, published_at, source, search_pass, lead_kind,
                                 status, skip_reason, applied, first_seen_at, updated_at, last_seen_at, published_last)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (card.hh_id, card.title, card.employer, card.employer_id, card.url, card.area_name, card.area_path, card.work_format,
         card.employment, int(card.accept_temporary), _contracts_json(card.civil_law_contracts),
         sal.from_net, sal.to_net, json.dumps(card.compensation, ensure_ascii=False) if card.compensation else None,
         card.published_at, source, search_pass, lead_kind, status, reason, int(card.applied), now, now, now,
         card.published_at),
    )
    return True


# --- company leads from the ОВЕН integrator catalogue (v9.13) ------------------------------------

OWEN_PASS = "owen_si"
# Partner status decides who gets a letter first: a gold partner runs ОВЕН projects all year round.
_OWEN_STATUS_RANK = {"Золотой": 0, "Серебряный": 1, "Авторизованный": 2, "Без партнерства": 3}


def insert_integrator(conn: sqlite3.Connection, card: "IntegratorCard") -> bool:
    """A catalogue entry as a `new` company lead: `site='owen'`, `hh_id='owen:<tag_id>'`, `employer_id` the same key
    (so the dossier cache and the card's «О компании» line work unchanged). False if already known."""
    if vacancy_exists(conn, card.ext_id):
        return False
    now = utcnow()
    raw = {"description": card.description, "industries": list(card.industries), "status": card.status,
           "projects_url": card.projects_url, "site": card.site, "emails": list(card.emails), "phones": list(card.phones),
           "address": card.address, "region": card.region}
    hit = defense.match(card.name)   # a defence enterprise in the catalogue is stored, but never admitted (decision #72)
    status, reason = ("skipped", defense.name_reason(hit)) if hit else ("new", None)
    conn.execute(
        """INSERT INTO vacancies(hh_id, site, lead_kind, title, employer, employer_id, url, area_name, work_format, employment,
                                 published_at, source, search_pass, raw_json, status, skip_reason, applied, first_seen_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (card.ext_id, "owen", "company", f"Системный интегратор ОВЕН ({card.status})", card.name, card.ext_id,
         card.site or card.projects_url or "https://owen.ru/spisok_sistemnih_integratorov", card.city, "unknown", "unknown",
         now, "owen_catalog", OWEN_PASS, json.dumps(raw, ensure_ascii=False), status, reason, 0, now, now),
    )
    record_contacts(conn, card.ext_id, emails=card.emails, urls=[card.site])
    return True


def owen_totals(conn: sqlite3.Connection) -> dict[str, int]:
    """Catalogue companies by stage, for /status: waiting for admission, in the pipeline, sent."""
    return site_totals(conn, "owen")


def site_totals(conn: sqlite3.Connection, site: str) -> dict[str, int]:
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM vacancies WHERE site = ? GROUP BY status", (site,)).fetchall()
    by = {r["status"]: int(r["n"]) for r in rows}
    return {"total": sum(by.values()), "waiting": by.get("new", 0), "sent": by.get("sent", 0)}


# --- company leads found by searching the web (v9.41, decision #75) ------------------------------

DISCOVERY_PASS = "discovery"


def domain_known(conn: sqlite3.Connection, domain: str) -> bool:
    """Whether any employer — hh.ru, catalogue, portal, procurement — already carries this site's domain."""
    return conn.execute("SELECT 1 FROM employer_contacts WHERE kind = 'domain' AND value = ? LIMIT 1",
                        (domain,)).fetchone() is not None


def insert_discovered(conn: sqlite3.Connection, card: "DiscoveredCard") -> bool:
    """A company the web search found as a `new` lead of channel `discovery`: `site='web'`, `hh_id` and `employer_id`
    = `web:<domain>`. No `status` key in raw_json on purpose (the card prints any as «партнёр ОВЕН»). False if known."""
    if vacancy_exists(conn, card.ext_id):
        return False
    now = utcnow()
    raw = {"description": card.what_they_do, "site": card.website, "emails": list(card.emails), "city": card.city,
           "region": card.region, "inn": card.inn, "evidence_url": card.evidence_url, "query": card.query}
    hit = defense.match(card.name)
    status, reason = ("skipped", defense.name_reason(hit)) if hit else ("new", None)
    conn.execute(
        """INSERT INTO vacancies(hh_id, site, lead_kind, title, employer, employer_id, url, area_name, work_format, employment,
                                 published_at, source, search_pass, raw_json, status, skip_reason, applied, first_seen_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (card.ext_id, "web", "company", "Сборка шкафов и щитов (найдена поиском)", card.name, card.ext_id, card.website,
         card.city or card.region, "unknown", "unknown", now, SOURCE_PREFIX_DISCOVERY + card.query[:80], DISCOVERY_PASS,
         json.dumps(raw, ensure_ascii=False), status, reason, 0, now, now),
    )
    record_contacts(conn, card.ext_id, emails=card.emails, urls=[card.website])
    return True


SOURCE_PREFIX_DISCOVERY = "discovery:"


PANEL_PASS = "panel"          # the hh.ru channel of panel builders (`collector.PASS_PANEL`)
PLANT_PASS = "plant"          # v9.15: companies that run automation, found through a closed non-programmer card
PLANT_POOL = "plant_pool"     # skip_reason of a pooled card: inert for every stage until `admit_plant_leads`


def move_to_plant_pool(conn: sqlite3.Connection, vacancy_id: int) -> None:
    """A closed card becomes the company's `plant` lead-in-waiting: same row, other kind and channel."""
    conn.execute("UPDATE vacancies SET status = 'skipped', skip_reason = ?, lead_kind = 'company', search_pass = ?, "
                 "updated_at = ? WHERE id = ?", (PLANT_POOL, PLANT_PASS, utcnow(), vacancy_id))


def plant_row_exists(conn: sqlite3.Connection, employer_id: str | None, employer: str | None) -> bool:
    """Whether this employer already has a `plant` row in any status — one company, one plant lead."""
    if employer_id is None and not employer:
        return False
    sql = f"SELECT 1 FROM vacancies v WHERE v.search_pass = ? AND {same_employer_sql('v')} LIMIT 1"
    return conn.execute(sql, [PLANT_PASS] + same_employer_params(employer_id, employer)).fetchone() is not None


def delete_evaluation(conn: sqlite3.Connection, vacancy_id: int) -> None:
    conn.execute("DELETE FROM evaluations WHERE vacancy_id = ?", (vacancy_id,))


def admit_plant_leads(conn: sqlite3.Connection, per_day: int) -> list[sqlite3.Row]:
    """Let up to `per_day` pooled plant companies queue for a vacancy page today (`skipped/plant_pool` → `to_fetch`,
    triage priority 3), newest first. A row that already carries its page (`raw_json`, pooled by the evaluator, v9.19)
    goes straight to `prefiltered` — the page is not loaded twice. Returns the admitted rows so the caller can drop
    those already covered."""
    if per_day <= 0:
        return []
    already = int(conn.execute(
        "SELECT COUNT(*) FROM vacancies WHERE search_pass = ? AND skip_reason IS NOT ? AND updated_at >= ?",
        (PLANT_PASS, PLANT_POOL, _today_start_utc())).fetchone()[0])
    room = per_day - already
    if room <= 0:
        return []
    rows = conn.execute(
        "SELECT * FROM vacancies WHERE search_pass = ? AND status = 'skipped' AND skip_reason = ? "
        "ORDER BY first_seen_at DESC, id DESC LIMIT ?", (PLANT_PASS, PLANT_POOL, room)).fetchall()
    now = utcnow()
    for r in rows:
        status = "prefiltered" if r["raw_json"] else "to_fetch"
        conn.execute("UPDATE vacancies SET status = ?, skip_reason = NULL, triage_priority = 3, updated_at = ? "
                     "WHERE id = ?", (status, now, r["id"]))
    return rows


def plant_totals(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT status, skip_reason, COUNT(*) AS n FROM vacancies WHERE search_pass = ? GROUP BY 1, 2",
                        (PLANT_PASS,)).fetchall()
    out = {"pool": 0, "to_fetch": 0, "sent": 0, "total": 0}
    for r in rows:
        out["total"] += int(r["n"])
        if r["status"] == "skipped" and r["skip_reason"] == PLANT_POOL:
            out["pool"] += int(r["n"])
        elif r["status"] in out:
            out[r["status"]] += int(r["n"])
    return out


def admit_company_leads(conn: sqlite3.Connection, per_day: int, search_pass: str = OWEN_PASS) -> list[sqlite3.Row]:
    """Let up to `per_day` catalogue companies into evaluation today (`new` → `prefiltered`), best partners first.
    Returns the admitted rows (`id`), so the caller can run the company-dedup over them (v9.22).

    The catalogue arrives all at once; without a daily gate 230 companies would enter the queue in one evening
    and push every vacancy lead behind them for days. `updated_at` moves on admission, which is how "today's"
    admissions are counted.
    """
    if per_day <= 0:
        return []
    already = int(conn.execute(
        "SELECT COUNT(*) FROM vacancies WHERE search_pass = ? AND status != 'new' AND updated_at >= ?",
        (search_pass, _today_start_utc())).fetchone()[0])
    room = per_day - already
    if room <= 0:
        return []
    rank = " ".join(f"WHEN '{k}' THEN {v}" for k, v in _OWEN_STATUS_RANK.items())
    rows = conn.execute(
        f"""SELECT id FROM vacancies WHERE search_pass = ? AND status = 'new'
             ORDER BY CASE json_extract(raw_json, '$.status') {rank} ELSE 9 END,
                      (json_extract(raw_json, '$.site') IS NULL),
                      (json_extract(raw_json, '$.emails') IS NULL OR json_array_length(raw_json, '$.emails') = 0), id
             LIMIT ?""", (search_pass, room)).fetchall()
    now = utcnow()
    for r in rows:
        conn.execute("UPDATE vacancies SET status = 'prefiltered', updated_at = ? WHERE id = ?", (now, r["id"]))
    return rows


def insert_order(conn: sqlite3.Connection, order: "OrderCard") -> bool:
    """Insert a profi.ru order as a `prefiltered` row (full text is already in the feed card). False if known."""
    if vacancy_exists(conn, order.ext_id):
        return False
    now = utcnow()
    raw = {"description": order.description, "budget": order.budget_text, "when": order.when, "client": order.client,
           "posted": order.posted_text, "work_format": order.work_format, "city": order.city, "site": "profi"}
    salary_raw = {"profi_budget": order.budget_text, "from": order.budget_from, "to": order.budget_to,
                  "currencyCode": "RUR", "gross": False, "mode": "PROJECT"} if order.budget_text else None
    conn.execute(
        """INSERT INTO vacancies(hh_id, site, title, employer, url, area_name, work_format, employment,
                                 salary_from, salary_to, salary_raw, published_at, source, search_pass, raw_json,
                                 status, skip_reason, applied, first_seen_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (order.ext_id, "profi", order.title, order.client or "частный заказчик", order.url, order.city, order.work_format,
         "project", order.budget_from, order.budget_to, json.dumps(salary_raw, ensure_ascii=False) if salary_raw else None,
         order.published_at or now, "profi", "profi", json.dumps(raw, ensure_ascii=False), "prefiltered", None, 0, now, now),
    )
    return True


def count_site(conn: sqlite3.Connection, site: str) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM vacancies WHERE site = ?", (site,)).fetchone()[0])


def record_negotiation(conn: sqlite3.Connection, vacancy_id: int, state: str | None, has_messages: bool) -> bool:
    """Append a conversation event, but only when something actually changed (decision #48).

    The sync re-reads the same list three times a day; without this check the history would be 180 identical
    rows a day. Returns True when a row was appended.
    """
    last = conn.execute(
        "SELECT state, has_messages FROM negotiation_events WHERE vacancy_id = ? ORDER BY id DESC LIMIT 1",
        (vacancy_id,)).fetchone()
    if last is not None and (last["state"] or "") == (state or "") and bool(last["has_messages"]) == bool(has_messages):
        return False
    conn.execute("INSERT INTO negotiation_events(vacancy_id, state, has_messages, seen_at) VALUES (?,?,?,?)",
                 (vacancy_id, state, int(has_messages), utcnow()))
    return True


# Statuses a vacancy can still be in before it is a lead; an owner's own response ends that journey.
_PRE_LEAD = ("new", "triage", "to_fetch", "prefiltered", "evaluated")


def mark_applied(conn: sqlite3.Connection, hh_id: str, *, has_chat: bool, state: str | None = None,
                 title: str | None = None, employer: str | None = None, url: str | None = None) -> None:
    """Flag a vacancy the owner already responded to; creates a stub row if unknown.

    `state` is hh's own view of the conversation (RESPONSE / INTERVIEW / DISCARD) — the only place the
    method learns whether an offer led anywhere. The latest state wins, but a missing one never erases
    a state we already knew: a page that failed to parse must not look like "nothing happened".

    `updated_at` moves only when something changed: the sync re-reads the same list three times a day, and a
    row touched every time looked like "the owner answered today" to `employer_responded` — forever (v9.11).
    """
    now = utcnow()
    row = conn.execute("SELECT id, applied, has_chat, negotiation_state, status FROM vacancies WHERE hh_id = ?",
                       (hh_id,)).fetchone()
    if row is not None:
        changed = (not row["applied"] or (has_chat and not row["has_chat"])
                   or (state is not None and state != row["negotiation_state"]) or row["status"] in _PRE_LEAD)
        if changed:
            conn.execute(
                """UPDATE vacancies SET applied = 1, has_chat = MAX(has_chat, ?),
                          negotiation_state = COALESCE(?, negotiation_state),
                          negotiation_seen_at = CASE WHEN ? IS NULL THEN negotiation_seen_at ELSE ? END,
                          updated_at = ?,
                          status = CASE WHEN status IN ('new', 'triage', 'to_fetch', 'prefiltered', 'evaluated')
                                        THEN 'skipped' ELSE status END,
                          skip_reason = CASE WHEN status IN ('new', 'triage', 'to_fetch', 'prefiltered', 'evaluated')
                                             THEN 'applied' ELSE skip_reason END
                   WHERE hh_id = ?""",
                (int(has_chat), state, state, now, now, hh_id),
            )
        vacancy_id = int(row["id"])
    else:
        cur = conn.execute(
            """INSERT INTO vacancies(hh_id, title, employer, url, source, search_pass, status, skip_reason,
                                     applied, has_chat, negotiation_state, negotiation_seen_at, first_seen_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (hh_id, title or "(отклик)", employer, url or f"https://hh.ru/vacancy/{hh_id}", "negotiations",
             "negotiations", "skipped", "applied", 1, int(has_chat), state, now if state else None, now, now),
        )
        vacancy_id = int(cur.lastrowid)
    # The snapshot above keeps only the latest state; the history is what "time to answer" is computed from.
    record_negotiation(conn, vacancy_id, state, has_chat)


def set_status(conn: sqlite3.Connection, hh_id: str, status: str, reason: str | None = None) -> None:
    conn.execute(
        "UPDATE vacancies SET status = ?, skip_reason = ?, updated_at = ? WHERE hh_id = ?",
        (status, reason, utcnow(), hh_id),
    )


def to_company_channel(conn: sqlite3.Connection, hh_id: str, channel: str) -> None:
    """A vacancy-pass card whose title names a company channel's trade becomes that channel's company card (v9.47)."""
    conn.execute("UPDATE vacancies SET lead_kind = 'company', search_pass = ?, updated_at = ? WHERE hh_id = ?",
                 (channel, utcnow(), hh_id))


def save_triage(conn: sqlite3.Connection, hh_id: str, *, open_it: bool, priority: int, note: str) -> None:
    status, reason = ("to_fetch", None) if open_it else ("skipped", "triage")
    conn.execute(
        "UPDATE vacancies SET status = ?, skip_reason = ?, triage_priority = ?, triage_note = ?, updated_at = ? WHERE hh_id = ?",
        (status, reason, priority, note[:200], utcnow(), hh_id),
    )


DETAIL_KEYS = ("vacancyId", "name", "description", "keySkills", "compensation", "workFormats", "employmentForm",
               "area", "status", "publicationDate", "workExperience", "workScheduleByDays", "workingHours",
               "closedForApplicants", "userLabels", "civilLawContracts")


def trim_vacancy_view(raw: dict[str, Any]) -> dict[str, Any]:
    out = {k: raw.get(k) for k in DETAIL_KEYS if k in raw}
    company = raw.get("company") if isinstance(raw.get("company"), dict) else {}
    out["company"] = {k: company.get(k) for k in ("id", "name", "visibleName", "@trusted", "companySiteUrl") if k in company}
    addr = raw.get("address") if isinstance(raw.get("address"), dict) else {}
    out["address"] = {k: addr.get(k) for k in ("city", "street", "building", "displayName") if k in addr}
    return out


def _contracts_json(values: tuple[str, ...]) -> str | None:
    """hh's `civilLawContracts` as stored text; None keeps whatever an earlier page already saw."""
    return json.dumps(list(values), ensure_ascii=False) if values else None


def save_details(conn: sqlite3.Connection, detail: VacancyDetail) -> str:
    """Store a fetched vacancy page; returns the resulting status."""
    if detail.applied:
        status, reason = "skipped", "applied"
    elif detail.archived:
        status, reason = "skipped", "archived"
    elif detail.closed_for_applicants:   # still published, but hh.ru takes no responses (decision #98)
        status, reason = "skipped", "closed_for_applicants"
    elif detail.no_access:   # a blank page carries no archive flag, yet the vacancy is gone (decision #99)
        status, reason = "skipped", "no_access"
    else:
        status, reason = "prefiltered", None
    sal = normalize(detail.compensation)
    conn.execute(
        """UPDATE vacancies SET raw_json = ?, title = COALESCE(NULLIF(?, ''), title), employer = COALESCE(?, employer),
                  employer_id = COALESCE(?, employer_id),
                  area_name = COALESCE(?, area_name), area_path = COALESCE(?, area_path), work_format = ?, employment = ?,
                  accept_temporary = MAX(accept_temporary, ?),
                  civil_law_contracts = COALESCE(?, civil_law_contracts),
                  salary_from = ?, salary_to = ?, salary_raw = COALESCE(?, salary_raw),
                  applied = MAX(applied, ?), status = ?, skip_reason = ?, updated_at = ?, details_at = ?, recheck = 0
           WHERE hh_id = ?""",
        (json.dumps(trim_vacancy_view(detail.raw), ensure_ascii=False), detail.title, detail.employer, detail.employer_id, detail.area_name,
         detail.area_path, detail.work_format, detail.employment,
         int(detail.accept_temporary), _contracts_json(detail.civil_law_contracts), sal.from_net, sal.to_net,
         json.dumps(detail.compensation, ensure_ascii=False) if detail.compensation else None,
         int(detail.applied), status, reason, utcnow(), utcnow(), detail.hh_id),
    )
    company = detail.raw.get("company") if isinstance(detail.raw.get("company"), dict) else {}
    record_contacts(conn, detail.employer_id, urls=[company.get("companySiteUrl")])
    return status


# --- blocked regions (decision #65) ----------------------------------------------------------

REGION_PREFIX = "region:"
# Statuses a blocked-region row is withdrawn from: everything on its way to a letter, plus the plant pool.
_REGION_LIVE_STATUSES = ("new", "triage", "to_fetch", "prefiltered", "evaluated", "evaluation_failed")


def skip_blocked_regions(conn: sqlite3.Connection, blocked: dict[int, str]) -> dict[str, int]:
    """Withdraw hh.ru rows lying in a blocked region — by `area_path`, never by city name.

    Rows still in flight (and the plant pool, `skipped/plant_pool`) become `skipped/region:<name>`; a row already
    written off by score (`rejected` without `skip_reason`) only gets the reason, so the daily floor and `--readmit`
    leave it alone. `sent` rows are history and stay. Returns {region name: rows withdrawn}.
    """
    now = utcnow()
    out: dict[str, int] = {}
    placeholders = ",".join("?" * len(_REGION_LIVE_STATUSES))
    for area_id, name in blocked.items():
        like = f"%.{area_id}.%"
        reason = REGION_PREFIX + name
        cur = conn.execute(
            f"""UPDATE vacancies SET status = 'skipped', skip_reason = ?, updated_at = ?
                WHERE site = 'hh' AND area_path LIKE ?
                  AND (status IN ({placeholders}) OR (status = 'skipped' AND skip_reason = ?))""",
            (reason, now, like, *_REGION_LIVE_STATUSES, PLANT_POOL))
        n = cur.rowcount
        cur = conn.execute(
            "UPDATE vacancies SET skip_reason = ?, updated_at = ? WHERE site = 'hh' AND area_path LIKE ? "
            "AND status = 'rejected' AND skip_reason IS NULL", (reason, now, like))
        n += cur.rowcount
        if n:
            out[name] = n
    return out


# --- home regions (decision #77) ------------------------------------------------------------

HOME_PREFIX = "outside_home:"
_HOME_TEXT_SITES = ("trudvsem", "owen", "zakupki", "web")


def skip_outside_home(conn: sqlite3.Connection, home_ids: list[int], home_stems: tuple[str, ...]) -> dict[str, int]:
    """Withdraw rows outside the home regions from every stage on the way to a letter (and the plant pool).

    hh.ru rows by region id in `area_path` (a row without a path is left alone — the rule never guesses); the other
    sources by the words of the region in `area_name` and in `raw_json` (`region`, `city`, `address`), in Python:
    SQLite's lower() does not fold Cyrillic. A `rejected` row without a reason only gets the reason, so the daily floor
    leaves it alone; `sent` rows are history. Returns {site: rows withdrawn}.
    """
    from hh_scout.pipeline.home_region import outside_name   # local: home_region imports Settings, repo must not
    now = utcnow()
    out: dict[str, int] = {}
    placeholders = ",".join("?" * len(_REGION_LIVE_STATUSES))
    if home_ids:
        not_home = " AND ".join("area_path NOT LIKE ?" for _ in home_ids)
        likes = [f"%.{i}.%" for i in home_ids]
        reason = f"'{HOME_PREFIX}' || substr(COALESCE(NULLIF(area_name, ''), area_path), 1, 60)"
        cur = conn.execute(
            f"""UPDATE vacancies SET status = 'skipped', skip_reason = {reason}, updated_at = ?
                WHERE site = 'hh' AND area_path IS NOT NULL AND area_path != '' AND {not_home}
                  AND (status IN ({placeholders}) OR (status = 'skipped' AND skip_reason = ?))""",
            (now, *likes, *_REGION_LIVE_STATUSES, PLANT_POOL))
        n = cur.rowcount
        cur = conn.execute(
            f"""UPDATE vacancies SET skip_reason = {reason}, updated_at = ?
                WHERE site = 'hh' AND area_path IS NOT NULL AND area_path != '' AND {not_home}
                  AND status = 'rejected' AND skip_reason IS NULL""", (now, *likes))
        n += cur.rowcount
        if n:
            out["hh"] = n
    if home_stems:
        rows = conn.execute(
            f"""SELECT id, site, status, area_name, raw_json FROM vacancies
                WHERE site IN ({",".join("?" * len(_HOME_TEXT_SITES))})
                  AND (status IN ({placeholders}) OR (status = 'rejected' AND skip_reason IS NULL))""",
            (*_HOME_TEXT_SITES, *_REGION_LIVE_STATUSES)).fetchall()
        for r in rows:
            raw = {}
            if r["raw_json"]:
                try:
                    raw = json.loads(r["raw_json"]) or {}
                except ValueError:
                    raw = {}
            parts = [r["area_name"]] + [raw.get(k) for k in ("region", "city", "address")]
            place = outside_name(" ".join(str(p) for p in parts if p), home_stems)
            if not place:
                continue
            if r["status"] == "rejected":
                conn.execute("UPDATE vacancies SET skip_reason = ?, updated_at = ? WHERE id = ?", (HOME_PREFIX + place, now, r["id"]))
            else:
                conn.execute("UPDATE vacancies SET status = 'skipped', skip_reason = ?, updated_at = ? WHERE id = ?",
                             (HOME_PREFIX + place, now, r["id"]))
            out[r["site"]] = out.get(r["site"], 0) + 1
    return out


# --- defence industry (decision #72) --------------------------------------------------------

def skip_defense_employers(conn: sqlite3.Connection) -> dict[str, int]:
    """Withdraw the rows of defence enterprises from every stage on the way to a letter (all sources but profi.ru).

    Two passes. First the name rule (`defense.match`) over the distinct employer names of rows in flight (and the plant
    pool): hits become `skipped/defense:name:<entry>`. Then propagation: a row whose company already has a row marked
    `defense:*` by any layer (rule, triage, evaluation, dossier) becomes `defense:employer:<that hh_id>` — the same
    identity as the one-lead-per-company rule (`_SAME_EMPLOYER_AS_V`). A `rejected` row without a reason only gets the
    reason, so the daily floor leaves it alone; `sent` rows are history and stay (the owner keeps the cards in the chat).
    Returns {reason: rows}.
    """
    now = utcnow()
    out: dict[str, int] = {}
    placeholders = ",".join("?" * len(_REGION_LIVE_STATUSES))
    live = f"(status IN ({placeholders}) OR (status = 'skipped' AND skip_reason = ?))"
    names = conn.execute(
        f"SELECT DISTINCT employer FROM vacancies WHERE employer IS NOT NULL AND site != 'profi' "
        f"AND ({live} OR (status = 'rejected' AND skip_reason IS NULL))", (*_REGION_LIVE_STATUSES, PLANT_POOL)).fetchall()
    for r in names:
        hit = defense.match(r["employer"])
        if not hit:
            continue
        reason = defense.name_reason(hit)
        n = conn.execute(
            f"UPDATE vacancies SET status = 'skipped', skip_reason = ?, updated_at = ? "
            f"WHERE employer = ? AND site != 'profi' AND {live}",
            (reason, now, r["employer"], *_REGION_LIVE_STATUSES, PLANT_POOL)).rowcount
        n += conn.execute(
            "UPDATE vacancies SET skip_reason = ?, updated_at = ? WHERE employer = ? AND site != 'profi' "
            "AND status = 'rejected' AND skip_reason IS NULL", (reason, now, r["employer"])).rowcount
        if n:
            out[reason] = out.get(reason, 0) + n
    # Propagation is driven by the few marked rows, matched in Python (v9.36). The former correlated subquery
    # (every live row × every row of the table through `casefold`) took ~45 s on 10k rows — inside the prefilter's
    # write transaction, so every sitting locked the bot's buttons past their busy_timeout (01.10.2026, run #104).
    marked = conn.execute(
        f"SELECT id, hh_id, employer_id, casefold(employer) AS name FROM vacancies "
        f"WHERE site IN {NAMED_SITES} AND (skip_reason = 'defense' OR skip_reason LIKE 'defense:%') ORDER BY id").fetchall()
    if not marked:
        return out
    by_id: dict[str, list[sqlite3.Row]] = {}
    by_name: dict[str, list[sqlite3.Row]] = {}
    for m in marked:
        if m["employer_id"] is not None:
            by_id.setdefault(m["employer_id"], []).append(m)
        if m["name"]:
            by_name.setdefault(m["name"], []).append(m)
    live_rows = conn.execute(
        f"""SELECT v.id, v.employer_id, casefold(v.employer) AS name FROM vacancies v
             WHERE v.site IN {NAMED_SITES} AND (v.employer_id IS NOT NULL OR v.employer IS NOT NULL)
               AND ({live.replace('status', 'v.status').replace('skip_reason', 'v.skip_reason')}
                    OR (v.status = 'rejected' AND v.skip_reason IS NULL))""",
        (*_REGION_LIVE_STATUSES, PLANT_POOL)).fetchall()
    for v in live_rows:
        # same identity as `_SAME_EMPLOYER_AS_V`: by hh company id when the row has one, else by folded name
        candidates = by_id.get(v["employer_id"], []) if v["employer_id"] is not None else by_name.get(v["name"], [])
        twin = next((m for m in candidates if m["id"] != v["id"]), None)
        if twin is None:
            continue
        reason = f"defense:employer:{twin['hh_id']}"
        n = conn.execute(
            "UPDATE vacancies SET status = CASE WHEN status = 'rejected' THEN status ELSE 'skipped' END, "
            "skip_reason = ?, updated_at = ? WHERE id = ?", (reason, now, v["id"])).rowcount
        if n:
            out["defense:employer"] = out.get("defense:employer", 0) + n
    return out


def defense_employer(conn: sqlite3.Connection, employer_id: str | None, employer: str | None, *,
                     exclude_id: int | None, linked_ids: Sequence[str] = ()) -> sqlite3.Row | None:
    """A row of this company already marked `defense:*` by any layer, or None. Same identity as `employer_lead`."""
    if employer_id is None and not employer and not linked_ids:
        return None
    linked_sql, linked_params = _linked_sql("v", linked_ids)
    sql = (f"SELECT v.id, v.hh_id, v.skip_reason, v.employer_id FROM vacancies v "
           f"WHERE (({same_employer_sql('v')}){linked_sql}) AND v.id IS NOT ? "
           "AND (v.skip_reason = 'defense' OR v.skip_reason LIKE 'defense:%') ORDER BY v.id LIMIT 1")
    return conn.execute(sql, same_employer_params(employer_id, employer) + linked_params + [exclude_id]).fetchone()


def skip_as_defense(conn: sqlite3.Connection, vacancy_id: int, reason: str) -> None:
    conn.execute("UPDATE vacancies SET status = 'skipped', skip_reason = ?, updated_at = ? WHERE id = ?",
                 (reason, utcnow(), vacancy_id))


def last_search_sighting(conn: sqlite3.Connection) -> str | None:
    """When the hh.ru search last showed us any card, new or known — the end of the collected history (v9.59)."""
    row = conn.execute("SELECT MAX(COALESCE(last_seen_at, first_seen_at)) AS t FROM vacancies "
                       "WHERE site = 'hh' AND source LIKE 'search:%'").fetchone()
    return row["t"] if row else None


def page_loads_today(conn: sqlite3.Connection) -> int:
    """Sum of page loads over all runs started today (Europe/Moscow), any status."""
    row = conn.execute("SELECT COALESCE(SUM(page_loads), 0) AS n FROM runs WHERE started_at >= ?", (_today_start_utc(),)).fetchone()
    return int(row["n"])


def count_by_status(conn: sqlite3.Connection) -> dict[str, int]:
    return {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) n FROM vacancies GROUP BY status")}


# --- a page read long ago is read again before the lead goes anywhere (v9.62, decision #93) ----------------------

def mark_stale_details(conn: sqlite3.Connection, days: int, threshold: int) -> int:
    """Hold the hh.ru rows on their way to the chat whose vacancy page is older than `days`: everything waiting for
    evaluation and every lead in the queue. Held (`recheck = 1`) rows are invisible to the evaluator and the queue
    until `DetailsFetcher` re-reads the page. `days <= 0` switches the rule off and lets everything go. Returns how
    many rows were newly held."""
    if days <= 0:
        conn.execute("UPDATE vacancies SET recheck = 0 WHERE recheck = 1")
        return 0
    cur = conn.execute(
        """UPDATE vacancies SET recheck = 1
            WHERE site = 'hh' AND recheck = 0 AND raw_json IS NOT NULL AND COALESCE(details_at, first_seen_at) < ?
              AND (status = 'prefiltered'
                   OR (status = 'evaluated' AND id IN (SELECT vacancy_id FROM evaluations WHERE total >= ? OR floor = 1)))""",
        (_ago(days), threshold))
    return cur.rowcount


def stale_details(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Held rows, the nearest to the chat first: queued leads by score, then the ones still to be evaluated."""
    return conn.execute(
        """SELECT v.* FROM vacancies v LEFT JOIN evaluations e ON e.vacancy_id = v.id
            WHERE v.recheck = 1 AND v.site = 'hh' AND v.status IN ('prefiltered', 'evaluated')
            ORDER BY (v.status = 'evaluated') DESC, e.total DESC, v.first_seen_at DESC, v.id""").fetchall()


def confirm_details(conn: sqlite3.Connection, detail: VacancyDetail) -> str:
    """A re-read page: a vacancy that is gone (or already answered) leaves as on a first read, an open one is
    released as it was — status, evaluation and letter untouched. Returns 'open' or the skip reason."""
    now = utcnow()
    reason = ("applied" if detail.applied else "archived" if detail.archived
              else "closed_for_applicants" if detail.closed_for_applicants
              else "no_access" if detail.no_access else None)
    if reason:
        conn.execute("UPDATE vacancies SET status = 'skipped', skip_reason = ?, applied = MAX(applied, ?), recheck = 0, "
                     "details_at = ?, updated_at = ? WHERE hh_id = ?", (reason, int(detail.applied), now, now, detail.hh_id))
        return reason
    conn.execute("UPDATE vacancies SET recheck = 0, details_at = ? WHERE hh_id = ?", (now, detail.hh_id))
    return "open"


def list_vacancies(conn: sqlite3.Connection, status: str, limit: int | None = None,
                   site: str | None = None, *, released_only: bool = False) -> list[sqlite3.Row]:
    """Rows in `status`, best first. `site` narrows to one source — the vacancy stages (prefilter, details) pass
    `'hh'`, because only hh.ru rows have a vacancy page to open (v9.14). `released_only` leaves out the rows held
    until their page is re-read (v9.62) — the evaluator's view."""
    sql = "SELECT * FROM vacancies WHERE status = ?"
    params: list = [status]
    if released_only:
        sql += " AND recheck = 0"
    if site:
        sql += " AND site = ?"
        params.append(site)
    sql += " ORDER BY COALESCE(triage_priority, 9), published_at DESC, id"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql, params).fetchall()


def expire_low_priority(conn: sqlite3.Connection, ttl_days: int, min_priority: int = 3) -> int:
    """Drop `to_fetch` cards of low triage priority that waited longer than ttl_days (skip_reason low_priority_expired)."""
    cur = conn.execute(
        "UPDATE vacancies SET status = 'skipped', skip_reason = 'low_priority_expired', updated_at = ? "
        "WHERE status = 'to_fetch' AND COALESCE(triage_priority, 3) >= ? AND updated_at < ?",
        (utcnow(), min_priority, _ago(ttl_days)),
    )
    return cur.rowcount


def requeue_skipped(conn: sqlite3.Connection, skip_reason: str, since_days: int) -> int:
    """Cards skipped by a rule that no longer exists go back to `triage` (one-off, after a rules change).

    Only rows first seen within `since_days`: an old card is most likely a closed vacancy, and a page load
    on it would be a page load wasted.
    """
    op = "LIKE" if "%" in skip_reason else "="   # `--requeue-reason 'defense%'` undoes a whole family (decision #72)
    # hh.ru cards go back to the triage; the other sources have no triage — their rows wait as `new` for the next
    # sync / daily admission (`--requeue-reason 'outside_home%'` after the trip, decision #77).
    cur = conn.execute(
        "UPDATE vacancies SET status = CASE WHEN site = 'hh' THEN 'triage' ELSE 'new' END, skip_reason = NULL, "
        f"updated_at = ? WHERE status = 'skipped' AND skip_reason {op} ? AND first_seen_at >= ?",
        (utcnow(), skip_reason, _ago(since_days)))
    return cur.rowcount


# --- contacts of an organisation (v9.22, decision #64) ---------------------------------------------

def record_contacts(conn: sqlite3.Connection, employer_id: str | None, *, emails: Iterable[object] = (),
                    urls: Iterable[object] = ()) -> int:
    """Remember the e-mail addresses and web domains of `employer_id` (hh.ru company id or `owen:<tag>`).

    Called wherever an address is learned: the catalogue entry, the dossier, the vacancy page. A row without an
    employer id (a pre-v8 card) has nothing to hang a contact on — no-op. Returns how many keys were written."""
    if not employer_id:
        return 0
    keys = contact_keys(emails, urls)
    if not keys:
        return 0
    now = utcnow()
    conn.executemany(
        "INSERT INTO employer_contacts(employer_id, kind, value, updated_at) VALUES (?,?,?,?) "
        "ON CONFLICT(employer_id, kind, value) DO UPDATE SET updated_at = excluded.updated_at",
        [(employer_id, kind, value, now) for kind, value in sorted(keys)])
    return len(keys)


def linked_employer_ids(conn: sqlite3.Connection, employer_id: str | None) -> list[str]:
    """Other employer ids that share an e-mail address or a web domain with `employer_id` — one hop only
    (A–B by e-mail and B–C by domain do not make A–C)."""
    if not employer_id:
        return []
    rows = conn.execute(
        """SELECT DISTINCT b.employer_id FROM employer_contacts a
             JOIN employer_contacts b ON b.kind = a.kind AND b.value = a.value
            WHERE a.employer_id = ? AND b.employer_id != ? ORDER BY b.employer_id""", (employer_id, employer_id)).fetchall()
    return [r["employer_id"] for r in rows]


def contact_links(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """The whole link graph in one query — for in-memory comparisons over a list of rows (`dedup.same_company`)."""
    links: dict[str, set[str]] = {}
    for r in conn.execute("""SELECT a.employer_id AS x, b.employer_id AS y FROM employer_contacts a
                               JOIN employer_contacts b ON b.kind = a.kind AND b.value = a.value
                              WHERE a.employer_id != b.employer_id"""):
        links.setdefault(r["x"], set()).add(r["y"])
    return links


def _linked_sql(alias: str, linked_ids: Sequence[str]) -> tuple[str, list[str]]:
    """`OR alias.employer_id IN (...)` for the employers linked by a shared contact; empty when there are none.
    No `site = 'hh'` here on purpose — this is how a catalogue row and an hh.ru row of one firm meet, both ways."""
    ids = [i for i in linked_ids if i]
    if not ids:
        return "", []
    return f" OR {alias}.employer_id IN ({','.join('?' * len(ids))})", ids


# --- one lead per company -----------------------------------------------------------

NAMED_SITES = "('hh', 'trudvsem', 'zakupki')"   # sites whose `employer` is a real company name (profi: a first name; owen: has its own ids)


def same_employer_sql(alias: str = "v") -> str:
    """WHERE fragment: `alias` is an hh.ru row of the employer given by params (employer_id, employer_id, employer, employer).

    Match by hh.ru company id, or by name (case-insensitive via the `casefold` function registered in db.connect) —
    cards collected before v8 carry no id.
    profi.ru rows never match (their `employer` is a client's first name). A «Работа России» row (v9.25) is a
    named company too — by its own id (`tv:<ОГРН>`) or by name; across the two sites the link is usually the
    shared e-mail domain (`employer_contacts`), because the portal writes «ООО "ХОЛОД"» where hh writes «Холод».
    """
    return (f"{alias}.site IN {NAMED_SITES} AND ((? IS NOT NULL AND {alias}.employer_id = ?) "
            f"OR (? IS NOT NULL AND casefold({alias}.employer) = casefold(?)))")


def same_employer_params(employer_id: str | None, employer: str | None) -> list:
    return [employer_id, employer_id, employer or None, employer or None]


# Correlated form of the same identity, for use inside a SELECT over `v`: rows `o` of v's employer.
_SAME_EMPLOYER_AS_V = (f"o.site IN {NAMED_SITES} AND ((v.employer_id IS NOT NULL AND o.employer_id = v.employer_id) "
                       "OR (v.employer_id IS NULL AND casefold(o.employer) = casefold(v.employer)))")

# For how many days v's employer has been advertising this very role (decisions #44, #88): from our first sighting of
# the role to the last one. hh bumps the publication date on every refresh, so the posting's age says nothing; our own
# history does. Until v9.59 the span ran to «now», so in `/stats` every old letter drifted into «ищут 14+ дн.»
# (1748 of 1786 on 22.12.2026); the last sighting (`last_seen_at`, any number of the same role) stops the clock when
# the company stops advertising.
_ROLE_OF_V = f"FROM vacancies o WHERE {_SAME_EMPLOYER_AS_V} AND casefold(o.title) = casefold(v.title)"
SEARCHING_DAYS_SQL = f"""(SELECT CAST(julianday(MAX(COALESCE(o.last_seen_at, o.first_seen_at)))
                                      - julianday(MIN(o.first_seen_at)) AS INTEGER) {_ROLE_OF_V})"""
ROLE_FIRST_SEEN_SQL = f"(SELECT MIN(o.first_seen_at) {_ROLE_OF_V})"


def _kind_sql(candidate_kind: str) -> str:
    """Which rows may cover a candidate. A vacancy lead is covered only by vacancy leads (v9.15): a cold partnership
    offer to a plant must not close the door on that plant's real programmer vacancy two weeks later — it is another
    channel (HR, a response) and a far stronger lead. A company candidate is covered by anything."""
    return " AND v.lead_kind = 'vacancy'" if candidate_kind == "vacancy" else ""


def employer_lead(conn: sqlite3.Connection, employer_id: str | None, employer: str | None, *, exclude_id: int | None,
                  threshold: int, repeat_days: int, candidate_kind: str = "company",
                  linked_ids: Sequence[str] = ()) -> sqlite3.Row | None:
    """The vacancy of this employer that already is a lead (sent within `repeat_days`; 0 = ever) or is about to become one
    (`prefiltered`, or `evaluated` at/above the threshold and waiting for the digest). None if the company is still free.
    `candidate_kind` is the lead kind of the row asking — see `_kind_sql`. `linked_ids` — employers that share an
    e-mail or a domain with the asking one (`linked_employer_ids`, v9.22): their rows count as this company's too."""
    if employer_id is None and not employer and not linked_ids:
        return None
    cutoff = _ago(repeat_days) if repeat_days > 0 else "1970-01-01T00:00:00+00:00"
    linked_sql, linked_params = _linked_sql("v", linked_ids)
    sql = (f"SELECT v.id, v.hh_id, v.status, v.employer_id FROM vacancies v "
           f"WHERE (({same_employer_sql('v')}){linked_sql}) AND v.id IS NOT ? "
           f"{_kind_sql(candidate_kind)} "
           "AND ((v.status = 'sent' AND v.updated_at >= ?) OR v.status = 'prefiltered' "
           "     OR (v.status = 'evaluated' AND EXISTS (SELECT 1 FROM evaluations e WHERE e.vacancy_id = v.id "
           "                                            AND (e.total >= ? OR e.floor = 1)))) "
           "ORDER BY CASE v.status WHEN 'sent' THEN 0 WHEN 'evaluated' THEN 1 ELSE 2 END, v.id LIMIT 1")
    return conn.execute(sql, same_employer_params(employer_id, employer) + linked_params + [exclude_id, cutoff, threshold]).fetchone()


def employer_responded(conn: sqlite3.Connection, employer_id: str | None, employer: str | None, *,
                       exclude_id: int | None, within_days: int,
                       linked_ids: Sequence[str] = ()) -> sqlite3.Row | None:
    """The vacancy of this employer the owner has already answered, within `within_days` (0 = ever), newest first.

    Two ways an answer is recorded: the owner applied on hh.ru himself and the collector saw it in his negotiations
    (`vacancies.applied = 1`), or he pressed «✅ Написал» on a lead card (`lead_actions.responded` / `auto_responded`).
    A letter goes to the company's HR, not to a branch, so one answer closes the whole company — writing again would
    land on the same desk. Both lead kinds count (v9.54, decision #84): an answer on a company-offer card closes the
    firm's programmer vacancy too and the other way round — on hh.ru both reach the same HR desk.

    When the answer happened: the button press is exact; for a response made on hh.ru itself the best we have is the
    first time the sync saw it (`negotiation_events`), never `updated_at` — that column moves for other reasons and
    once kept every company closed for good (v9.11). `linked_ids` — see `employer_lead`.
    """
    if employer_id is None and not employer and not linked_ids:
        return None
    cutoff = _ago(within_days) if within_days > 0 else "1970-01-01T00:00:00+00:00"
    linked_sql, linked_params = _linked_sql("v", linked_ids)
    sql = (f"""SELECT * FROM (
                 SELECT v.id, v.hh_id, v.title, v.status, v.employer_id,
                        COALESCE((SELECT MAX(a.created_at) FROM lead_actions a
                                    WHERE a.vacancy_id = v.id
                                      AND a.action IN ('responded', 'auto_responded')),
                                 (SELECT MIN(ne.seen_at) FROM negotiation_events ne WHERE ne.vacancy_id = v.id),
                                 v.updated_at) AS answered_at
                   FROM vacancies v
                  WHERE (({same_employer_sql('v')}){linked_sql}) AND v.id IS NOT ?
                    AND (v.applied = 1 OR EXISTS (SELECT 1 FROM lead_actions a WHERE a.vacancy_id = v.id
                                                   AND a.action IN ('responded', 'auto_responded')))
               ) WHERE answered_at >= ? ORDER BY answered_at DESC, id DESC LIMIT 1""")
    return conn.execute(sql, same_employer_params(employer_id, employer) + linked_params + [exclude_id, cutoff]).fetchone()


def skip_as_duplicate(conn: sqlite3.Connection, vacancy_id: int, of_hh_id: str) -> None:
    conn.execute("UPDATE vacancies SET status = 'skipped', skip_reason = ?, updated_at = ? WHERE id = ?",
                 (f"duplicate_employer:{of_hh_id}", utcnow(), vacancy_id))


def skip_as_responded(conn: sqlite3.Connection, vacancy_id: int, of_hh_id: str) -> None:
    """Its own reason, not `duplicate_employer:`: `dedup.revive_orphans` resurrects duplicates, and a company
    the owner has already written to must stay closed."""
    conn.execute("UPDATE vacancies SET status = 'skipped', skip_reason = ?, updated_at = ? WHERE id = ?",
                 (f"employer_responded:{of_hh_id}", utcnow(), vacancy_id))


# --- cover letters ----------------------------------------------------------------

def save_cover_letter(conn: sqlite3.Connection, vacancy_id: int, text: str, model_note: str | None = None,
                      rules_hash: str | None = None, *, owner_hint: str | None = None, with_dossier: bool = False) -> None:
    """Store the letter. `rules_hash` says which version of the rules wrote it (decision #50); `owner_hint` and
    `with_dossier` say what it was written with, so a rewrite keeps the hint and a new dossier makes it stale.

    `created_at` is the time of the *latest* write on purpose: it is what the daily letter quota counts.
    """
    conn.execute(
        """INSERT INTO cover_letters(vacancy_id, text, model_note, created_at, rules_hash, owner_hint, with_dossier)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(vacancy_id) DO UPDATE SET text = excluded.text, model_note = excluded.model_note,
                                                created_at = excluded.created_at, rules_hash = excluded.rules_hash,
                                                owner_hint = COALESCE(excluded.owner_hint, cover_letters.owner_hint),
                                                with_dossier = excluded.with_dossier""",
        (vacancy_id, text, model_note, utcnow(), rules_hash, owner_hint, int(with_dossier)),
    )


def get_cover_letter(conn: sqlite3.Connection, vacancy_id: int) -> str | None:
    row = conn.execute("SELECT text FROM cover_letters WHERE vacancy_id = ?", (vacancy_id,)).fetchone()
    return row["text"] if row else None


# --- digests & feedback -------------------------------------------------------------

# Everything a lead card, a letter and the queue need in one row. `{extra}` takes further columns (with a leading
# comma) for callers that need them, instead of surgery on the string.
LEAD_SELECT = f"""SELECT v.*, e.tech_score, e.role_score, e.lead_score, e.total, e.ip_gph_possible, e.is_agency,
                        e.employment_hint, e.company_kind, e.verdict, e.pitch_hint, e.red_flags, e.floor, e.offer_focus,
                        c.text AS letter, c.rules_hash AS letter_rules, c.owner_hint AS letter_hint,
                        c.with_dossier AS letter_dossier,
                        (SELECT brief FROM employers emp WHERE emp.employer_id = v.employer_id AND emp.found = 1)
                            AS company_brief,
                        {SEARCHING_DAYS_SQL} AS searching_days{{extra}}
                 FROM vacancies v JOIN evaluations e ON e.vacancy_id = v.id
                 LEFT JOIN cover_letters c ON c.vacancy_id = v.id"""


def _lead_select(extra: str = "") -> str:
    return LEAD_SELECT.format(extra=extra)


# --- the lead queue -----------------------------------------------------------------
# Leads that did not fit into a digest are NOT written off (`reject_below` only clears what is below the
# threshold), so `evaluated` is a queue that outlives the day. Order in it is score plus a small bonus for
# waiting: a fresh strong vacancy always goes before a stale weak one, but a week of waiting is worth 7 points,
# so the tail cannot starve forever. `evaluations` has one row per vacancy, so `created_at` is when it queued.
# A row taken by the daily floor (`e.floor = 1`, decision #52) is in the queue whatever its score.
# v9.38 (decision #74): a company kind the owner prefers (panel builders, design bureaus, integrators) adds
# `config.KIND_PRIORITY_BONUS` points to the order — the score and the threshold stay as they are.
# `v.recheck = 0`: a lead whose page must be re-read first is not in the queue yet (v9.62, decision #93)
IN_QUEUE_SQL = "v.status = 'evaluated' AND v.recheck = 0 AND (e.total >= ? OR e.floor = 1)"
_WAITING_DAYS_SQL = "CAST(julianday('now') - julianday(e.created_at) AS INTEGER)"
_KIND_BONUS_SQL = ("(CASE e.company_kind " + " ".join(f"WHEN '{k}' THEN {int(v)}" for k, v in KIND_PRIORITY_BONUS.items())
                   + " ELSE 0 END)") if KIND_PRIORITY_BONUS else "0"
PRIORITY_SQL = f"(e.total + MIN({_WAITING_DAYS_SQL}, {{bonus}}) + {_KIND_BONUS_SQL})"


def lead_queue(conn: sqlite3.Connection, threshold: int, limit: int | None = None, *, wait_bonus_max: int = 7,
               offset: int = 0) -> list[sqlite3.Row]:
    """The pending leads, best first by priority. `offset` skips the ones already taken (the digest tail)."""
    prio = PRIORITY_SQL.format(bonus=int(wait_bonus_max))
    sql = (_lead_select(f", {_WAITING_DAYS_SQL} AS waiting_days")
           + f" WHERE {IN_QUEUE_SQL} "
           f"ORDER BY {prio} DESC, e.total DESC, v.published_at DESC")
    if limit is not None:
        sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
    elif offset:
        sql += f" LIMIT -1 OFFSET {int(offset)}"
    return conn.execute(sql, (threshold,)).fetchall()


def queue_size(conn: sqlite3.Connection, threshold: int) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM vacancies v JOIN evaluations e ON e.vacancy_id = v.id "
                            f"WHERE {IN_QUEUE_SQL}", (threshold,)).fetchone()[0])


def letters_written_today(conn: sqlite3.Connection) -> int:
    """Letters written (or rewritten) since local midnight. Until v9.14 this was the daily letter quota;
    now nothing is capped by it and it is read for reporting only (/status, scripts/day_report.sh).
    """
    return int(conn.execute("SELECT COUNT(*) FROM cover_letters WHERE created_at >= ?", (_today_start_utc(),)).fetchone()[0])


def expire_queue(conn: sqlite3.Connection, ttl_days: int) -> int:
    """Leads nobody got to within `ttl_days` leave the queue: by then the vacancy is usually gone."""
    if ttl_days <= 0:
        return 0
    cur = conn.execute(
        "UPDATE vacancies SET status = 'rejected', skip_reason = 'queue_expired', updated_at = ? "
        "WHERE status = 'evaluated' AND id IN (SELECT vacancy_id FROM evaluations WHERE created_at < ?)",
        (utcnow(), _ago(ttl_days)))
    return cur.rowcount


def evaluated_leads(conn: sqlite3.Connection, threshold: int, limit: int | None = None,
                    site: str | None = None) -> list[sqlite3.Row]:
    sql = _lead_select() + f" WHERE {IN_QUEUE_SQL}"
    params: list = [threshold]
    if site:
        sql += " AND v.site = ?"
        params.append(site)
    sql += " ORDER BY e.total DESC, v.published_at DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql, params).fetchall()


def evaluated_all(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every evaluated vacancy, best first — for the CLI preview, which also lists what is below the threshold."""
    return conn.execute(_lead_select() + " WHERE v.status = 'evaluated' ORDER BY e.total DESC, v.published_at DESC").fetchall()


def lead_by_hh_id(conn: sqlite3.Connection, hh_id: str) -> sqlite3.Row | None:
    return conn.execute(_lead_select() + " WHERE v.hh_id = ?", (hh_id,)).fetchone()


def reject_below(conn: sqlite3.Connection, threshold: int) -> int:
    """Write off what is below the threshold — except rows the daily floor took into the queue (decision #52)."""
    cur = conn.execute(
        """UPDATE vacancies SET status = 'rejected', updated_at = ? WHERE status = 'evaluated'
           AND id IN (SELECT vacancy_id FROM evaluations WHERE total < ? AND floor = 0)""", (utcnow(), threshold))
    return cur.rowcount


# --- the daily floor (decision #52) ---------------------------------------------------------

def leads_sent_since(conn: sqlite3.Connection, since_iso: str) -> int:
    """Leads delivered (any digest, instant or noon) since `since_iso` — the 24 h the floor is measured over."""
    return int(conn.execute(
        "SELECT COUNT(*) FROM digest_items di JOIN digests d ON d.id = di.digest_id WHERE d.sent_at >= ?",
        (since_iso,)).fetchone()[0])


def floor_candidates(conn: sqlite3.Connection, *, threshold: int, min_total: int, min_role: int,
                     lookback_days: int) -> list[sqlite3.Row]:
    """Below-threshold hh.ru vacancies worth a letter when the day came up short, best first.

    Two sources: `evaluated` rows still waiting for the noon clean-up, and rows already written off (`rejected`
    without a `skip_reason`, i.e. by score, not by age) within `lookback_days` — a vacancy two days old is as
    alive on hh as today's. Agencies, non-programmer roles and rows already taken by the floor are out.
    The caller still applies the company rules (answered / covered / one per employer).
    """
    sql = (_lead_select() + f""" WHERE v.site = 'hh' AND e.floor = 0 AND e.is_agency = 0 AND e.role_score >= ?
              AND e.total >= ? AND e.total < ?
              AND (v.status = 'evaluated'
                   OR (v.status = 'rejected' AND v.skip_reason IS NULL AND e.created_at >= ?))
            ORDER BY e.total DESC, e.created_at DESC""")
    return conn.execute(sql, (min_role, min_total, threshold, _ago(lookback_days))).fetchall()


def reset_catalogue_rows(conn: sqlite3.Connection, search_pass: str = OWEN_PASS) -> int:
    """Catalogue companies that leaked into the vacancy stages go back to waiting for admission (v9.14).

    A catalogue row has no hh.ru vacancy page: `prefilter` used to pick it out of `new`, triage approved it and
    `DetailsFetcher` then spent a page load on `hh.ru/vacancy/owen:<id>` — 76 of them in one sitting on 20.09,
    which also raised a false «разметка вакансии изменилась» alarm. Rows that never reached evaluation are
    returned to `new`; the ones already evaluated or sent are left alone.
    """
    cur = conn.execute(
        """UPDATE vacancies SET status = 'new', skip_reason = NULL, triage_priority = NULL, triage_note = NULL,
                  updated_at = ?
           WHERE search_pass = ? AND status IN ('triage', 'to_fetch', 'evaluation_failed')""",
        (utcnow(), search_pass))
    return cur.rowcount


def promote_floor(conn: sqlite3.Connection, vacancy_ids: list[int]) -> None:
    """Put the chosen below-threshold vacancies into the lead queue, marked as taken by the floor."""
    now = utcnow()
    for vid in vacancy_ids:
        conn.execute("UPDATE vacancies SET status = 'evaluated', skip_reason = NULL, updated_at = ? WHERE id = ?", (now, vid))
        conn.execute("UPDATE evaluations SET floor = 1 WHERE vacancy_id = ?", (vid,))


def readmit_rejected(conn: sqlite3.Connection, *, min_total: int, days: int) -> int:
    """One-off after a threshold change: recently written-off hh.ru vacancies that now clear it go back into the queue.

    No re-evaluation and no page load — the score stands, only the verdict about it changed (decision #52).
    """
    cur = conn.execute(
        """UPDATE vacancies SET status = 'evaluated', skip_reason = NULL, updated_at = ?
           WHERE site = 'hh' AND status = 'rejected' AND skip_reason IS NULL
             AND id IN (SELECT vacancy_id FROM evaluations WHERE total >= ? AND created_at >= ?)""",
        (utcnow(), min_total, _ago(days)))
    return cur.rowcount


def last_digest(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM digests ORDER BY id DESC LIMIT 1").fetchone()


def _last_daily_digest(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The last *noon* digest, ignoring instant sends and manual letters between them (v9.8)."""
    return conn.execute("SELECT * FROM digests WHERE note IS NULL OR (note NOT LIKE 'instant:%' AND note NOT LIKE 'manual:%') "
                        "ORDER BY id DESC LIMIT 1").fetchone()


def evaluations_since_last_digest(conn: sqlite3.Connection, *, daily_only: bool = False) -> int:
    """How many vacancies were scored since the last digest — "проверено N" in its header.

    `daily_only` measures from the last noon digest: since v9.8 leads also go out right after every sitting,
    and counting from those would turn the daily summary into "since the last sitting".
    """
    last = _last_daily_digest(conn) if daily_only else last_digest(conn)
    since = last["sent_at"] if last else "1970-01-01T00:00:00+00:00"
    return int(conn.execute("SELECT COUNT(*) FROM evaluations WHERE created_at > ?", (since,)).fetchone()[0])


def leads_sent_today(conn: sqlite3.Connection) -> int:
    """Leads sent since local midnight, instant sends and the noon digest together.

    The daily quota is a property of the day, not of one message: without this the noon digest would happily
    send another full quota on top of what the sittings already delivered.
    """
    return int(conn.execute(
        "SELECT COUNT(*) FROM digest_items di JOIN digests d ON d.id = di.digest_id WHERE d.sent_at >= ?",
        (_today_start_utc(),)).fetchone()[0])


def create_digest(conn: sqlite3.Connection, items_count: int, collected_count: int, note: str | None = None) -> int:
    cur = conn.execute("INSERT INTO digests(sent_at, items_count, collected_count, note) VALUES (?, ?, ?, ?)",
                       (utcnow(), items_count, collected_count, note))
    return int(cur.lastrowid)


def digest_item_count(conn: sqlite3.Connection, digest_id: int) -> int:
    """How many leads the digest actually carries — the truth when a send was cut short (v9.14)."""
    return int(conn.execute("SELECT COUNT(*) FROM digest_items WHERE digest_id = ?", (digest_id,)).fetchone()[0])


def digest_item_count_safe(conn: sqlite3.Connection, digest_id: int) -> int:
    """`digest_item_count` for a connection that may already be closed (service stopping) — 0 then."""
    try:
        return digest_item_count(conn, digest_id)
    except sqlite3.ProgrammingError:
        return 0


def repair_open_digests(conn: sqlite3.Connection) -> int:
    """Digests whose send was cut off before `close_digest` (service stopped mid-send, 21.09) carry `items_count = 0`
    while their `digest_items` say otherwise — settle the count. Returns how many were fixed."""
    cur = conn.execute("""UPDATE digests SET items_count = (SELECT COUNT(*) FROM digest_items di WHERE di.digest_id = digests.id)
                           WHERE items_count = 0 AND EXISTS (SELECT 1 FROM digest_items di WHERE di.digest_id = digests.id)""")
    return int(cur.rowcount or 0)


def update_digest_count(conn: sqlite3.Connection, digest_id: int, items_count: int) -> None:
    """Set how many leads the digest carried — it is opened with 0 and closed once delivery is over (v9.14)."""
    conn.execute("UPDATE digests SET items_count = ? WHERE id = ?", (items_count, digest_id))


def add_digest_item(conn: sqlite3.Connection, digest_id: int, vacancy_id: int, position: int, tg_message_id: int | None,
                    letter_message_id: int | None = None) -> None:
    conn.execute("INSERT OR REPLACE INTO digest_items(digest_id, vacancy_id, position, tg_message_id, letter_message_id) "
                 "VALUES (?, ?, ?, ?, ?)", (digest_id, vacancy_id, position, tg_message_id, letter_message_id))
    conn.execute("UPDATE vacancies SET status = 'sent', updated_at = ? WHERE id = ?", (utcnow(), vacancy_id))


# --- "they have been searching for a while" (v9.7) ---------------------------------------

def employer_searching_days(conn: sqlite3.Connection, row: sqlite3.Row) -> int:
    """For how many days we have been seeing this employer advertise this very role (decision #44).

    Title match is exact (case-folded) on purpose: a company hiring both a programmer and a fitter is
    not "searching long" for either. 0 means we are seeing it for the first time, which is not a signal.
    """
    got = conn.execute(f"SELECT {SEARCHING_DAYS_SQL} AS days FROM vacancies v WHERE v.id = ?", (row["id"],)).fetchone()
    return int(got["days"] or 0) if got and got["days"] is not None else 0


# --- outcomes: what came back from the companies (v9.7) ----------------------------------
# The rows only; what they mean is `pipeline/outcomes.py`.

# Letters sent by e-mail have no hh.ru conversation to read, so the owner reports the answer himself with the buttons
# under the collapsed card (v9.47). A letter sent before the buttons existed stays «blind» unless he reported it
# afterwards: counting 434 old letters as silence would invent a failure nobody measured.
MAIL_OUTCOMES_SINCE = "2026-11-13"
MAIL_STATES = {"answered": "RESPONSE", "invited": "INTERVIEW", "refused": "DISCARD"}   # the vocabulary hh.ru uses
MAIL_SITES = ("owen", "trudvsem", "zakupki", "web")


def record_mail_outcome(conn: sqlite3.Connection, vacancy_id: int, kind: str) -> None:
    """What a company answered to an e-mail, in the columns the hh.ru sync fills for a response: /stats, the digest
    header and the evaluator's calibration then read both channels alike. `updated_at` stays — the daily gates of the
    company channels count rows by it."""
    state = MAIL_STATES[kind]
    conn.execute("UPDATE vacancies SET negotiation_state = ?, has_chat = 1, negotiation_seen_at = ? WHERE id = ?",
                 (state, utcnow(), vacancy_id))
    record_negotiation(conn, vacancy_id, state, True)


def mail_leads_like(conn: sqlite3.Connection, text: str, limit: int = 8) -> list[sqlite3.Row]:
    """E-mail leads the owner wrote to whose company name contains `text` — for `/replied` on cards collapsed
    before the outcome buttons existed."""
    marks = ",".join("?" * len(MAIL_SITES))
    return conn.execute(
        f"SELECT v.* FROM vacancies v WHERE v.site IN ({marks}) AND v.status = 'sent' "
        "AND casefold(v.employer) LIKE ? AND EXISTS (SELECT 1 FROM lead_actions a WHERE a.vacancy_id = v.id "
        "AND a.action = 'responded') ORDER BY v.id DESC LIMIT ?",
        (*MAIL_SITES, f"%{text.casefold().replace('%', '').replace('_', ' ')}%", limit)).fetchall()


def responded_at(conn: sqlite3.Connection, vacancy_id: int) -> str | None:
    row = conn.execute("SELECT created_at FROM lead_actions WHERE vacancy_id = ? AND action = 'responded' "
                       "ORDER BY id DESC LIMIT 1", (vacancy_id,)).fetchone()
    return row["created_at"] if row else None


_OUTCOMES_SQL = f"""
    SELECT v.id AS vacancy_id,
           e.total AS total,
           v.applied AS applied,
           v.has_chat AS has_chat,
           v.negotiation_state AS state,
           v.site AS site,
           (v.site <> 'hh' AND (v.negotiation_state IS NOT NULL OR MIN(d.sent_at) >= '{MAIL_OUTCOMES_SINCE}')) AS mail_tracked,
           e.company_kind AS company_kind,
           e.floor AS floor,
           v.lead_kind AS lead_kind,
           v.search_pass AS channel,
           v.work_format AS work_format,
           c.created_at AS letter_at,
           LENGTH(c.text) AS letter_len,
           MIN(d.sent_at) AS sent_at,
           (SELECT 1 FROM employers emp
             WHERE emp.employer_id = v.employer_id AND emp.found = 1) AS dossier,
           {ROLE_FIRST_SEEN_SQL} AS role_first_seen
    FROM vacancies v
    JOIN evaluations e ON e.vacancy_id = v.id
    JOIN digest_items di ON di.vacancy_id = v.id
    JOIN digests d ON d.id = di.digest_id
    LEFT JOIN cover_letters c ON c.vacancy_id = v.id
    WHERE v.site IN ('hh', 'owen', 'trudvsem', 'zakupki', 'web') AND d.sent_at >= ?
      AND EXISTS (SELECT 1 FROM lead_actions a WHERE a.vacancy_id = v.id
                  AND a.action IN ('responded', 'auto_responded'))
    GROUP BY v.id
"""


def outcome_rows(conn: sqlite3.Connection, since_iso: str) -> list[sqlite3.Row]:
    """One row per lead the owner actually wrote to, with everything the report slices by.

    Only leads he wrote to count — a lead he waved away says nothing about the score or about the letter.
    """
    # «Ищут давно» is a fact about the day the letter went out (v9.59): how long the role had been advertised by then.
    return conn.execute(f"SELECT t.*, CAST(julianday(t.sent_at) - julianday(t.role_first_seen) AS INTEGER) AS searching_days "
                        f"FROM ({_OUTCOMES_SQL}) t", (since_iso,)).fetchall()


# --- lead lifecycle (v5) --------------------------------------------------------------

CLOSING_ACTIONS = ("responded", "auto_responded", "disliked", "closed_stale")


def add_action(conn: sqlite3.Connection, vacancy_id: int, action: str, reason: str | None = None) -> None:
    conn.execute("INSERT INTO lead_actions(vacancy_id, action, reason, created_at) VALUES (?, ?, ?, ?)",
                 (vacancy_id, action, reason, utcnow()))


def lead_messages(conn: sqlite3.Connection, vacancy_id: int) -> tuple[int | None, int | None]:
    """(card message id, letter message id) of the latest digest item for this vacancy."""
    row = conn.execute("SELECT tg_message_id, letter_message_id FROM digest_items WHERE vacancy_id = ? "
                       "ORDER BY digest_id DESC LIMIT 1", (vacancy_id,)).fetchone()
    return (row["tg_message_id"], row["letter_message_id"]) if row else (None, None)


_OPEN_LEADS_SQL = """
    SELECT v.id, v.hh_id, v.title, v.employer, v.url, v.applied, e.total, d.sent_at, di.tg_message_id, di.letter_message_id,
           EXISTS(SELECT 1 FROM lead_actions a WHERE a.vacancy_id = v.id AND a.action = 'deferred') AS deferred
    FROM vacancies v
    JOIN evaluations e ON e.vacancy_id = v.id
    JOIN digest_items di ON di.vacancy_id = v.id
    JOIN digests d ON d.id = di.digest_id
    WHERE v.status = 'sent'
      AND NOT EXISTS (SELECT 1 FROM lead_actions a WHERE a.vacancy_id = v.id
                      AND a.action IN ('responded', 'auto_responded', 'disliked', 'closed_stale'))
    GROUP BY v.id
"""


def open_leads(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Sent leads the owner has not acted on yet; deferred ones last, then oldest first."""
    return conn.execute(_OPEN_LEADS_SQL + " ORDER BY deferred, d.sent_at, e.total DESC").fetchall()


def open_leads_older_than(conn: sqlite3.Connection, cutoff_iso: str) -> list[sqlite3.Row]:
    return conn.execute(_OPEN_LEADS_SQL + " HAVING d.sent_at < ? ORDER BY d.sent_at", (cutoff_iso,)).fetchall()


def pending_auto_closes(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Open leads the owner has since responded to on hh.ru (applied=1) — to be collapsed in the chat."""
    return conn.execute(_OPEN_LEADS_SQL + " HAVING v.applied = 1").fetchall()


def is_lead_open(conn: sqlite3.Connection, vacancy_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM vacancies v WHERE v.id = ? AND v.status = 'sent' AND NOT EXISTS ("
        "SELECT 1 FROM lead_actions a WHERE a.vacancy_id = v.id AND a.action IN ('responded','auto_responded','disliked','closed_stale'))",
        (vacancy_id,)).fetchone()
    return row is not None


def closing_action(conn: sqlite3.Connection, vacancy_id: int) -> tuple[str, str | None] | None:
    """(action, reason) that closed this lead — the same actions `is_lead_open` looks at; None if still open."""
    row = conn.execute(
        "SELECT action, reason FROM lead_actions WHERE vacancy_id = ? "
        "AND action IN ('responded','auto_responded','disliked','closed_stale') ORDER BY id LIMIT 1",
        (vacancy_id,)).fetchone()
    return (row["action"], row["reason"]) if row else None


def add_feedback(conn: sqlite3.Connection, vacancy_id: int, value: int, reason: str | None = None) -> None:
    conn.execute("INSERT INTO feedback(vacancy_id, value, reason, created_at) VALUES (?, ?, ?, ?)",
                 (vacancy_id, value, reason, utcnow()))


def update_feedback_reason(conn: sqlite3.Connection, vacancy_id: int, reason: str | None) -> None:
    """Attach a reason to the latest 👎 on this lead: a code (salary / format / stack / agency) or free text (v9.11)."""
    conn.execute("""UPDATE feedback SET reason = ? WHERE id = (SELECT id FROM feedback WHERE vacancy_id = ? AND value < 0
                    ORDER BY id DESC LIMIT 1)""", (reason, vacancy_id))


def recent_skipped(conn: sqlite3.Connection, limit: int = 15) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT hh_id, title, employer, status, skip_reason, triage_note FROM vacancies
           WHERE status IN ('skipped', 'rejected') AND COALESCE(skip_reason, '') != 'applied'
           ORDER BY updated_at DESC LIMIT ?""", (limit,)).fetchall()


def vacancy_by_id(conn: sqlite3.Connection, vacancy_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM vacancies WHERE id = ?", (vacancy_id,)).fetchone()


# --- runs -----------------------------------------------------------------------

def run_starts_today(conn: sqlite3.Connection) -> list[datetime]:
    """Start times (aware, Europe/Moscow) of every run started today, any trigger or status."""
    rows = conn.execute("SELECT started_at FROM runs WHERE started_at >= ? ORDER BY id", (_today_start_utc(),)).fetchall()
    return [datetime.fromisoformat(r["started_at"]).astimezone(TZ) for r in rows]


def day_totals(conn: sqlite3.Connection, threshold: int) -> dict[str, int]:
    """Today's totals for the end-of-day summary: page loads, new vacancies, leads scored at or above the threshold."""
    start = _today_start_utc()
    r = conn.execute("SELECT COALESCE(SUM(page_loads), 0) AS p, COALESCE(SUM(collected), 0) AS c FROM runs WHERE started_at >= ?",
                     (start,)).fetchone()
    leads = conn.execute("SELECT COUNT(*) AS n FROM evaluations WHERE created_at >= ? AND total >= ?", (start, threshold)).fetchone()
    return {"page_loads": int(r["p"]), "new_vacancies": int(r["c"]), "leads": int(leads["n"])}


def work_totals(conn: sqlite3.Connection, since: datetime) -> dict[str, int]:
    """Work done since `since` (aware) for the digest's one-line report: scheduled sittings and page loads (all runs)."""
    r = conn.execute("SELECT COUNT(*) FILTER (WHERE trigger = 'schedule') AS s, COALESCE(SUM(page_loads), 0) AS p "
                     "FROM runs WHERE started_at >= ?", (iso_utc(since),)).fetchone()
    return {"sittings": int(r["s"]), "page_loads": int(r["p"])}


def running_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM runs WHERE status = 'running' ORDER BY id DESC LIMIT 1").fetchone()

def fail_stale_runs(conn: sqlite3.Connection, max_age_hours: float = 3.0, trigger: str | None = None) -> int:
    """Mark 'running' runs older than max_age_hours as failed (process was killed externally).

    `trigger` narrows it to one kind of run: the service calls it with `'schedule'` and 0 hours at start-up,
    because a scheduled run cannot outlive the service that ran it.
    """
    cutoff = iso_utc(datetime.now(timezone.utc) - timedelta(hours=max_age_hours))
    sql = ("UPDATE runs SET status = 'failed', finished_at = ?, error = 'прерван внешне (процесс убит)' "
           "WHERE status = 'running' AND started_at < ?")
    params: list = [utcnow(), cutoff]
    if trigger:
        sql += " AND trigger = ?"
        params.append(trigger)
    return conn.execute(sql, params).rowcount


def start_run(conn: sqlite3.Connection, trigger: str) -> int:
    cur = conn.execute("INSERT INTO runs(started_at, status, trigger) VALUES (?, 'running', ?)", (utcnow(), trigger))
    return int(cur.lastrowid)


_RUN_METRICS = ("collected", "prefiltered", "evaluated", "sent", "bridge_calls", "page_loads")


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, error: str | None = None, **metrics: Any) -> None:
    cols = {k: v for k, v in metrics.items() if k in _RUN_METRICS}
    sets = ", ".join(f"{k} = ?" for k in cols)
    sql = f"UPDATE runs SET finished_at = ?, status = ?, error = ?{', ' + sets if sets else ''} WHERE id = ?"
    conn.execute(sql, (utcnow(), status, error, *cols.values(), run_id))


def update_run(conn: sqlite3.Connection, run_id: int, **metrics: Any) -> None:
    cols = {k: v for k, v in metrics.items() if k in _RUN_METRICS}
    if not cols:
        return
    sets = ", ".join(f"{k} = ?" for k in cols)
    conn.execute(f"UPDATE runs SET {sets} WHERE id = ?", (*cols.values(), run_id))


def last_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
