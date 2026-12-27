import pytest

from hh_scout.browser.hh_pages import (
    is_hh_url,
    looks_like_vacancy_page,
    redirect_host,
    PageFormatError,
    build_search_url,
    extract_initial_state,
    normalize_civil_law_contracts,
    normalize_employment,
    normalize_work_format,
    parse_negotiations,
    parse_search,
    parse_vacancy,
    strip_html,
    user_type,
    vacancy_url,
)


def test_extract_initial_state_missing():
    assert extract_initial_state("<html><body>nothing</body></html>") is None
    assert extract_initial_state('<template id="HH-Lux-InitialState">not json</template>') is None


def test_search_page_parses_cards(search_state):
    assert search_state is not None
    sp = parse_search(search_state)
    assert sp.total == 10 and len(sp.cards) == 10
    assert sp.has_next is False and sp.page == 0
    assert sp.user_type == "anonymous"
    first = sp.cards[0]
    assert first.hh_id == "136519902"
    assert first.title == "Инженер-программист АСУ ТП (PLC, HMI, частотные преобразователи)"  # nbsp/‑ normalised
    assert first.employer == "Амперика" and first.employer_id == "9070507"
    assert first.area_name == "Москва" and first.area_path == ".113.232.1."
    assert first.work_format == "office" and first.employment == "full"
    assert first.compensation["from"] == 140000 and first.compensation["gross"] is True
    assert first.published_at.startswith("2026-09-07T17:03:08")
    assert first.url == "https://hh.ru/vacancy/136519902"
    assert first.applied is False and first.archived is False
    ids = {c.hh_id for c in sp.cards}
    assert len(ids) == 10
    assert any(c.employment == "part" for c in sp.cards)  # SIDE_JOB -> part


def test_cards_carry_hh_contract_forms(search_state):
    """What hh itself says about the contract form — the only machine-readable ГПХ/ИП signal."""
    cards = {c.hh_id: c for c in parse_search(search_state).cards}
    assert cards["136519902"].accept_temporary is True
    assert cards["136519902"].civil_law_contracts == ("INDIVIDUAL_ENTREPRENEUR", "SELF_EMPLOYED", "INDIVIDUAL_PERSON")
    assert cards["137047565"].accept_temporary is False  # the fixture has both values
    assert cards["137047565"].civil_law_contracts == ()


def test_search_page_criteria_echo(search_state):
    sp = parse_search(search_state)
    assert sp.criteria.get("text") == "CODESYS"
    assert sp.criteria.get("area") == [1]


def test_has_next_from_pages_list():
    state = {"vacancySearchResult": {"vacancies": [], "criteria": {"page": 0},
             "paging": {"pages": [{"page": 0, "selected": True}, {"page": 1}], "next": {"page": 1, "disabled": False}}}}
    assert parse_search(state).has_next is True
    state["vacancySearchResult"]["paging"] = {"pages": [{"page": 0, "selected": True}], "next": {"page": 1, "disabled": True}}
    assert parse_search(state).has_next is False
    state["vacancySearchResult"]["paging"] = None
    assert parse_search(state).has_next is False


def test_user_labels_map_marks_applied():
    state = {"vacancySearchResult": {"vacancies": [{"vacancyId": 5, "name": "X", "userLabels": []}], "criteria": {}},
             "userLabelsForVacancies": {"5": ["RESPONDED"]}}
    assert parse_search(state).cards[0].applied is True


def test_parse_search_wrong_page(vacancy_state):
    with pytest.raises(PageFormatError):
        parse_search(vacancy_state)


def test_vacancy_page(vacancy_state):
    d = parse_vacancy(vacancy_state)
    assert d.hh_id == "136519902"
    assert d.employer == "Амперика" and d.employer_id == "9070507" and d.area_name == "Москва"
    assert d.area_path == ".113.232.1."
    assert d.work_format == "office" and d.employment == "full"
    # the page keeps the flag outside vacancyView, in the response-status block
    assert d.accept_temporary is True
    assert d.civil_law_contracts == ("INDIVIDUAL_ENTREPRENEUR", "SELF_EMPLOYED", "INDIVIDUAL_PERSON")
    assert d.archived is False and d.applied is False and d.closed_for_applicants is False and d.no_access is False
    assert "CODESYS" in d.key_skills and "SCADA" in d.key_skills
    assert "<" not in d.description_text and len(d.description_text) > 1000
    assert "АМПЕРИКА" in d.description_text
    assert d.published_at.startswith("2026-09-07")
    with pytest.raises(PageFormatError):
        parse_vacancy({"foo": 1})


def test_vacancy_page_magritte_layout():
    """25.09.2026: hh.ru moved the vacancy object to `vacancyView.vacancyFull.vacancy` (experiment
    `web_applicant_vacancy_magritte`); 30 of 30 pages of sitting #68 failed with «нет vacancyView»."""
    import json
    from pathlib import Path
    state = json.loads((Path(__file__).parent / "fixtures" / "vacancy_page_magritte.json").read_text(encoding="utf-8"))
    d = parse_vacancy(state)
    assert d.hh_id == "136642844" and d.title == "Инженер АСУТП (Кармановская ГРЭС)"
    assert d.employer == 'ООО "Башкирская генерирующая компания" (Теплогенерация)' and d.employer_id == "3959394"
    assert d.area_name == "Нефтекамск"
    assert d.work_format == "office" and d.employment == "full"
    assert d.compensation["from"] == 55000 and d.published_at.startswith("2026-09-25")
    assert d.archived is False and d.applied is False and d.closed_for_applicants is False and d.no_access is False
    assert d.accept_temporary is False and d.civil_law_contracts == ()
    assert "САР" in d.description_text and "<" not in d.description_text and len(d.description_text) > 500
    # hh's own «already applied» flag is read in both layouts
    state["applicantVacancyResponseStatuses"]["136642844"]["alreadyApplied"] = True
    assert parse_vacancy(state).applied is True
    # a vacancyView without either layout names the keys it saw
    with pytest.raises(PageFormatError, match="vacancyFull"):
        parse_vacancy({"vacancyView": {"area": {}, "vacancyFull": {"vacancy": {}}}})


def test_normalizers():
    assert normalize_work_format([{"workFormatsElement": ["ON_SITE", "REMOTE", "HYBRID"]}]) == "remote"
    assert normalize_work_format(["HYBRID", "ON_SITE"]) == "hybrid"
    assert normalize_work_format(["FIELD_WORK"]) == "field"
    assert normalize_work_format(None) == "unknown"
    assert normalize_employment("PROJECT") == "project"
    assert normalize_employment({"@type": "FULL"}) == "full"
    assert normalize_employment("WEIRD") == "unknown"


def test_normalize_civil_law_contracts():
    # the vacancy page states them flat, search cards wrap them like workFormats
    assert normalize_civil_law_contracts(["SELF_EMPLOYED", "INDIVIDUAL_ENTREPRENEUR"]) == ("INDIVIDUAL_ENTREPRENEUR", "SELF_EMPLOYED")
    assert normalize_civil_law_contracts([{"civilLawContractsElement": ["INDIVIDUAL_PERSON"]}]) == ("INDIVIDUAL_PERSON",)
    assert normalize_civil_law_contracts([{}]) == ()
    assert normalize_civil_law_contracts(None) == ()


def test_clean_text():
    from hh_scout.browser.hh_pages import clean_text
    assert clean_text("Инженер\u2011программист АСУ\xa0ТП  x") == "Инженер-программист АСУ ТП x"
    assert clean_text(None) == ""


def test_strip_html():
    assert strip_html("<p>Привет,&nbsp;мир</p><ul><li>раз</li><li>два</li></ul>") == "Привет, мир\nраз\nдва"
    assert strip_html(None) == ""


def test_build_search_url():
    url = build_search_url('("АСУ ТП" OR PLC)', areas=[1, 2019], work_formats=["REMOTE"],
                           employment_forms=["PROJECT", "PART"], period_days=2, page=1, items_on_page=50)
    assert url.startswith("https://hh.ru/search/vacancy?text=")
    assert "area=1&area=2019" in url and "work_format=REMOTE" in url
    assert "employment_form=PROJECT&employment_form=PART" in url
    assert "search_period=2" in url and "items_on_page=50" in url and "page=1" in url
    assert "no_magic=true" in url and "order_by=publication_time" in url
    assert "accept_temporary" not in url  # not requested -> not in the query
    assert "accept_temporary=true" in build_search_url("x", accept_temporary=True)
    assert "&page=" not in build_search_url("x")
    assert vacancy_url(42) == "https://hh.ru/vacancy/42"


def test_parse_negotiations_tolerant():
    state = {"negotiations": {"list": [
        {"negotiationId": 1, "vacancy": {"vacancyId": 100, "name": "A"}, "state": {"id": "RESPONSE"}, "hasNewMessages": False},
        {"topicId": 2, "vacancy": {"id": 200}, "status": "INVITATION", "messagesCount": 3},
    ]}}
    items = {n.hh_id: n for n in parse_negotiations(state)}
    assert set(items) == {"100", "200"}
    assert items["100"].state == "RESPONSE" and items["100"].has_messages is False
    assert items["200"].state == "INVITATION" and items["200"].has_messages is True
    assert parse_negotiations({"nothing": []}) == []
    assert user_type({"userType": "applicant"}) == "applicant"


def test_area_path_falls_back_to_region_id_and_tolerates_junk():
    from hh_scout.browser.hh_pages import _area_path

    assert _area_path({"@id": 131, "name": "Симферополь", "path": ".113.225.2114.131."}) == ".113.225.2114.131."
    assert _area_path({"id": 123, "regionId": 2173, "name": "Луганск"}) == ".2173."
    assert _area_path({"id": 123, "name": "Луганск", "path": ""}) is None
    assert _area_path({"id": 1}) is None and _area_path(None) is None and _area_path("Москва") is None


def test_looks_like_vacancy_page():
    assert looks_like_vacancy_page("Вакансия Инженер-программист - ЗАО СК ЛЕНИНГРАДСКИЙ, работа в Краснодаре")
    assert looks_like_vacancy_page("  вакансия Инженер АСУ ТП в Москве, работа в компании ОВЕН")
    assert not looks_like_vacancy_page("Проверка")
    assert not looks_like_vacancy_page("Доступ ограничен")
    assert not looks_like_vacancy_page("Вход — hh.ru")
    assert not looks_like_vacancy_page("")
    assert not looks_like_vacancy_page("Вакансии в Москве")


def test_redirect_host_tells_hh_from_elsewhere():
    assert is_hh_url("https://hh.ru/vacancy/137929021") and redirect_host("https://hh.ru/vacancy/137929021") is None
    assert is_hh_url("https://krasnodar.hh.ru/vacancy/1") and redirect_host("https://krasnodar.hh.ru/vacancy/1") is None
    assert is_hh_url("") and redirect_host("") is None
    assert not is_hh_url("https://trudvsem.ru/vacancy/card/1112341000100/9e45f7d8?utm_redirect_vacancy_id=137929021")
    assert redirect_host("https://trudvsem.ru/vacancy/card/1112341000100/9e45f7d8?utm_redirect_vacancy_id=137929021") == "trudvsem.ru"
    assert redirect_host("https://notahh.ru/x") == "notahh.ru"   # «hh.ru» as a suffix of another name is not hh


def test_has_state_template_tells_a_cut_page_from_a_captcha():
    """v9.39: a page read mid-transfer keeps the template (the DOM serializer closes it) with the JSON cut short."""
    from hh_scout.browser.hh_pages import has_state_template
    from tests.conftest import FIXTURES
    src = (FIXTURES / "search_page.html").read_text(encoding="utf-8", errors="replace")
    start = src.index('id="HH-Lux-InitialState"')
    cut = src[:start + 419_000] + "</template></body></html>"
    assert has_state_template(src) and has_state_template(cut)
    assert extract_initial_state(src) is not None and extract_initial_state(cut) is None
    assert not has_state_template("<html><head><title>Проверка</title></head><body>captcha</body></html>")
