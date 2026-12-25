import json
import random

import pytest

from hh_scout.browser.session import HHBlocked, PageBudgetExceeded
from hh_scout.config import Settings
from hh_scout.db import connect, migrate
from hh_scout.pipeline import repo
from hh_scout.pipeline.details import DetailsFetcher


class FakeSession:
    def __init__(self, budget, states, log):
        self.page_budget, self.page_loads, self.states, self.log = budget, 0, states, log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def open(self, url):
        if self.page_loads >= self.page_budget:
            raise PageBudgetExceeded("b")
        self.page_loads += 1
        self.log.append(url)
        state = self.states[url.rsplit("/", 1)[1]]
        if isinstance(state, Exception):   # a page the browser could not read (v9.34)
            raise state
        return state


def _db_with(ids_prio):
    conn = connect(":memory:")
    migrate(conn)
    for hh_id, prio in ids_prio:
        conn.execute("INSERT INTO vacancies(hh_id,title,url,source,search_pass,status,triage_priority,published_at,first_seen_at,updated_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?)", (hh_id, "t", "u", "s", "regional", "to_fetch", prio, "2026-09-08", "t", "t"))
    return conn


def test_details_saves_trimmed_json_in_priority_order(monkeypatch, vacancy_state):
    from hh_scout.browser import pacing
    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    conn = _db_with([("136519902", 2), ("999", 1), ("777", 3)])
    archived = json.loads(json.dumps(vacancy_state))
    archived["vacancyView"]["vacancyId"] = 999
    archived["vacancyView"]["status"]["archived"] = True
    weird = {"vacancyView": {"vacancyId": 777, "name": "x", "status": {}}}
    states = {"136519902": vacancy_state, "999": archived, "777": weird}
    loads = []
    settings = Settings(_env_file=None)
    f = DetailsFetcher(settings, conn, session_factory=lambda b: FakeSession(b, states, loads), rng=random.Random(0), page_budget=10)
    stats = f.run()
    assert [u.rsplit("/", 1)[1] for u in loads] == ["999", "136519902", "777"]  # priority 1 first
    rows = {r["hh_id"]: r for r in conn.execute("SELECT * FROM vacancies")}
    main = rows["136519902"]
    assert main["status"] == "prefiltered"
    raw = json.loads(main["raw_json"])
    assert "description" in raw and "CODESYS" in json.dumps(raw["keySkills"], ensure_ascii=False)
    assert "logos" not in json.dumps(raw)  # trimmed
    assert main["salary_from"] == 121800 and main["salary_to"] == 156600  # 140k/180k gross -> net
    assert rows["999"]["status"] == "skipped" and rows["999"]["skip_reason"] == "archived"
    assert rows["777"]["status"] == "prefiltered"  # minimal but valid vacancyView
    assert stats.page_loads == 3 and stats.outcomes["prefiltered"] == 2


def test_details_respects_budget(monkeypatch, vacancy_state):
    from hh_scout.browser import pacing
    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    conn = _db_with([("1", 1), ("2", 1), ("3", 1)])
    st = json.loads(json.dumps(vacancy_state))
    states = {}
    for i in ("1", "2", "3"):
        s2 = json.loads(json.dumps(st))
        s2["vacancyView"]["vacancyId"] = int(i)
        states[i] = s2
    f = DetailsFetcher(Settings(_env_file=None), conn, session_factory=lambda b: FakeSession(b, states, []), rng=random.Random(1), page_budget=2)
    stats = f.run()
    assert stats.page_loads == 2 and "лимит" in stats.stopped_reason
    assert repo.count_by_status(conn) == {"prefiltered": 2, "to_fetch": 1}


def test_page_loads_today_and_run_metrics():
    conn = connect(":memory:")
    migrate(conn)
    rid = repo.start_run(conn, "manual")
    repo.finish_run(conn, rid, "ok", page_loads=7, prefiltered=3)
    conn.execute("INSERT INTO runs(started_at,status,trigger,page_loads) VALUES ('2020-01-01T00:00:00+00:00','ok','manual',99)")
    assert repo.page_loads_today(conn) == 7
    from datetime import datetime, timedelta
    from hh_scout.config import TZ
    w = repo.work_totals(conn, datetime.now(TZ) - timedelta(hours=24))
    assert w == {"sittings": 0, "page_loads": 7}  # manual runs count pages but are not sittings
    from hh_scout.db import utcnow
    conn.execute("INSERT INTO runs(started_at,status,trigger,page_loads) VALUES (?, 'ok', 'schedule', 30)", (utcnow(),))
    assert repo.work_totals(conn, datetime.now(TZ) - timedelta(hours=24)) == {"sittings": 1, "page_loads": 37}


def test_expire_low_priority_drops_only_old_priority_3():
    from datetime import datetime, timedelta, timezone

    conn = connect(":memory:")
    migrate(conn)
    old = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
    fresh = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    rows = [("a", 3, old), ("b", 3, fresh), ("c", 1, old), ("d", None, old), ("e", 2, old)]
    for hh_id, prio, upd in rows:
        conn.execute("INSERT INTO vacancies(hh_id,title,url,source,search_pass,status,triage_priority,published_at,first_seen_at,updated_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?)", (hh_id, "t", "u", "s", "regional", "to_fetch", prio, "2026-09-08", "t", upd))
    conn.execute("UPDATE vacancies SET status='sent' WHERE hh_id='e'")
    assert repo.expire_low_priority(conn, 3) == 2  # a (old, prio 3) and d (old, no priority = 3)
    got = {r["hh_id"]: (r["status"], r["skip_reason"]) for r in conn.execute("SELECT hh_id, status, skip_reason FROM vacancies")}
    assert got["a"] == ("skipped", "low_priority_expired") and got["d"] == ("skipped", "low_priority_expired")
    assert got["b"][0] == "to_fetch" and got["c"][0] == "to_fetch" and got["e"][0] == "sent"


def _db_channels(rows):
    conn = connect(":memory:")
    migrate(conn)
    for hh_id, search_pass, prio, published in rows:
        conn.execute("INSERT INTO vacancies(hh_id,title,url,source,search_pass,status,triage_priority,published_at,first_seen_at,updated_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?)", (hh_id, "t", "u", "s", search_pass, "to_fetch", prio, published, "t", "t"))
    return conn


def _states_for(ids, vacancy_state):
    states = {}
    for i in ids:
        s2 = json.loads(json.dumps(vacancy_state))
        s2["vacancyView"]["vacancyId"] = int(i)
        s2["vacancyView"]["company"]["id"] = int(i)   # distinct employers: no duplicate_employer collapse
        states[i] = s2
    return states


def test_details_share_pages_between_channels(monkeypatch, vacancy_state):
    """23.09: fresh vacancy cards always won and admitted plant companies were never opened. With shares an older
    plant row gets its turn; a hot (priority 1-2) card still goes first."""
    from hh_scout.browser import pacing
    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    rows = [(str(100 + i), "regional", 3, f"2026-09-23T10:{i:02d}") for i in range(6)]
    rows += [(str(200 + i), "plant", 3, f"2026-09-20T10:{i:02d}") for i in range(6)]
    rows += [("300", "regional", 1, "2026-09-01")]
    conn = _db_channels(rows)
    states = _states_for([r[0] for r in rows], vacancy_state)
    loads = []
    settings = Settings(_env_file=None, details_channel_shares="vacancy:0.5,plant:0.5")
    f = DetailsFetcher(settings, conn, session_factory=lambda b: FakeSession(b, states, loads), rng=random.Random(0), page_budget=5)
    stats = f.run()
    opened = [u.rsplit("/", 1)[1] for u in loads]
    assert opened[0] == "300"                                   # priority 1 first
    assert sum(1 for i in opened if i.startswith("2")) == 2     # plant gets its half of the rest
    assert stats.channels == {"vacancy": 3, "plant": 2}


def test_details_unused_share_flows_to_others(monkeypatch, vacancy_state):
    from hh_scout.browser import pacing
    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    rows = [(str(100 + i), "regional", 3, f"2026-09-23T10:{i:02d}") for i in range(4)]
    conn = _db_channels(rows)
    states = _states_for([r[0] for r in rows], vacancy_state)
    loads = []
    settings = Settings(_env_file=None, details_channel_shares="vacancy:0.2,plant:0.8")
    f = DetailsFetcher(settings, conn, session_factory=lambda b: FakeSession(b, states, loads), rng=random.Random(0), page_budget=4)
    assert f.run().page_loads == 4                              # no plant rows: vacancies take the whole budget


def test_channel_shares_validation():
    import pytest
    assert Settings(_env_file=None, details_channel_shares="").details_channel_shares_map == {}
    assert Settings(_env_file=None).details_channel_shares_map["plant"] == 0.20   # v9.38
    for bad in ("plant:1.5", "plant", "vacancy:0.7,plant:0.5"):
        with pytest.raises(ValueError):
            Settings(_env_file=None, details_channel_shares=bad)


def test_details_withdraws_a_blocked_region_seen_only_on_the_page(monkeypatch, vacancy_state):
    """Decision #65: the card had no `area.path`, the vacancy page says Симферополь → skipped before evaluation,
    and the row remembers its path for the next sweep."""
    from hh_scout.browser import pacing
    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    conn = _db_with([("136519902", 1), ("555", 2)])
    crimea = json.loads(json.dumps(vacancy_state))
    crimea["vacancyView"]["vacancyId"] = 555
    crimea["vacancyView"]["area"] = {"@id": 131, "id": 131, "name": "Симферополь", "path": ".113.225.2114.131.", "regionId": 2114}
    states = {"136519902": vacancy_state, "555": crimea}
    f = DetailsFetcher(Settings(_env_file=None), conn, session_factory=lambda b: FakeSession(b, states, []), rng=random.Random(0), page_budget=10)
    stats = f.run()
    rows = {r["hh_id"]: r for r in conn.execute("SELECT * FROM vacancies")}
    assert rows["555"]["status"] == "skipped" and rows["555"]["skip_reason"] == "region:Республика Крым"
    assert rows["555"]["area_path"] == ".113.225.2114.131." and rows["555"]["area_name"] == "Симферополь"
    assert rows["136519902"]["status"] == "prefiltered" and rows["136519902"]["area_path"] == ".113.232.1."
    assert stats.outcomes["skipped"] == 1 and stats.outcomes["prefiltered"] == 1


def _three_states(vacancy_state):
    states = {}
    for i in ("1", "2", "3"):
        s2 = json.loads(json.dumps(vacancy_state))
        s2["vacancyView"]["vacancyId"] = int(i)
        states[i] = s2
    return states


def test_details_parks_a_vacancy_page_without_state_and_goes_on(monkeypatch, vacancy_state):
    """v9.34: hh 137929021 rendered a vacancy page without `HH-Lux-InitialState` five sittings in a row and each
    sitting stopped on it as on a captcha. A vacancy title on such a page means one odd row, not a block."""
    from hh_scout.browser import pacing
    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    conn = _db_with([("1", 1), ("2", 1), ("3", 1)])
    states = _three_states(vacancy_state)
    states["2"] = HHBlocked("hh.ru вернул страницу без данных (заголовок: 'Вакансия Инженер-программист - ЗАО СК ЛЕНИНГРАДСКИЙ, работа в Краснодаре')",
                            title="Вакансия Инженер-программист - ЗАО СК ЛЕНИНГРАДСКИЙ, работа в Краснодаре",
                            url="https://hh.ru/vacancy/2")
    loads = []
    f = DetailsFetcher(Settings(_env_file=None), conn, session_factory=lambda b: FakeSession(b, states, loads), rng=random.Random(0), page_budget=10)
    stats = f.run()
    assert [u.rsplit("/", 1)[1] for u in loads] == ["1", "2", "3"]      # the stage went on past the odd page
    rows = {r["hh_id"]: r for r in conn.execute("SELECT hh_id, status, skip_reason FROM vacancies")}
    assert rows["2"]["status"] == "evaluation_failed" and rows["2"]["skip_reason"] == "no_vacancy_view"
    assert rows["1"]["status"] == "prefiltered" and rows["3"]["status"] == "prefiltered"
    assert stats.outcomes["format_error"] == 1 and stats.outcomes["prefiltered"] == 2 and stats.page_loads == 3
    assert stats.stopped_reason is None or "hh.ru" not in stats.stopped_reason


def test_details_still_stops_on_a_captcha(monkeypatch, vacancy_state):
    from hh_scout.browser import pacing
    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    conn = _db_with([("1", 1), ("2", 1), ("3", 1)])
    states = _three_states(vacancy_state)
    states["2"] = HHBlocked("hh.ru вернул страницу без данных (заголовок: 'Проверка')", title="Проверка", url="https://hh.ru/account/captcha")
    f = DetailsFetcher(Settings(_env_file=None), conn, session_factory=lambda b: FakeSession(b, states, []), rng=random.Random(0), page_budget=10)
    with pytest.raises(HHBlocked):
        f.run()
    assert repo.count_by_status(conn) == {"prefiltered": 1, "to_fetch": 2}   # the captcha row is not written off
    assert f.stats.outcomes["prefiltered"] == 1 and "hh.ru" in f.stats.stopped_reason


def test_details_skips_a_vacancy_hh_redirects_to_another_site(monkeypatch, vacancy_state):
    """v9.35: hh 137929021 was a «Работа России» vacancy — hh.ru sent the browser to trudvsem.ru, where no
    `HH-Lux-InitialState` can exist. Not a block, not broken markup: the row is skipped as an external one."""
    from hh_scout.browser import pacing
    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    conn = _db_with([("1", 1), ("2", 1), ("3", 1)])
    states = _three_states(vacancy_state)
    states["2"] = HHBlocked("hh.ru вернул страницу без данных (заголовок: 'Вакансия Инженер-программист - ЗАО СК ЛЕНИНГРАДСКИЙ, работа в Краснодарский край')",
                            title="Вакансия Инженер-программист - ЗАО СК ЛЕНИНГРАДСКИЙ, работа в Краснодарский край",
                            url="https://trudvsem.ru/vacancy/card/1112341000100/9e45f7d8-a5e7-11f1-8d85-6f9b8d7d49f7?utm_redirect_vacancy_id=2")
    loads = []
    f = DetailsFetcher(Settings(_env_file=None), conn, session_factory=lambda b: FakeSession(b, states, loads), rng=random.Random(0), page_budget=10)
    stats = f.run()
    assert [u.rsplit("/", 1)[1] for u in loads] == ["1", "2", "3"]
    rows = {r["hh_id"]: r for r in conn.execute("SELECT hh_id, status, skip_reason FROM vacancies")}
    assert rows["2"]["status"] == "skipped" and rows["2"]["skip_reason"] == "redirect:trudvsem.ru"
    assert rows["1"]["status"] == "prefiltered" and rows["3"]["status"] == "prefiltered"
    assert stats.outcomes["redirect"] == 1 and stats.outcomes["prefiltered"] == 2 and "format_error" not in stats.outcomes


def test_default_channel_shares_put_panel_builders_first():
    shares = Settings(_env_file=None).details_channel_shares_map
    assert shares["panel"] > shares["plant"] and shares["panel"] + shares["design"] > 0.44   # v9.38, decision #74
    assert abs(sum(shares.values()) - 1.0) < 1e-9


def test_details_keeps_an_incomplete_page_in_the_queue_and_goes_on(monkeypatch, vacancy_state):
    """v9.39: a vacancy page that never came in whole is tried again next sitting, not written off."""
    from hh_scout.browser import pacing
    from hh_scout.browser.session import PageIncomplete
    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    conn = _db_with([("1", 1), ("2", 1), ("3", 1)])
    states = _three_states(vacancy_state)
    states["2"] = PageIncomplete("страница hh.ru пришла не полностью и после перезагрузки", url="https://hh.ru/vacancy/2")
    loads = []
    f = DetailsFetcher(Settings(_env_file=None), conn, session_factory=lambda b: FakeSession(b, states, loads), rng=random.Random(0), page_budget=10)
    stats = f.run()
    assert [u.rsplit("/", 1)[1] for u in loads] == ["1", "2", "3"]
    assert repo.count_by_status(conn) == {"prefiltered": 2, "to_fetch": 1}
    assert stats.outcomes["incomplete"] == 1 and stats.outcomes["prefiltered"] == 2 and stats.stopped_reason is None


def _stale(conn, hh_id, status, days_ago, total=None):
    """An hh.ru row whose vacancy page was read `days_ago` days ago (v9.62)."""
    from datetime import datetime, timedelta, timezone
    read_at = (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(microsecond=0).isoformat()
    conn.execute("INSERT INTO vacancies(hh_id,title,url,source,search_pass,status,raw_json,published_at,first_seen_at,updated_at,details_at) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (hh_id, "t", "u", "s", "regional", status, "{}", "2026-09-08", read_at, read_at, read_at))
    if total is not None:
        vid = conn.execute("SELECT id FROM vacancies WHERE hh_id = ?", (hh_id,)).fetchone()[0]
        conn.execute("INSERT INTO evaluations(vacancy_id,tech_score,salary_score,format_score,total,ip_gph_possible,verdict,created_at) "
                     "VALUES (?,?,?,?,?,?,?,?)", (vid, total, 0, 0, total, "maybe", "v", read_at))


def test_a_page_read_long_ago_is_read_again_before_the_lead_goes_out(monkeypatch, vacancy_state):
    """v9.62 (№93): старая страница → лид придержан; перечитали: в архиве — skipped, открыта — идёт дальше как был."""
    from hh_scout.browser import pacing
    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    conn = _db_with([("555", 3)])
    _stale(conn, "136519902", "evaluated", 20, total=80)   # a lead in the queue, page three weeks old
    _stale(conn, "999", "prefiltered", 20)                 # waits for evaluation, page three weeks old → archived by now
    _stale(conn, "111", "evaluated", 1, total=80)          # read yesterday — trusted
    _stale(conn, "222", "evaluated", 20, total=10)         # below the threshold: no card either way, no page spent
    settings = Settings(_env_file=None)
    assert repo.mark_stale_details(conn, settings.details_stale_days, settings.score_threshold) == 2
    assert [r["hh_id"] for r in repo.lead_queue(conn, settings.score_threshold)] == ["111"]       # the held lead is out
    assert [r["hh_id"] for r in repo.list_vacancies(conn, "prefiltered", released_only=True)] == []
    archived = json.loads(json.dumps(vacancy_state))
    archived["vacancyView"]["vacancyId"] = 999
    archived["vacancyView"]["status"]["archived"] = True
    fresh = json.loads(json.dumps(vacancy_state))
    fresh["vacancyView"]["vacancyId"] = 555
    states = {"136519902": vacancy_state, "999": archived, "555": fresh}
    loads = []
    f = DetailsFetcher(settings, conn, session_factory=lambda b: FakeSession(b, states, loads), rng=random.Random(0), page_budget=10)
    stats = f.run()
    assert [u.rsplit("/", 1)[1] for u in loads] == ["136519902", "999", "555"]   # held leads before any new card
    rows = {r["hh_id"]: r for r in conn.execute("SELECT * FROM vacancies")}
    assert (rows["136519902"]["status"], rows["136519902"]["recheck"], rows["136519902"]["raw_json"]) == ("evaluated", 0, "{}")
    assert (rows["999"]["status"], rows["999"]["skip_reason"], rows["999"]["recheck"]) == ("skipped", "archived", 0)
    assert rows["555"]["status"] == "prefiltered" and rows["555"]["details_at"]
    assert stats.outcomes["recheck_open"] == 1 and stats.outcomes["recheck_archived"] == 1
    assert sum(stats.channels.values()) == 1                                       # shares count new cards only
    assert sorted(r["hh_id"] for r in repo.lead_queue(conn, settings.score_threshold)) == ["111", "136519902"]
    assert repo.mark_stale_details(conn, settings.details_stale_days, settings.score_threshold) == 0   # just read


def test_the_stale_page_rule_can_be_switched_off():
    conn = _db_with([])
    _stale(conn, "1", "evaluated", 20, total=80)
    assert repo.mark_stale_details(conn, 3, 40) == 1 and repo.lead_queue(conn, 40) == []
    assert repo.mark_stale_details(conn, 0, 40) == 0
    assert [r["hh_id"] for r in repo.lead_queue(conn, 40)] == ["1"]


def test_a_network_outage_stops_the_stage_and_keeps_the_queue(monkeypatch, vacancy_state):
    """v9.67 (#97): what was read stays read, the row that failed and the rest wait for the next sitting."""
    from hh_scout.browser import pacing
    from hh_scout.browser.session import NetworkDown
    monkeypatch.setattr(pacing, "sleep", lambda s: None)
    conn = _db_with([("1", 1), ("2", 1), ("3", 1)])
    states = _three_states(vacancy_state)
    states["2"] = NetworkDown("сеть: hh.ru не открылся")
    f = DetailsFetcher(Settings(_env_file=None), conn, session_factory=lambda b: FakeSession(b, states, []), rng=random.Random(0), page_budget=10)
    with pytest.raises(NetworkDown):
        f.run()
    assert repo.count_by_status(conn) == {"prefiltered": 1, "to_fetch": 2}
    assert f.stats.page_loads == 2 and f.stats.outcomes["prefiltered"] == 1
