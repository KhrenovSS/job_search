"""SQLite connection and migrations.

Plain `sqlite3`, no ORM. Schema versions are tracked with `PRAGMA user_version`;
each migration is a function that receives an open connection. Migrations only
ever append to MIGRATIONS — never edit an applied one.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)


def utcnow() -> str:
    """ISO-8601 UTC timestamp with second precision, e.g. 2026-09-08T09:00:00+00:00."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(path: Path | str) -> sqlite3.Connection:
    p = Path(path)
    if str(p) != ":memory:":
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(p) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    # 5 s → 30 s (21.09): a one-off 460-row backfill held the write lock for 18 s during a sitting and the details
    # stage died with "database is locked", losing the rest of its page budget. Waiting beats failing: there is
    # one real writer at a time here, and half a minute of patience costs nothing a lost stage would not.
    conn.execute("PRAGMA busy_timeout = 30000")
    if str(p) != ":memory:":
        # WAL + NORMAL: durable against crashes of the process, fsync only on checkpoint, not on every commit.
        # On the owner's HDD a FULL-sync commit costs ~90 ms; hundreds of them in a row starve the bot's connection.
        conn.execute("PRAGMA synchronous = NORMAL")
    # SQLite's lower()/NOCASE fold ASCII only; employer names are Cyrillic (used by repo.same_employer_sql)
    conn.create_function("casefold", 1, lambda s: s.casefold() if isinstance(s, str) else s, deterministic=True)
    return conn



def backup(src: Path | str | sqlite3.Connection, dest_dir: Path | str, keep: int = 7) -> Path:
    """Copy the live database to dest_dir/hh_scout-YYYY-MM-DD.db, keeping the newest `keep` copies.

    Uses SQLite's own backup API, so it is safe to run while the bot writes (WAL and all) — no
    file copying, no service stop. The feedback the owner gives every day is the only place the
    calibration data lives, and it is not reproducible from hh.ru.

    Give it a path rather than a live connection where you can: the copy holds a read lock for its
    whole duration, and the service's one connection is shared by the bot handlers.
    """
    d = Path(dest_dir)
    d.mkdir(parents=True, exist_ok=True)
    target = d / f"hh_scout-{datetime.now(timezone.utc).date().isoformat()}.db"
    own = not isinstance(src, sqlite3.Connection)
    source = sqlite3.connect(str(src)) if own else src
    dst = sqlite3.connect(str(target))
    try:
        source.backup(dst)
    finally:
        dst.close()
        if own:
            source.close()
    old = sorted(d.glob("hh_scout-*.db"), reverse=True)[keep:]
    for f in old:
        f.unlink(missing_ok=True)
    log.info("Резервная копия БД: %s (храним %d)", target.name, keep)
    return target

@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One real write transaction for a batch of statements.

    Connections run in autocommit (`isolation_level=None`), so `with conn:` commits nothing — every statement is
    its own commit with its own disk sync, and a loop of hundreds of them holds the database lock for seconds,
    long enough to starve another connection past its busy_timeout. Wrap batch writes in this instead.
    Nested use joins the outer transaction (the outer commit/rollback wins).
    Only around writes — never around a network request or a sleep: the lock starves every other connection, and on
    a connection shared with another thread that thread's `with conn:` commits it from under you (03.10, v9.44).
    A worker thread opens its own connection (`Scheduler._with_own_db`, `bot.digest._evaluate_pending`).
    """
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _m001_initial(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        BEGIN;
        CREATE TABLE areas_cache (
            area_id    INTEGER PRIMARY KEY,
            name       TEXT NOT NULL,
            parent_id  INTEGER,
            fetched_at TEXT NOT NULL
        );
        CREATE INDEX idx_areas_name ON areas_cache(name);

        CREATE TABLE vacancies (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            hh_id          TEXT NOT NULL UNIQUE,
            title          TEXT NOT NULL,
            employer       TEXT,
            url            TEXT NOT NULL,
            area_name      TEXT,
            work_format    TEXT,              -- remote / hybrid / office / field / unknown
            employment     TEXT,              -- full / part / project / fly_in_fly_out / unknown (hh employment_form)
            salary_from    INTEGER,           -- RUB net, NULL if not stated
            salary_to      INTEGER,
            salary_raw     TEXT,              -- original salary JSON
            published_at   TEXT,
            source         TEXT NOT NULL,     -- search:<query idx> | similar_to_resume | negotiations
            search_pass    TEXT NOT NULL,     -- regional | remote | project | similar | negotiations
            raw_json       TEXT,              -- trimmed vacancyView from the vacancy page (see repo.trim_vacancy_view)
            status         TEXT NOT NULL DEFAULT 'new',
                -- new -> triage -> to_fetch -> prefiltered -> evaluated -> sent | rejected
                -- or skipped (with skip_reason) | evaluation_failed   (canon: docs/DATABASE.md)
            skip_reason    TEXT,
            applied        INTEGER NOT NULL DEFAULT 0,
            has_chat       INTEGER NOT NULL DEFAULT 0,
            first_seen_at  TEXT NOT NULL,
            updated_at     TEXT NOT NULL
        );
        CREATE INDEX idx_vacancies_status ON vacancies(status);

        CREATE TABLE evaluations (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            vacancy_id      INTEGER NOT NULL REFERENCES vacancies(id),
            tech_score      INTEGER NOT NULL,
            salary_score    INTEGER NOT NULL,
            format_score    INTEGER NOT NULL,
            total           INTEGER NOT NULL,   -- computed by code from the weights in config
            ip_gph_possible TEXT NOT NULL,      -- yes / maybe / no
            is_agency       INTEGER NOT NULL DEFAULT 0,
            employment_hint TEXT,               -- staff / project / unknown
            verdict         TEXT NOT NULL,
            red_flags       TEXT,               -- JSON array of strings
            model_note      TEXT,
            created_at      TEXT NOT NULL
        );
        CREATE UNIQUE INDEX idx_eval_vacancy ON evaluations(vacancy_id);

        CREATE TABLE digests (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            sent_at         TEXT NOT NULL,
            items_count     INTEGER NOT NULL,
            collected_count INTEGER NOT NULL,
            note            TEXT
        );

        CREATE TABLE digest_items (
            digest_id     INTEGER NOT NULL REFERENCES digests(id),
            vacancy_id    INTEGER NOT NULL REFERENCES vacancies(id),
            position      INTEGER NOT NULL,
            tg_message_id INTEGER,
            PRIMARY KEY (digest_id, vacancy_id)
        );

        CREATE TABLE feedback (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            vacancy_id  INTEGER NOT NULL REFERENCES vacancies(id),
            value       INTEGER NOT NULL,       -- +1 / -1
            reason      TEXT,                   -- salary / format / stack / agency / NULL
            created_at  TEXT NOT NULL
        );

        CREATE TABLE runs (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at   TEXT NOT NULL,
            finished_at  TEXT,
            status       TEXT NOT NULL,         -- running / ok / failed
            trigger      TEXT NOT NULL,         -- schedule / manual
            collected    INTEGER, prefiltered INTEGER, evaluated INTEGER, sent INTEGER,
            bridge_calls INTEGER,
            page_loads   INTEGER,               -- pages opened in Firefox during this run
            error        TEXT
        );

        CREATE TABLE kv (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        COMMIT;
        """
    )


def _m002_triage_columns(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE vacancies ADD COLUMN triage_priority INTEGER")
    conn.execute("ALTER TABLE vacancies ADD COLUMN triage_note TEXT")


def _m003_lead_scoring(conn: sqlite3.Connection) -> None:
    """v3: vacancies are leads for contracting — new sub-scores and a cover-letter hint."""
    conn.execute("ALTER TABLE evaluations ADD COLUMN role_score INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE evaluations ADD COLUMN lead_score INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE evaluations ADD COLUMN company_kind TEXT")
    conn.execute("ALTER TABLE evaluations ADD COLUMN pitch_hint TEXT")


def _m004_cover_letters(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE cover_letters (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            vacancy_id  INTEGER NOT NULL UNIQUE REFERENCES vacancies(id),
            text        TEXT NOT NULL,
            model_note  TEXT,
            created_at  TEXT NOT NULL
        );
        """
    )


def _m005_lead_actions(conn: sqlite3.Connection) -> None:
    """v5: lead lifecycle in the chat — actions on sent leads and the letter message id for cleanup."""
    conn.executescript(
        """
        CREATE TABLE lead_actions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            vacancy_id  INTEGER NOT NULL REFERENCES vacancies(id),
            action      TEXT NOT NULL,   -- liked / disliked / responded / auto_responded / deferred / closed_stale
            reason      TEXT,
            created_at  TEXT NOT NULL
        );
        CREATE INDEX idx_lead_actions_vacancy ON lead_actions(vacancy_id);
        """
    )
    conn.execute("ALTER TABLE digest_items ADD COLUMN letter_message_id INTEGER")


def _m006_site(conn: sqlite3.Connection) -> None:
    """v7: second source. `site` = hh | profi; profi rows use hh_id = 'profi:<order id>' (the UNIQUE stays valid)."""
    conn.execute("ALTER TABLE vacancies ADD COLUMN site TEXT NOT NULL DEFAULT 'hh'")
    conn.execute("CREATE INDEX idx_vacancies_site_status ON vacancies(site, status)")


def _m007_employer_id(conn: sqlite3.Connection) -> None:
    """v8: one lead per company. hh.ru `company.id` as a stable employer key; backfilled from the stored vacancyView."""
    conn.execute("ALTER TABLE vacancies ADD COLUMN employer_id TEXT")
    conn.execute("UPDATE vacancies SET employer_id = CAST(json_extract(raw_json, '$.company.id') AS TEXT) "
                 "WHERE site = 'hh' AND raw_json IS NOT NULL AND json_valid(raw_json) "
                 "AND json_extract(raw_json, '$.company.id') IS NOT NULL")
    conn.execute("CREATE INDEX idx_vacancies_employer_id ON vacancies(employer_id)")
    conn.execute("CREATE INDEX idx_vacancies_employer ON vacancies(employer)")


def _m008_accept_temporary(conn: sqlite3.Connection) -> None:
    """v8.2: what hh itself says about the contract form, instead of guessing it from the description.

    `accept_temporary` — the hh search filter "Оформление по ГПХ или по совместительству";
    `civil_law_contracts` — JSON list of forms besides ТК РФ the employer accepts
    (SELF_EMPLOYED / INDIVIDUAL_ENTREPRENEUR / INDIVIDUAL_PERSON).
    No backfill: neither was ever stored, old rows stay empty and fill in on the next crawl.
    """
    conn.execute("ALTER TABLE vacancies ADD COLUMN accept_temporary INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE vacancies ADD COLUMN civil_law_contracts TEXT")


def _m009_employers(conn: sqlite3.Connection) -> None:
    """v9.0: what the open web says about a company — one dossier per employer, reused by all its vacancies.

    Keyed by hh.ru `company.id`, the same key as "one lead per company" (`vacancies.employer_id`), so a company
    is researched once and the answer serves every letter. `brief` is the model's validated JSON, `sources` the
    URLs it read; `found = 0` records "looked and found nothing" so the next letter does not pay for it again.
    """
    conn.execute(
        """CREATE TABLE employers (
               employer_id    TEXT PRIMARY KEY,
               name           TEXT,
               found          INTEGER NOT NULL DEFAULT 0,
               brief          TEXT,           -- JSON: CompanyBrief as the model returned it
               sources        TEXT,           -- JSON list of URLs the model actually read
               researched_at  TEXT NOT NULL
           )"""
    )


def _m010_negotiation_state(conn: sqlite3.Connection) -> None:
    """v9.7: what the employer actually answered, not just that it answered something.

    `has_chat` only said "somebody wrote back" and was never read by any code. hh.ru carries the state
    of the conversation itself (`lastState`: RESPONSE / INTERVIEW / DISCARD), and the parser already
    produced it — it was thrown away at the door. An invitation is what the method is for; a rejection
    is a failure. Both are needed to calibrate the score bands (decision #42).
    """
    conn.execute("ALTER TABLE vacancies ADD COLUMN negotiation_state TEXT")
    conn.execute("ALTER TABLE vacancies ADD COLUMN negotiation_seen_at TEXT")


def _m011_letter_rules(conn: sqlite3.Connection) -> None:
    """v9.9: which version of the letter rules the stored text was written under (decision #50).

    A letter is written the day the lead is found and can leave the queue days later, so a rules change
    (the prompt, the profile, the resume) left the stored text quietly breaking a rule that now exists —
    that is how «Отдельно для тех, кто ведёт подбор:» reached the owner two days after it was banned.
    NULL means «rules unknown» and therefore stale: existing letters all belong to sent/skipped vacancies,
    which the queue never looks at, so nothing is rewritten because of this column.
    """
    conn.execute("ALTER TABLE cover_letters ADD COLUMN rules_hash TEXT")


def _m012_negotiation_events(conn: sqlite3.Connection) -> None:
    """v9.10: the history of a conversation, not just its latest state (decision #48).

    `negotiation_state` is overwritten on every sync and `negotiation_seen_at` was written but never read,
    so "how long until the company answered" and "RESPONSE → DISCARD" could not be computed at all — and
    those are exactly what the owner wants to learn from. A row is appended only when the state actually
    changes, so three syncs a day over 60 responses cost nothing.
    """
    conn.execute("""CREATE TABLE negotiation_events (
                        id INTEGER PRIMARY KEY,
                        vacancy_id INTEGER NOT NULL,
                        state TEXT,
                        has_messages INTEGER NOT NULL DEFAULT 0,
                        seen_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX ix_negotiation_events ON negotiation_events(vacancy_id, seen_at)")
    # Seed from what the snapshot already knows, so the history does not start empty.
    conn.execute("""INSERT INTO negotiation_events(vacancy_id, state, has_messages, seen_at)
                    SELECT id, negotiation_state, has_chat, COALESCE(negotiation_seen_at, updated_at)
                      FROM vacancies WHERE negotiation_state IS NOT NULL""")


def _m013_letter_context(conn: sqlite3.Connection) -> None:
    """v9.11: what the letter was written with, so a rewrite keeps it and a change makes the letter stale.

    `owner_hint` — the wish the owner typed in `/letter <id> <пожелание>`; a rewrite after a rules change used to
    drop it silently. `with_dossier` — whether a company dossier was available when the text was written: a letter
    written blind stays "current" forever otherwise, while the card next to it already shows «🏭 О компании».
    """
    conn.execute("ALTER TABLE cover_letters ADD COLUMN owner_hint TEXT")
    conn.execute("ALTER TABLE cover_letters ADD COLUMN with_dossier INTEGER NOT NULL DEFAULT 0")


def _m014_floor(conn: sqlite3.Connection) -> None:
    """v9.12: the daily floor (decision #52). `evaluations.floor = 1` marks a vacancy taken into the queue below the
    threshold because too few leads went out that day; the noon clean-up (`reject_below`) leaves such rows alone and
    /stats slices them separately, so the owner can see whether "near leads" ever get answered."""
    conn.execute("ALTER TABLE evaluations ADD COLUMN floor INTEGER NOT NULL DEFAULT 0")


def _m015_lead_kind(conn: sqlite3.Connection) -> None:
    """v9.13: a lead can be a *company*, not only a vacancy (decision #53).

    `vacancies.lead_kind` — 'vacancy' (an hh.ru vacancy or a profi.ru order the owner answers) or 'company' (a panel
    builder, a design bureau or an ОВЕН integrator found through a non-programmer vacancy or a catalogue; the letter is
    a partnership offer, not a response). `evaluations.offer_focus` — what the company evaluation says is worth
    offering to this company (JSON list), read by the letter prompt.
    """
    conn.execute("ALTER TABLE vacancies ADD COLUMN lead_kind TEXT NOT NULL DEFAULT 'vacancy'")
    conn.execute("ALTER TABLE evaluations ADD COLUMN offer_focus TEXT")


def _m016_employer_contacts(conn: sqlite3.Connection) -> None:
    """v9.22: contacts of an organisation — e-mail addresses and web domains (decision #64).

    "One company — one lead" knew a company by its hh.ru id or name only, so a firm listed in the ОВЕН catalogue
    (`owen:<tag>`) and the same firm on hh.ru were two strangers and one inbox could get two letters. Every source of
    an address writes here (`repo.record_contacts`): the catalogue entry, the company dossier, the vacancy page's
    `companySiteUrl`. `repo.linked_employer_ids` joins employers that share a key.

    Backfill: catalogue rows (`raw_json.emails` / `.site`) and dossiers with `found = 1` (`brief.contact_email` /
    `.website`). hh.ru rows cannot be backfilled — `trim_vacancy_view` dropped the site until now; they link from
    the next page fetch. Inline INSERTs on purpose: a migration must not call `repo` (repo imports db).
    """
    import json as _json
    from hh_scout.pipeline.contacts import contact_keys

    conn.executescript(
        """
        BEGIN;
        CREATE TABLE employer_contacts (
            employer_id TEXT NOT NULL,
            kind        TEXT NOT NULL CHECK (kind IN ('email', 'domain')),
            value       TEXT NOT NULL,
            updated_at  TEXT NOT NULL,
            PRIMARY KEY (employer_id, kind, value)
        );
        CREATE INDEX idx_employer_contacts_value ON employer_contacts(kind, value);
        COMMIT;
        """
    )
    now = utcnow()
    found: list[tuple[str, str, str, str]] = []
    for r in conn.execute("SELECT employer_id, raw_json FROM vacancies WHERE site = 'owen' AND employer_id IS NOT NULL "
                          "AND raw_json IS NOT NULL AND json_valid(raw_json)").fetchall():
        raw = _json.loads(r["raw_json"]) or {}
        for kind, value in contact_keys(raw.get("emails") or [], [raw.get("site")]):
            found.append((r["employer_id"], kind, value, now))
    for r in conn.execute("SELECT employer_id, brief FROM employers WHERE found = 1 AND brief IS NOT NULL "
                          "AND json_valid(brief)").fetchall():
        brief = _json.loads(r["brief"]) or {}
        for kind, value in contact_keys([brief.get("contact_email")], [brief.get("website")]):
            found.append((r["employer_id"], kind, value, now))
    if found:
        conn.executemany("INSERT OR IGNORE INTO employer_contacts(employer_id, kind, value, updated_at) VALUES (?,?,?,?)", found)
        log.info("Контакты компаний из каталога и досье: %d ключей записано", len(found))


def _m017_area_path(conn: sqlite3.Connection) -> None:
    """v9.23: `vacancies.area_path` — hh.ru's `area.path` (".113.225.2114.131.": country, [federal district,] region,
    city), so the rules stage can tell the region of a card without the areas dictionary (decision #65: no vacancies
    from Crimea and the four regions annexed in 2022). Backfilled from the stored vacancy page (`raw_json.area.path`,
    or `.regionId` when the page had no path); cards never opened stay NULL — the rule does not guess by city name.
    """
    conn.execute("ALTER TABLE vacancies ADD COLUMN area_path TEXT")
    conn.execute("""UPDATE vacancies SET area_path = COALESCE(json_extract(raw_json, '$.area.path'),
                                                            '.' || json_extract(raw_json, '$.area.regionId') || '.')
                    WHERE site = 'hh' AND raw_json IS NOT NULL AND json_valid(raw_json)
                      AND (json_extract(raw_json, '$.area.path') IS NOT NULL
                           OR json_extract(raw_json, '$.area.regionId') IS NOT NULL)""")


def _m018_employer_casefold_index(conn: sqlite3.Connection) -> None:
    """v9.46: an index on `casefold(employer)` — the name half of `repo.same_employer_sql`.

    Every "does this company already have a lead / an answer / a defence mark" check (`repo.employer_lead`,
    `employer_responded`, `defense_employer`) matched the name with `casefold(v.employer) = casefold(?)`, which no plain
    index serves: a full scan of the table through the Python function, ~46 ms on 15k rows, two or three times per
    row swept. The dedup sweeps at the start of a sitting (`dedup.revive_orphans`, `skip_covered`) ran 15 s – 2.5 min
    and held the write lock the whole time, so a card button pressed meanwhile hung and its callback expired
    (31.10). With this index the same check is a lookup (~0.1 ms); the planner joins it with
    `idx_vacancies_employer_id` as MULTI-INDEX OR.

    `casefold` is registered in `db.connect` as deterministic, which is what an expression index requires. A connection
    without it (the `sqlite3` shell) still reads the table, but an UPDATE of `employer` or a DELETE there fails with
    «unknown function: casefold()» — do such writes through Python (`hh_scout.pipeline.prefilter --requeue-reason`, a
    one-off script with `db.connect`)."""
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vacancies_employer_cf ON vacancies(casefold(employer))")


def _m019_last_seen(conn: sqlite3.Connection) -> None:
    """v9.59 (decision #88): when the search last showed this vacancy, and the publication date it carried then.

    A known `hh_id` used to be dropped silently on every later sighting, so nothing said whether a vacancy seen a month
    ago was still open: «ищут давно» only counted a role re-posted under a new number. `last_seen_at` is written by
    `repo.insert_card` for a card already known; `published_last` keeps hh's latest publication date beside the first
    one (`published_at`), which shows how often employers bump. Backfilled with the first sighting — «seen once»."""
    conn.execute("ALTER TABLE vacancies ADD COLUMN last_seen_at TEXT")
    conn.execute("ALTER TABLE vacancies ADD COLUMN published_last TEXT")
    conn.execute("UPDATE vacancies SET last_seen_at = first_seen_at, published_last = published_at")


def _m020_details_at(conn: sqlite3.Connection) -> None:
    """v9.62 (decision #93): when the vacancy page was last read, and whether it must be read again before the lead
    goes anywhere.

    A page read weeks ago said nothing about today: after the bridge outage of December 2026 half of a day's cards
    were found three weeks earlier, and part of those vacancies were already in the archive. `details_at` is written
    by `repo.save_details` and `repo.confirm_details`; `recheck = 1` holds an hh.ru row out of evaluation, letters and
    the chat until a sitting re-reads its page (`repo.mark_stale_details`). Backfilled with the first sighting — the
    oldest the page can be, so an old row is re-read once rather than trusted."""
    conn.execute("ALTER TABLE vacancies ADD COLUMN details_at TEXT")
    conn.execute("ALTER TABLE vacancies ADD COLUMN recheck INTEGER NOT NULL DEFAULT 0")
    conn.execute("UPDATE vacancies SET details_at = first_seen_at WHERE site = 'hh' AND raw_json IS NOT NULL")


MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [
    _m001_initial,
    _m002_triage_columns,
    _m003_lead_scoring,
    _m004_cover_letters,
    _m005_lead_actions,
    _m006_site,
    _m007_employer_id,
    _m008_accept_temporary,
    _m009_employers,
    _m010_negotiation_state,
    _m011_letter_rules,
    _m012_negotiation_events,
    _m013_letter_context,
    _m014_floor,
    _m015_lead_kind,
    _m016_employer_contacts,
    _m017_area_path,
    _m018_employer_casefold_index,
    _m019_last_seen,
    _m020_details_at,
]


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations; returns the resulting schema version."""
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for version, step in enumerate(MIGRATIONS, start=1):
        if version <= current:
            continue
        log.info("Применяю миграцию БД %d (%s)", version, step.__name__)
        # Each step manages its own transaction (executescript issues an implicit COMMIT first).
        step(conn)
        conn.execute(f"PRAGMA user_version = {version}")
    return conn.execute("PRAGMA user_version").fetchone()[0]


def open_db(path: Path | str) -> sqlite3.Connection:
    conn = connect(path)
    version = migrate(conn)
    log.info("БД %s открыта, версия схемы %d", path, version)
    return conn


# --- tiny key/value helpers used by several modules -------------------------

def kv_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM kv WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
