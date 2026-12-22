"""v9.59: «still searching» mark (#88), the narrow liveness walk (#88) and the catch-up after a break (#89)."""
import json
import random
from datetime import datetime, timedelta, timezone

from hh_scout.browser.hh_pages import VacancyCard
from hh_scout.config import Settings
from hh_scout.db import connect, kv_get, kv_set, migrate, utcnow
from hh_scout.pipeline import collector as mod
from hh_scout.pipeline import outcomes, repo


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(microsecond=0).isoformat()


def _card(i, published=None, archived=False):
    return VacancyCard(hh_id=str(i), title="Программист ПЛК", employer="ООО Завод", url=f"https://hh.ru/vacancy/{i}",
                       area_name="Москва", work_format="office", employment="full", compensation=None,
                       published_at=published or _iso(0), archived=archived, employer_id="77")


def _db():
    conn = connect(":memory:")
    migrate(conn)
    return conn


def _state(ids_dates, has_next, page=0):
    return {"userType": "applicant", "vacancySearchResult": {
        "criteria": {"page": page}, "totalResults": 999,
        "paging": {"next": {"page": page + 1, "disabled": False}} if has_next else None,
        "vacancies": [{"vacancyId": i, "name": f"Инженер {i}", "company": {"name": "ООО", "id": 5}, "area": {"name": "Москва"},
                       "workFormats": [{"workFormatsElement": ["ON_SITE"]}], "employmentForm": "FULL",
                       "compensation": {"noCompensation": {}}, "publicationTime": {"$": d}} for i, d in ids_dates]}}


class Site:
    """A fake hh.ru: `pages(url, page)` → state. Counts loads against the budget like the real session."""

    def __init__(self, pages, loads):
        self.pages, self.loads, self.budget = pages, loads, 0

    def session(self, budget):
        self.budget = budget
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    @property
    def page_loads(self):
        return len(self._mine)

    def open(self, url):
        from hh_scout.browser.session import PageBudgetExceeded

        if len(self._mine) >= self.budget:
            raise PageBudgetExceeded("budget")
        self._mine.append(url)
        self.loads.append(url)
        if "negotiations" in url:
            return {"userType": "applicant", "applicantNegotiations": {"topicList": []}}
        page = int(url.split("&page=")[1].split("&")[0]) if "&page=" in url else 0
        return self.pages(url, page)


def _collector(monkeypatch, conn, pages, loads, budget=60, **settings):
    from hh_scout.browser import pacing

    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    monkeypatch.setattr(mod, "SEARCH_QUERIES", ("Q",))
    s = Settings(_env_file=None, daily_page_loads_min=budget, daily_page_loads_max=budget, max_pages_per_query=4,
                 company_channels="", search_passes="regional", **settings)
    site = Site(pages, loads)

    def factory(b):
        site._mine = []
        return site.session(b)

    return mod.Collector(s, conn, session_factory=factory, rng=random.Random(0), page_budget=budget)


# --- «still searching» ------------------------------------------------------------------

def test_a_known_card_seen_again_gets_its_last_sighting_and_latest_publication_date():
    conn = _db()
    assert repo.insert_card(conn, _card(1, published="2026-11-01T10:00:00+03:00"), "search:0", "regional")
    conn.execute("UPDATE vacancies SET first_seen_at = ?, last_seen_at = ?, updated_at = ?", (_iso(20),) * 3)
    before = conn.execute("SELECT * FROM vacancies").fetchone()

    assert not repo.insert_card(conn, _card(1, published="2026-11-20T09:00:00+03:00"), "search:0", "regional")
    row = conn.execute("SELECT * FROM vacancies").fetchone()
    assert row["last_seen_at"] > before["last_seen_at"] and row["published_last"] == "2026-11-20T09:00:00+03:00"
    assert row["published_at"] == "2026-11-01T10:00:00+03:00"       # the first date stays
    assert row["updated_at"] == before["updated_at"]               # the daily gates read it — not touched
    assert repo.employer_searching_days(conn, row) == 20           # one number, alive for 20 days


def test_the_responses_page_and_an_archived_card_do_not_mark_a_vacancy_as_open():
    conn = _db()
    repo.insert_card(conn, _card(1), "search:0", "regional")
    conn.execute("UPDATE vacancies SET first_seen_at = ?, last_seen_at = ?", (_iso(20), _iso(20)))
    repo.insert_card(conn, _card(1), "similar_to_resume", "similar", seen_in_search=False)
    repo.insert_card(conn, _card(1, archived=True), "search:0", "regional")
    assert conn.execute("SELECT last_seen_at FROM vacancies").fetchone()[0] == _iso(20)


def test_searching_days_stop_when_the_company_stops_advertising():
    """Until v9.59 the span ran to «now»: a role seen once in September was «ищут 100 дн.» by December."""
    conn = _db()
    repo.insert_card(conn, _card(1), "search:0", "regional")
    conn.execute("UPDATE vacancies SET first_seen_at = ?, last_seen_at = ?", (_iso(100), _iso(97)))
    row = conn.execute("SELECT * FROM vacancies").fetchone()
    assert repo.employer_searching_days(conn, row) == 3


def test_stats_measure_the_search_length_on_the_day_of_the_letter():
    conn = _db()
    for hh_id, first, sent in (("1", 60, 58), ("2", 60, 30)):     # written on day 2 of the search / on day 30
        conn.execute("INSERT INTO vacancies(hh_id, title, employer, employer_id, url, source, search_pass, status, site, "
                     "applied, first_seen_at, updated_at) VALUES (?,?,?,?,'u','s','regional','sent','hh',1,?,?)",
                     (hh_id, f"Программист ПЛК {hh_id}", f"ООО {hh_id}", hh_id, _iso(first), _iso(first)))
        vid = conn.execute("SELECT id FROM vacancies WHERE hh_id = ?", (hh_id,)).fetchone()["id"]
        conn.execute("INSERT INTO evaluations(vacancy_id,tech_score,salary_score,format_score,role_score,lead_score,total,"
                     "ip_gph_possible,is_agency,employment_hint,company_kind,verdict,pitch_hint,red_flags,created_at) "
                     "VALUES (?,70,0,0,70,70,70,'maybe',0,'staff','integrator','v','p','[]',?)", (vid, utcnow()))
        conn.execute("INSERT INTO digests(sent_at, items_count, collected_count, note) VALUES (?, 1, 1, 't')", (_iso(sent),))
        did = conn.execute("SELECT MAX(id) AS i FROM digests").fetchone()["i"]
        conn.execute("INSERT INTO digest_items(digest_id, vacancy_id, position) VALUES (?,?,1)", (did, vid))
        repo.add_action(conn, vid, "responded")
    rows = {r["vacancy_id"]: r for r in repo.outcome_rows(conn, "2000-01-01")}
    days = sorted(int(r["searching_days"]) for r in rows.values())
    assert days == [2, 30]
    assert sorted(outcomes._by_searching(r) for r in rows.values()) == ["ищут 14+ дн.", "свежая вакансия"]


# --- the liveness walk --------------------------------------------------------------------

def test_liveness_walks_every_page_once_a_day_and_marks_known_vacancies(monkeypatch):
    conn = _db()
    repo.insert_card(conn, _card(501), "search:0", "regional")
    conn.execute("UPDATE vacancies SET first_seen_at = ?, last_seen_at = ?", (_iso(25), _iso(25)))

    def pages(url, page):
        if "search_field=name" in url:   # the narrow query: two pages, nothing new on either
            assert "search_period=30" in url
            return _state([(501, _iso(25))], has_next=page == 0, page=page)
        assert "search_period=2" in url
        return _state([(1, _iso(0))], has_next=False)

    loads = []
    c = _collector(monkeypatch, conn, pages, loads, liveness_period_days=30)
    c.run()
    assert sum("search_field=name" in u for u in loads) == 2                      # page 0 had nothing new and the walk went on
    assert conn.execute("SELECT last_seen_at > first_seen_at FROM vacancies WHERE hh_id='501'").fetchone()[0] == 1
    assert kv_get(conn, mod.KV_LIVENESS_DONE)

    loads2 = []
    _collector(monkeypatch, conn, pages, loads2, liveness_period_days=30).run()
    assert not any("search_field=name" in u for u in loads2)                      # done for today


def test_liveness_is_off_by_default(monkeypatch):
    conn, loads = _db(), []
    _collector(monkeypatch, conn, lambda url, page: _state([(1, _iso(0))], has_next=False), loads).run()
    assert not any("search_field=name" in u for u in loads)


# --- catch-up after a break ----------------------------------------------------------------

def _gap_site():
    """Six pages by date: page 0 fresh, pages 1–3 published during a 10-day break, page 4 from before it."""
    def pages(url, page):
        ages = {0: 0.1, 1: 2, 2: 5, 3: 8, 4: 11, 5: 12}
        return _state([(1000 + page, _iso(ages[page]))], has_next=page < 5, page=page)
    return pages


def test_a_break_in_collection_stretches_the_period_and_reads_back_to_the_break(monkeypatch):
    conn = _db()
    repo.insert_card(conn, _card(1), "search:0", "regional")
    conn.execute("UPDATE vacancies SET first_seen_at = ?, last_seen_at = ?", (_iso(10), _iso(10)))
    loads = []
    c = _collector(monkeypatch, conn, _gap_site(), loads, catchup_max_days=21)
    stats = c.run()
    search = [u for u in loads if "negotiations" not in u]
    # fresh task: page 0 (new), page 1 (new), … up to its cap of 4 pages; the catch-up starts at page 1, period 12 days (10 full days + the started one + a margin)
    catch = [u for u in search if "search_period=12" in u]
    assert catch and all("&page=" in u for u in catch)               # page 0 is never loaded twice
    assert max(int(u.split("&page=")[1]) for u in catch) == 4       # page 4 is older than the break → stop, page 5 untouched
    assert json.loads(kv_get(conn, mod.KV_GAP_PROGRESS)) == {"regional/search:0": -1}
    assert stats.new_vacancies == 5                                  # 1000…1004

    loads2 = []
    _collector(monkeypatch, conn, _gap_site(), loads2, catchup_max_days=21).run()
    assert kv_get(conn, mod.KV_GAP_FROM) is None and not any("search_period=12" in u for u in loads2)


def test_catchup_resumes_from_the_page_it_reached_when_the_budget_ran_out(monkeypatch):
    conn = _db()
    repo.insert_card(conn, _card(1), "search:0", "regional")
    conn.execute("UPDATE vacancies SET first_seen_at = ?, last_seen_at = ?", (_iso(10), _iso(10)))
    kv_set(conn, mod.KV_GAP_FROM, _iso(10))
    kv_set(conn, mod.KV_GAP_PROGRESS, json.dumps({"regional/search:0": 3}))
    for i in range(1000, 1003):   # pages 0–2 are known already
        repo.insert_card(conn, _card(i), "search:0", "regional")
    loads = []
    _collector(monkeypatch, conn, _gap_site(), loads, catchup_max_days=21).run()
    catch = [int(u.split("&page=")[1]) for u in loads if "search_period=12" in u]
    assert catch == [3, 4]


def test_no_catchup_without_the_setting_or_without_a_break(monkeypatch):
    conn = _db()
    repo.insert_card(conn, _card(1), "search:0", "regional")
    conn.execute("UPDATE vacancies SET first_seen_at = ?, last_seen_at = ?", (_iso(10), _iso(10)))
    _collector(monkeypatch, conn, _gap_site(), []).run()                          # CATCHUP_MAX_DAYS=0
    assert kv_get(conn, mod.KV_GAP_FROM) is None
    _collector(monkeypatch, conn, _gap_site(), [], catchup_max_days=21).run()     # last sighting is minutes old now
    assert kv_get(conn, mod.KV_GAP_FROM) is None
