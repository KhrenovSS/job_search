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


def _state(ids_dates, has_next, page=0, date_to=None):
    return {"userType": "applicant", "vacancySearchResult": {
        "criteria": {"page": page, "date_to": date_to}, "totalResults": 999,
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


# --- date windows (decision #98) ------------------------------------------------------------

def _deep_site(loads_dates, honours_window=True):
    """One vacancy a day; 2 per page. A window answers with what was published up to its `date_to`."""
    from urllib.parse import parse_qs, urlsplit

    def pages(url, page):
        q = parse_qs(urlsplit(url).query)
        to = q.get("date_to", [None])[0]
        loads_dates.append((to, page))
        ages = [a + 0.1 for a in range(0, 20)]
        if to and honours_window:
            assert "date_from" in q and "search_period" not in q
            end = datetime.strptime(to, "%d.%m.%Y %H:%M:%S").replace(tzinfo=mod.TZ)
            ages = [a for a in ages if datetime.now(timezone.utc) - timedelta(days=a) <= end + timedelta(seconds=2)]
        cut = ages[page * 2:page * 2 + 2]
        return _state([(1000 + int(a), _iso(a)) for a in cut], has_next=len(ages) > page * 2 + 2, page=page,
                      date_to=to if honours_window else None)
    return pages


def _broken_for(days, conn):
    repo.insert_card(conn, _card(1), "search:0", "regional")
    conn.execute("UPDATE vacancies SET first_seen_at = ?, last_seen_at = ?", (_iso(days), _iso(days)))


def test_catchup_goes_on_in_date_windows_past_the_page_cap(monkeypatch):
    conn, seen = _db(), []
    _broken_for(15, conn)
    monkeypatch.setattr(mod, "DEEP_MAX_PAGES", 3)
    monkeypatch.setattr(mod, "WINDOW_OVERLAP_CARDS", 1)
    _collector(monkeypatch, conn, _deep_site(seen), [], catchup_max_days=21).run()
    got = {int(r["hh_id"]) - 1000 for r in conn.execute("SELECT hh_id FROM vacancies WHERE hh_id != '1'")}
    assert got >= set(range(0, 15))                              # nothing between now and the break is missed
    assert len({to for to, _ in seen if to}) >= 2                # it took more than one window
    assert json.loads(kv_get(conn, mod.KV_GAP_PROGRESS)) == {"regional/search:0": -1}


def test_a_window_is_resumed_in_the_next_sitting(monkeypatch):
    conn, seen = _db(), []
    kv_set(conn, mod.KV_GAP_FROM, _iso(15))
    kv_set(conn, mod.KV_GAP_PROGRESS, json.dumps({"regional/search:0": {"to": _iso(9), "page": 1}}))
    _collector(monkeypatch, conn, _deep_site(seen), [], catchup_max_days=21).run()
    assert [p for to, p in seen if to] == [1, 2, 3]
    assert json.loads(kv_get(conn, mod.KV_GAP_PROGRESS)) == {"regional/search:0": -1}


def test_an_ignored_window_keeps_the_place_and_costs_one_page(monkeypatch):
    conn, seen = _db(), []
    at = {"to": _iso(9), "page": 0}
    kv_set(conn, mod.KV_GAP_FROM, _iso(15))
    kv_set(conn, mod.KV_GAP_PROGRESS, json.dumps({"regional/search:0": at}))
    _collector(monkeypatch, conn, _deep_site(seen, honours_window=False), [], catchup_max_days=21).run()
    assert len([1 for to, _ in seen if to]) == 1
    assert json.loads(kv_get(conn, mod.KV_GAP_PROGRESS)) == {"regional/search:0": at}


def test_a_promoted_old_card_on_top_does_not_end_the_catchup():
    task = mod.SearchTask("regional", 0, "Q", mode=mod.MODE_CATCHUP, stop_before=_iso(15), next_page=2, max_pages=30)
    page = mod.SearchPage(total=99, page=1, has_next=True, user_type="applicant", criteria={},
                          cards=[_card(1, _iso(40))] + [_card(i, _iso(5)) for i in range(2, 30)])
    mod.Collector._advance_catchup(task, page)
    assert not task.done


# --- open for responses (decision #98) --------------------------------------------------------

def test_a_vacancy_closed_for_responses_is_not_a_lead():
    from dataclasses import replace
    from pathlib import Path

    from hh_scout.browser.hh_pages import parse_vacancy

    state = json.loads((Path(__file__).parent / "fixtures" / "vacancy_page_magritte.json").read_text(encoding="utf-8"))
    closed = replace(parse_vacancy(state), closed_for_applicants=True)
    conn = _db()
    repo.insert_card(conn, _card(closed.hh_id), "search:0", "regional")
    assert repo.save_details(conn, closed) == "skipped"
    assert conn.execute("SELECT skip_reason FROM vacancies").fetchone()[0] == "closed_for_applicants"
    assert repo.confirm_details(conn, closed) == "closed_for_applicants"
    assert repo.confirm_details(conn, replace(closed, closed_for_applicants=False)) == "open"


# --- no access to the vacancy (decision #99) ---------------------------------------------------

def _blank_state(hh_id="137294688", **fields):
    """What hh.ru serves for «у вас нет доступа к этой вакансии» (27.12.2026): the id, everything else blank."""
    return {"vacancyView": {"vacancyId": int(hh_id), "name": "", "compensation": {}, "area": None,
                            "company": {"visibleName": "", "@trusted": False}, "address": {}, **fields}}


def test_a_vacancy_without_access_is_not_a_lead():
    from hh_scout.browser.hh_pages import parse_vacancy

    detail = parse_vacancy(_blank_state())
    assert detail.no_access and not detail.archived
    conn = _db()
    repo.insert_card(conn, _card(detail.hh_id), "search:0", "regional")
    title = conn.execute("SELECT title FROM vacancies").fetchone()[0]
    assert repo.save_details(conn, detail) == "skipped"
    assert tuple(conn.execute("SELECT title, skip_reason FROM vacancies").fetchone()) == (title, "no_access")
    conn.execute("UPDATE vacancies SET status = 'evaluated', skip_reason = NULL, recheck = 1")
    assert repo.confirm_details(conn, detail) == "no_access"   # a held lead leaves on the re-read too (decision #93)
    assert tuple(conn.execute("SELECT status, skip_reason, recheck FROM vacancies").fetchone()) == ("skipped", "no_access", 0)


def test_one_blank_field_is_not_a_lost_access():
    from hh_scout.browser.hh_pages import parse_vacancy

    assert not parse_vacancy(_blank_state(name="Инженер АСУ ТП")).no_access
    assert not parse_vacancy(_blank_state(description="<p>Программирование ПЛК</p>")).no_access
