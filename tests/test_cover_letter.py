import json

import httpx
import respx

from hh_scout.config import Settings
from hh_scout.db import connect, migrate
from hh_scout.llm.bridge_client import BridgeClient
from hh_scout.llm import letter_checks
from hh_scout.llm import cover_letter as cover_letter_mod
from hh_scout.llm.cover_letter import CoverLetterWriter, dossier_for_letter, letter_payload, rules_hash, usable_letter
from hh_scout.llm.schemas import CompanyBrief
from hh_scout.pipeline import repo
from tests.conftest import days_ago


SIGNATURE = "\n\n" + letter_checks.CONTACT_LINE + "\n\nИван Иванов\nинженер-программист ПЛК и SCADA, работаю по договору (ИП)\n+7 900 123-45-67\nivan@example.ru"
# decision #101: the first paragraph is the company's business, the offer and the format — code refuses a letter without it
OPENING = "Для ваших линий могу взять программы ПЛК и экраны SCADA. Работаю по ИП, на подряд.\n\n"
GOOD = "Здравствуйте.\n" + OPENING + "Опыт CODESYS и MasterSCADA. " * 30 + SIGNATURE


def _settings(tmp_path):
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "candidate_profile.md").write_text("ПРОФИЛЬ", encoding="utf-8")
    (prompts / "resume.md").write_text("РЕЗЮМЕ: CODESYS, MasterSCADA", encoding="utf-8")
    (prompts / "cover_letter.md").write_text("h\n---\nSYS {resume} | {candidate_profile}", encoding="utf-8")
    return Settings(_env_file=None, bridge_url="http://bridge.test", bridge_token="t", prompts_dir=prompts)


def _db():
    conn = connect(":memory:")
    migrate(conn)
    for i, total in ((1, 80), (2, 40), (3, 70)):
        conn.execute("INSERT INTO vacancies(id,hh_id,title,employer,url,source,search_pass,status,raw_json,first_seen_at,updated_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (i, str(i), f"Инженер {i}", "ООО", "u", "s", "regional", "evaluated",
                      '{"description": "<p>Нужен ПЛК</p>", "keySkills": {"keySkill": ["CODESYS"]}}', "t", "t"))
        conn.execute("INSERT INTO evaluations(vacancy_id,tech_score,salary_score,format_score,role_score,lead_score,total,"
                     "ip_gph_possible,is_agency,employment_hint,company_kind,verdict,pitch_hint,red_flags,created_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (i, 80, 0, 0, 80, 60, total, "maybe", 0, "staff", "integrator", "нужен программист", "предложить", "[]", "t"))
    return conn


@respx.mock
def test_letters_written_only_for_leads_and_not_twice(tmp_path):
    s = _settings(tmp_path)
    conn = _db()
    good = GOOD
    route = respx.post("http://bridge.test/complete").mock(
        return_value=httpx.Response(200, json={"text": "```text\n" + good + "\n```", "usage": {}, "cost_usd": 0.01}))
    w = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None))
    stats = w.run()
    assert stats.written == 2 and stats.failed == 0 and route.call_count == 2  # totals 80 and 70, not 40
    assert repo.get_cover_letter(conn, 1).startswith("Здравствуйте.")  # fence stripped
    assert repo.get_cover_letter(conn, 2) is None
    sent = route.calls[0].request.content.decode()
    assert "SYS РЕЗЮМЕ: CODESYS, MasterSCADA | ПРОФИЛЬ" in sent and "Нужен ПЛК" in sent
    # second run: nothing to do
    assert CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None)).run().written == 0


def test_the_rules_stamp_follows_the_prompt_the_profile_and_the_resume(tmp_path):
    """v9.9: what shapes the letter is what the stamp must notice changing (decision #46)."""
    s = _settings(tmp_path)
    first = rules_hash(s)
    assert first and rules_hash(s) == first                       # same files, same stamp
    (s.prompts_dir / "cover_letter.md").write_text("h\n---\nSYS {resume} | {candidate_profile} | без должностей",
                                                   encoding="utf-8")
    assert rules_hash(s) != first
    (s.prompts_dir / "resume.md").write_text("РЕЗЮМЕ: CODESYS, MasterSCADA 4D", encoding="utf-8")
    assert len({first, rules_hash(s)}) == 2
    assert rules_hash(Settings(_env_file=None, prompts_dir=tmp_path / "нет")) == ""   # no prompts, no stamp


def test_usable_letter_is_the_stored_one_only_under_the_current_rules():
    conn = _db()
    repo.save_cover_letter(conn, 1, "письмо", rules_hash="rules-now")
    repo.save_cover_letter(conn, 3, "старое письмо", rules_hash="rules-of-last-week")
    rows = {r["hh_id"]: r for r in repo.lead_queue(conn, 60)}
    assert usable_letter(rows["1"], "rules-now") == "письмо"
    assert usable_letter(rows["3"], "rules-now") is None          # written under older rules
    conn.execute("UPDATE cover_letters SET rules_hash = NULL WHERE vacancy_id = 1")
    rows = {r["hh_id"]: r for r in repo.lead_queue(conn, 60)}
    assert usable_letter(rows["1"], "rules-now") is None          # rules unknown = stale
    assert usable_letter(rows["1"], "") is None                   # and "" never matches anything either


@respx.mock
def test_a_letter_written_under_older_rules_is_rewritten_after_the_leads_that_have_none(tmp_path):
    """The queue outlives a prompt change, so the stored text has to be refreshed before it is sent."""
    s = _settings(tmp_path)
    conn = _db()
    repo.save_cover_letter(conn, 1, "письмо по прежним правилам", rules_hash="rules-of-last-week")
    good = GOOD
    route = respx.post("http://bridge.test/complete").mock(
        return_value=httpx.Response(200, json={"text": good, "usage": {}, "cost_usd": 0.01}))
    w = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None))
    assert w.run().written == 2                        # the lead without a letter AND the stale one
    assert repo.get_cover_letter(conn, 1).startswith("Здравствуйте.")
    assert conn.execute("SELECT rules_hash FROM cover_letters WHERE vacancy_id = 1").fetchone()[0] == rules_hash(s)
    # the lead that had no letter at all went first — rewriting never starves today's finds of the quota
    assert "Инженер 3" in route.calls[0].request.content.decode()
    assert CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None)).run().written == 0


@respx.mock
def test_too_short_letter_rejected(tmp_path):
    s = _settings(tmp_path)
    conn = _db()
    respx.post("http://bridge.test/complete").mock(return_value=httpx.Response(200, json={"text": "Коротко.", "usage": {}}))
    stats = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None)).run()
    assert stats.written == 0 and stats.failed == 2
    assert conn.execute("SELECT COUNT(*) FROM cover_letters").fetchone()[0] == 0


def _payload_row(conn, vacancy_id):
    return conn.execute(
        """SELECT v.*, e.verdict, e.pitch_hint, e.company_kind, e.ip_gph_possible, e.employment_hint
           FROM vacancies v JOIN evaluations e ON e.vacancy_id = v.id WHERE v.id = ?""", (vacancy_id,)).fetchone()


def _set(conn, vacancy_id, **cols):
    for k, v in cols.items():
        conn.execute(f"UPDATE vacancies SET {k} = ? WHERE id = ?", (v, vacancy_id))


def test_salary_stated_is_a_flag_not_a_figure():
    """The letter must never quote a sum; it only needs to know whether "ваш бюджет" is a known thing."""
    conn = _db()
    _set(conn, 1, salary_raw=json.dumps({"from": 80000, "currencyCode": "RUR", "gross": True}))
    assert letter_payload(_payload_row(conn, 1))["salary_stated"] is True
    assert not any("80000" in str(v) for v in letter_payload(_payload_row(conn, 1)).values())

    _set(conn, 1, salary_raw=json.dumps({"noCompensation": {}}))
    assert letter_payload(_payload_row(conn, 1))["salary_stated"] is False

    _set(conn, 1, salary_raw=None)
    assert letter_payload(_payload_row(conn, 1))["salary_stated"] is False

    _set(conn, 1, salary_raw=json.dumps({"to": 150000, "currencyCode": "RUR"}))  # upper bound only
    assert letter_payload(_payload_row(conn, 1))["salary_stated"] is True


def test_salary_note_catches_the_common_phrasings():
    conn = _db()
    asks = '{"description": "<p>Нужен ПЛК. В отклике укажите ваши финансовые ожидания.</p>"}'
    _set(conn, 1, raw_json=asks)
    assert letter_payload(_payload_row(conn, 1))["salary_note"] == "вакансия просит указать зарплатные ожидания"

    _set(conn, 1, raw_json='{"description": "<p>Нужен ПЛК. Напишите желаемый доход.</p>"}')
    assert letter_payload(_payload_row(conn, 1))["salary_note"] == "вакансия просит указать зарплатные ожидания"

    _set(conn, 1, raw_json='{"description": "<p>Нужен программист ПЛК на CODESYS.</p>"}')
    assert letter_payload(_payload_row(conn, 1))["salary_note"] == "зарплату не упоминать"


def test_profi_bid_payload_has_its_own_budget_not_the_hh_flag():
    conn = _db()
    conn.execute("INSERT INTO vacancies(id,hh_id,site,title,employer,url,source,search_pass,status,raw_json,first_seen_at,updated_at) "
                 "VALUES (9,'profi:1','profi','Наладить ПЛК','Сергей','u','profi','profi','evaluated',?,'t','t')",
                 ('{"description": "нужен ПЛК", "budget": "до 5000 ₽"}',))
    conn.execute("INSERT INTO evaluations(vacancy_id,tech_score,salary_score,format_score,role_score,lead_score,total,"
                 "ip_gph_possible,is_agency,employment_hint,company_kind,verdict,pitch_hint,red_flags,created_at) "
                 "VALUES (9,80,0,0,80,60,80,'yes',0,'project','end_customer','нужен ПЛК','предложить','[]','t')")
    payload = letter_payload(_payload_row(conn, 9))
    assert payload["budget"] == "до 5000 ₽" and "salary_stated" not in payload


def test_letter_payload_carries_the_company_dossier_and_the_place(tmp_path):
    """Before v9.0 the model knew only the employer's name — not even the city the work is in."""
    conn = _db()
    conn.execute("UPDATE vacancies SET area_name = 'Кузнецк', work_format = 'remote', "
                 "raw_json = ? WHERE id = 1",
                 (json.dumps({"description": "<p>Нужен ПЛК</p>",
                              "address": {"displayName": "Кузнецк, улица Белинского, 8А"}}, ensure_ascii=False),))
    row = repo.lead_by_hh_id(conn, "1")

    brief = {"found": True, "what_they_do": "Выпускает эластичный пенополиуретан", "industry": "Химия"}
    payload = letter_payload(row, brief)
    assert payload["company"] == brief
    assert payload["city"] == "Кузнецк"
    assert payload["address"] == "Кузнецк, улица Белинского, 8А"
    assert payload["work_format"] == "remote"

    assert letter_payload(row)["company"] is None      # nothing known: the prompt then writes as before


def _row_with_company(conn):
    conn.execute("UPDATE vacancies SET employer = 'ФомЛайн' WHERE id = 1")
    return repo.lead_by_hh_id(conn, "1")


def test_company_is_recognised_without_legal_form_and_in_any_case():
    """Decision #100: «ООО "ННК-НЯГАНЬНЕФТЕГАЗ"» and «нефтедобыча, нефть» rejected every good letter of a lead."""
    from hh_scout.llm.cover_letter import check_letter
    conn = _db()
    conn.execute("UPDATE vacancies SET employer = 'ООО \"ННК-НЯГАНЬНЕФТЕГАЗ\"' WHERE id = 1")
    row = repo.lead_by_hh_id(conn, "1")
    company = {"industry": "нефтедобыча", "products": ["нефть", "автоматизация производства"]}
    assert check_letter(OPENING + "Знаю, как устроена добыча нефти." + SIGNATURE, row, company) == ""
    assert check_letter(OPENING + "Пишу в «ННК-Няганьнефтегаз»." + SIGNATURE, row, company) == ""
    # words any letter of the author contains prove nothing
    assert "не называет" in check_letter(OPENING + "Занимаюсь автоматизацией на производстве." + SIGNATURE, row, company)


def test_code_checks_catch_money_and_cliches():
    """The letter must never quote a sum (decisions #22-24) and must not read as a mailshot."""
    from hh_scout.llm.cover_letter import check_letter
    conn = _db()
    row = _row_with_company(conn)
    company = {"industry": "химическое производство", "products": ["пенополиуретан"]}

    ok = "Для линий, где вы производите пенополиуретан, могу взять программы ПЛК. Работаю по ИП, на подряд." + SIGNATURE
    assert check_letter(ok, row, company) == ""
    assert "сумма" in check_letter("Ставка 150 000 ₽ в месяц. " + ok, row, company)
    assert "сумма" in check_letter("Вижу вилку 180 000–250 000 на позицию. " + ok, row, company)
    assert "сумма" in check_letter("Ставка от 2500 в час. " + ok, row, company)
    assert "оборот" in check_letter("Помогу закрыть позицию. " + ok, row, company)
    assert "оборот" in check_letter("Сэкономите бюджет. " + ok, row, company)
    assert "не называет" in check_letter("Здравствуйте. Работаю по ИП, готов обсудить." + SIGNATURE, row, company)
    assert check_letter("Здравствуйте. " + OPENING + SIGNATURE, row, None) == ""   # no dossier — no such demand
    # the signature is checked by code too (decision #46 said no regex could *repair* it; it can refuse it)
    assert "подпис" in check_letter("Здравствуйте. Работаю по ИП.\n\nИван Иванов\n+7 900 123-45-67", row, None)
    # since decision #58 the e-mail is the fourth line — the old three-line signature is refused
    three = "\n\n" + letter_checks.CONTACT_LINE + "\n\nИван Иванов\nинженер-программист ПЛК и SCADA, работаю по договору (ИП)\n+7 900 123-45-67"
    assert "e-mail" in check_letter("Здравствуйте. Работаю по ИП." + three, row, None)
    assert "телефон" in check_letter("Здравствуйте. Работаю по ИП.\n\nИван Иванов\nработаю по ИП\nivan@example.ru\nivan@example.ru", row, None)
    # a phone, an e-mail, a vacancy id, a year and «100 %» are not money
    assert check_letter(OPENING + "Сдал объект в 2024 году, 100 % удалённо, вакансия 137256632." + SIGNATURE, row, None) == ""
    # neither is the size of a SCADA project, even next to a money word (decision #58: «2500 точек»)
    assert check_letter(OPENING + "Ориентир — проект MasterSCADA на 2500 тегов с архивами." + SIGNATURE, row, None) == ""
    assert check_letter(OPENING + "Экраны MasterSCADA примерно на 2 500 точек контроля." + SIGNATURE, row, None) == ""
    assert "сумма" in check_letter("Ориентир 2500 за смену. " + ok, row, company)


def test_the_letter_speaks_for_one_person_not_a_firm():
    """Decision #69: hh.ru refused «Работаем по договору с ИП…» as a firm's advertisement and took «Работаю…»."""
    from hh_scout.llm.cover_letter import check_letter
    from hh_scout.llm.letter_checks import voice_problem
    conn = _db()
    row = _row_with_company(conn)

    refused = check_letter("Здравствуйте. Работаем по договору с ИП, со счётом и закрывающими документами." + SIGNATURE, row, None)
    assert "первого лица" in refused and "«Работаем»" in refused and "hh.ru" in refused
    assert "«мы»" in check_letter("Здравствуйте. Программную часть мы берём на подряд." + SIGNATURE, row, None)
    assert "«наши»" in check_letter("Здравствуйте. Наши инженеры приедут на пуск." + SIGNATURE, row, None).lower()
    # the habit of company offers — «один раз пишем и отлаживаем» (46 of 211 stored) — is the same plural
    assert "«пишем»" in check_letter("Здравствуйте. Один раз пишем и отлаживаем шаблон." + SIGNATURE, row, None)
    # the singular is the norm — and «нашёл», «у вас», «вы готовы» are not the plural of the author
    assert check_letter("Здравствуйте. Могу взять программы ваших линий. Работаю по ИП, на подряд.\n\nНашёл вашу вакансию на hh.ru, приеду на пуск. "
                        "Если вы готовы обсудить, напишите." + SIGNATURE, row, None) == ""
    assert voice_problem("Готов созвониться; на объект приеду сам.") == ""
    # the rule is stamped: a stored letter with «мы» goes stale together with the code (decision #50)
    from hh_scout.llm import letter_checks
    assert letter_checks.PLURAL_VOICE_RE.pattern in letter_checks.CODE_RULES


def test_an_email_letter_promises_no_attachment():
    """Decision #70: a «Работа России» letter goes by e-mail alone — no resume attached, no hh page beside it."""
    from hh_scout.llm import letter_checks
    from hh_scout.llm.cover_letter import check_letter
    conn = _db()
    conn.execute("UPDATE vacancies SET site = 'trudvsem' WHERE id = 2")
    by_email = repo.lead_by_hh_id(conn, "2")
    on_hh = repo.lead_by_hh_id(conn, "1")

    attach = "Здравствуйте. Могу взять программы ПЛК для ваших КНС. Резюме прикладываю к письму. Беру на подряд, работаю по ИП." + SIGNATURE
    assert "e-mail" in check_letter(attach, by_email, None) and "«Резюме прикладываю»" in check_letter(attach, by_email, None)
    figure = "Здравствуйте. Беру на подряд по ИП. Ориентир в резюме относится к штатной занятости, по договору считаю от объёма." + SIGNATURE
    assert "e-mail" in check_letter(figure, by_email, None)
    assert "e-mail" in check_letter("Здравствуйте. Подробности — во вложении." + SIGNATURE, by_email, None)
    # an hh.ru response may still lean on the resume the company sees next to it
    assert check_letter(attach, on_hh, None) == "" and check_letter(figure, on_hh, None) == ""
    clean = ("Здравствуйте. Могу взять программы ПЛК для ваших КНС. Работаю по ИП, на подряд; задачи вакансии с «Работы России» беру в этом формате.\n\nПрограммы для КНС писал на ОВЕН. "
             "Стоимость по договору считается от объёма, сроков и состава задач." + SIGNATURE)
    assert check_letter(clean, by_email, None) == ""
    assert letter_checks.ATTACHMENT_RE.pattern in letter_checks.CODE_RULES


@respx.mock
def test_letters_are_capped_by_time_not_by_a_daily_count(tmp_path, monkeypatch):
    """v9.14 (decision #54): the quota is gone, so what bounds a pass is its time budget — a letter costs
    ~80 s of bridge and the stage runs inside a sitting that must not spill into the next window."""
    s = _settings(tmp_path).model_copy(update={"letters_budget_min": 30})
    conn = _db()
    respx.post("http://bridge.test/complete").mock(
        return_value=httpx.Response(200, json={"text": GOOD, "cost_usd": 0.01}))

    ticks = iter([0.0])                   # the first reading opens the budget; every later one is past it
    monkeypatch.setattr(cover_letter_mod.time, "monotonic", lambda: next(ticks, 31 * 60))
    stats = CoverLetterWriter(s, conn, BridgeClient(s, retries=0)).run()
    assert stats.written == 1             # the letter already begun is never cut off mid-way
    assert stats.left_for_later == 1
    assert repo.lead_by_hh_id(conn, "2")["status"] == "evaluated"   # it keeps its place in the queue

    # the next sitting picks it up: no budget, no count, nothing held back
    monkeypatch.setattr(cover_letter_mod.time, "monotonic", lambda: 0.0)
    again = CoverLetterWriter(s, conn, BridgeClient(s, retries=0)).run()
    assert again.written == 1 and again.left_for_later == 0
    assert repo.letters_written_today(conn) == 2


@respx.mock
def test_research_gets_its_own_client_without_retries(tmp_path):
    """White box on purpose: sharing the letter's client (retries=2) with research cost 21 minutes on one company.

    A dead site makes the bridge answer 504 only after BRIDGE_WEB_TIMEOUT (420 s), so every extra retry is
    another seven minutes of waiting for a dossier that will not arrive.
    """
    s = _settings(tmp_path)
    conn = _db()
    letter_bridge = BridgeClient(s, sleep=lambda x: None)
    w = CoverLetterWriter(s, conn, letter_bridge)
    assert w.researcher.bridge is not letter_bridge
    assert w.researcher.bridge._retries == 0 and letter_bridge._retries == 2


@respx.mock
def test_reported_cost_covers_research_too(tmp_path, caplog):
    s = _settings(tmp_path)
    conn = _db()
    good = GOOD
    respx.post("http://bridge.test/complete").mock(
        return_value=httpx.Response(200, json={"text": good, "usage": {}, "cost_usd": 0.01}))
    w = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None))
    w._research_bridge.cost_usd = 0.25   # as if one dossier had been read from the web
    w._research_bridge.calls = 1
    with caplog.at_level("INFO", logger="hh_scout.llm.cover_letter"):
        stats = w.run()
    assert stats.bridge_calls == w.bridge.calls + 1
    line = next(m for m in caplog.messages if m.startswith("Письма: написано"))
    assert "$0.2" in line or "$0.3" in line   # research money is in the total, not silently dropped


@respx.mock
def test_no_letter_for_a_company_the_owner_already_answered(tmp_path):
    """The owner's rule: write only to companies he has not answered yet — a second letter hits the same HR desk."""
    s = _settings(tmp_path)
    conn = _db()          # все три вакансии одного работодателя «ООО»
    conn.execute("UPDATE vacancies SET applied = 1 WHERE hh_id = '2'")   # отклик на hh.ru по одной из них
    route = respx.post("http://bridge.test/complete").mock(return_value=httpx.Response(200, json={"text": "x" * 600}))
    stats = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None)).run()
    assert stats.written == 0 and route.call_count == 0   # ни разведки, ни черновика — отсечено до трат
    assert repo.get_cover_letter(conn, 1) is None


@respx.mock
def test_the_card_button_closes_the_company_for_letters_too(tmp_path):
    s = _settings(tmp_path)
    conn = _db()
    conn.execute("INSERT INTO lead_actions(vacancy_id, action, created_at) VALUES (3, 'responded', ?)",
                 (days_ago(5),))
    route = respx.post("http://bridge.test/complete").mock(return_value=httpx.Response(200, json={"text": "x" * 600}))
    w = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None))
    assert w.run().written == 0 and route.call_count == 0
    answered = w.answered_employer(conn.execute("SELECT * FROM vacancies WHERE id = 1").fetchone())
    assert answered["hh_id"] == "3"    # именно та вакансия, по которой владелец отметил «✅ Написал»


def test_role_address_label_is_stripped_but_the_thought_stays():
    """«Для отдела кадров:» выдаёт рассылку — надпись срезается, смысловая часть остаётся (решение №38)."""
    from hh_scout.llm.cover_letter import _clean

    tail = "подряд не требует ставки в штатном расписании."
    for label in ("Для менеджера по подбору:", "Для отдела кадров:", "Для службы персонала:",
                  "Для кадровой части:", "Для HR:", "Для тех, кто ведёт подбор:", "Отдельно для подбора:"):
        cleaned = _clean(f"Здравствуйте.\n\n{label} {tail}\n\nСергей")
        assert cleaned == f"Здравствуйте.\n\nПодряд не требует ставки в штатном расписании.\n\nСергей", label


def test_role_address_stripped_in_the_middle_of_a_paragraph():
    from hh_scout.llm.cover_letter import _clean

    text = "Стоимость считается от объёма. Отдельно для подбора: задача может поехать сразу."
    assert _clean(text) == "Стоимость считается от объёма. Задача может поехать сразу."


def test_normal_letter_text_is_not_touched():
    """Никаких ложных срабатываний: «для» в обычной фразе и двоеточие в перечислении — не обращение."""
    from hh_scout.llm.cover_letter import _clean

    for text in ("Для этого достаточно одного узла — посмотрим, как пойдёт.",
                 "Готов работать в вашем процессе: стандарты оформления кода, отчётность, созвоны.",
                 "По вашим задачам:\n\n— Программирование ПЛК: CODESYS 3.5, Structured Text.",
                 "Беру программную часть для вашей линии розлива: ПЛК, экраны панелей, обмен."):
        assert _clean(text) == text


def test_the_rules_stamp_follows_the_code_rules_too(tmp_path, monkeypatch):
    """Decision #46 was born from a *code* rule the stored letters violated; the stamp must see code changes."""
    from hh_scout.llm import letter_checks

    s = _settings(tmp_path)
    before = rules_hash(s)
    monkeypatch.setattr(letter_checks, "CODE_RULES", letter_checks.CODE_RULES + "\nbanned:+ещё один штамп")
    assert rules_hash(s) != before
    assert rules_hash(s, "profi") == rules_hash(s, "profi")            # the bid stamp is unaffected by hh's checks


@respx.mock
def test_the_editors_answer_goes_through_the_same_checks_as_the_draft(tmp_path):
    """The editor is the last model to touch the text: a sum it puts back must not reach the owner."""
    s = _settings(tmp_path)
    (s.prompts_dir / "letter_review.md").write_text("h\n---\nREVIEW {resume}", encoding="utf-8")
    conn = _db()
    answers = iter([GOOD, "Ориентир 250 000 ₽ в месяц. " + GOOD, GOOD, "OK"])
    respx.post("http://bridge.test/complete").mock(
        side_effect=lambda request: httpx.Response(200, json={"text": next(answers), "cost_usd": 0.01}))
    w = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None))
    stats = w.run()
    assert stats.written == 2 and stats.reviewed == 0
    assert repo.get_cover_letter(conn, 1) == GOOD                      # the draft, not the editor's version with money
    assert repo.get_cover_letter(conn, 3) == GOOD


@respx.mock
def test_a_rewrite_keeps_the_owners_hint(tmp_path):
    s = _settings(tmp_path)
    conn = _db()
    route = respx.post("http://bridge.test/complete").mock(return_value=httpx.Response(200, json={"text": GOOD, "cost_usd": 0.01}))
    w = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None))
    row = repo.lead_by_hh_id(conn, "1")
    assert w.write_for(row, hint="больше про SCADA")
    assert conn.execute("SELECT owner_hint FROM cover_letters WHERE vacancy_id = 1").fetchone()[0] == "больше про SCADA"
    # rules change, the queue rewrites the letter — with the same wish in the payload
    repo.save_cover_letter(conn, 1, GOOD, rules_hash="rules-of-last-week")
    w.run()
    assert "больше про SCADA" in route.calls[-1].request.content.decode()
    assert conn.execute("SELECT owner_hint FROM cover_letters WHERE vacancy_id = 1").fetchone()[0] == "больше про SCADA"


# --- v9.22: one contact — one lead (decision #64) ----------------------------------------------------------------

def _company_row(conn, vid, *, employer="ООО", employer_id=None, status="sent"):
    conn.execute("INSERT INTO vacancies(id,hh_id,site,lead_kind,title,employer,employer_id,url,source,search_pass,status,"
                 "raw_json,first_seen_at,updated_at) VALUES (?,?,'hh','company','Сборщик шкафов',?,?,'u','s','panel',?,"
                 "'{\"description\": \"шкафы\"}','t','t')", (vid, str(vid), employer, employer_id, status))


@respx.mock
def test_a_company_offer_the_owner_answered_blocks_the_letter_for_that_firms_vacancy(tmp_path):
    """v9.54, decision #84: «✅ Написал» on a cold offer closes the firm for both kinds — the queue
    (`dedup.answered_employer`) and the letter writer agree, so no letter goes to the same HR desk twice."""
    s = _settings(tmp_path)
    conn = _db()
    _company_row(conn, 9)
    conn.execute("INSERT INTO lead_actions(vacancy_id, action, created_at) VALUES (9, 'responded', 't')")
    respx.post("http://bridge.test/complete").mock(return_value=httpx.Response(200, json={"text": GOOD, "cost_usd": 0.01}))
    w = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None))
    assert w.answered_employer(repo.lead_by_hh_id(conn, "1")) is not None
    company = conn.execute("SELECT * FROM vacancies WHERE id = 9").fetchone()
    assert w.answered_employer(company) is not None                     # a second company offer is blocked as before
    assert w.run().written == 0                                        # every row here is the same «ООО»


@respx.mock
def test_research_that_reveals_a_shared_address_stops_the_letter(tmp_path):
    """The dossier says the firm's inbox is one already written to — no letter, the lead is a duplicate."""
    from hh_scout.llm import company_research
    from hh_scout.llm.schemas import CompanyBrief
    s = _settings(tmp_path)
    conn = _db()
    conn.execute("UPDATE vacancies SET employer = 'ООО Альфа', employer_id = '100' WHERE id = 1")
    conn.execute("UPDATE vacancies SET employer = 'АО Альфа-Сервис', employer_id = '200' WHERE id = 3")
    conn.execute("UPDATE vacancies SET status = 'sent' WHERE id = 1")
    repo.record_contacts(conn, "100", emails=["info@alpha.ru"])
    route = respx.post("http://bridge.test/complete").mock(return_value=httpx.Response(200, json={"text": GOOD, "cost_usd": 0.01}))
    w = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None))

    def research(row, *, force=False):
        brief = CompanyBrief(found=True, what_they_do="щиты", contact_email="Info@Alpha.ru")
        with conn:
            company_research.save(conn, row["employer_id"], row["employer"], brief)
        return brief

    w.researcher.for_row = research
    assert w.write_for(repo.lead_by_hh_id(conn, "3")) is None
    assert route.call_count == 0
    assert conn.execute("SELECT status, skip_reason FROM vacancies WHERE id = 3").fetchone()[:] == ("skipped", "duplicate_employer:1")


@respx.mock
def test_a_rewrite_of_a_sent_lead_is_never_turned_into_a_skip(tmp_path):
    from hh_scout.llm.schemas import CompanyBrief
    s = _settings(tmp_path)
    conn = _db()
    conn.execute("UPDATE vacancies SET employer = 'ООО Альфа', employer_id = '100', status = 'sent' WHERE id = 1")
    conn.execute("UPDATE vacancies SET employer = 'АО Альфа-Сервис', employer_id = '200', status = 'sent' WHERE id = 3")
    repo.record_contacts(conn, "100", emails=["info@alpha.ru"])
    repo.record_contacts(conn, "200", emails=["info@alpha.ru"])
    respx.post("http://bridge.test/complete").mock(return_value=httpx.Response(200, json={"text": GOOD, "cost_usd": 0.01}))
    w = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None))
    w.researcher.for_row = lambda row, *, force=False: CompanyBrief(found=False)
    assert w.write_for(repo.lead_by_hh_id(conn, "3"), hint="ещё раз")          # `/letter 3 ещё раз`
    assert conn.execute("SELECT status FROM vacancies WHERE id = 3").fetchone()[0] == "sent"


def test_a_procurement_winner_without_a_site_still_gets_its_contract_hooks():
    """v9.31 (decision #71): `found: false` drops the dossier for everyone — except the hooks of a `tender` lead,
    which were drawn from the contract, not from the company the web could not find."""
    conn = _db()
    conn.execute("UPDATE vacancies SET site = 'zakupki', search_pass = 'tender' WHERE id = 1")
    tender = conn.execute("SELECT * FROM vacancies WHERE id = 1").fetchone()
    hh = conn.execute("SELECT * FROM vacancies WHERE id = 2").fetchone()
    hooks = ["опрос датчиков температуры и логика уставок в ПЛК", "архив температур с защитой от правки"]
    unfound = CompanyBrief(found=False, automation_hooks=hooks, note="сайт — однофамилец")
    assert dossier_for_letter(tender, unfound) == {"found": False, "automation_hooks": hooks}
    assert dossier_for_letter(hh, unfound) is None                       # an hh vacancy: as before
    assert dossier_for_letter(tender, CompanyBrief(found=False)) is None  # nothing to say — nothing passed
    assert dossier_for_letter(tender, None) is None
    found = CompanyBrief(found=True, what_they_do="Автоматизация котельных", sites=["Тверь"], automation_hooks=hooks,
                         sources=["https://x.ru"], note="n", contact_email="info@x.ru")
    got = dossier_for_letter(tender, found)
    assert got["what_they_do"] == "Автоматизация котельных" and got["sites"] == ["Тверь"]
    assert "sources" not in got and "note" not in got and "contact_email" not in got


def test_brochure_phrases_are_refused_but_plain_verbs_are_not():
    """v9.51 (decision #82): whole brochure phrases are refused by code; single words are left to the editor."""
    from hh_scout.llm import letter_checks
    for phrase in ("Важно отметить, что программу отлаживаю на стенде.", "У меня богатый опыт в АСУ ТП.",
                   "Работаю на высоком уровне.", "Надеюсь на сотрудничество."):
        assert "оборот" in letter_checks.cliche_problem(phrase), phrase
    # decision #83: the machine is «фандомат»; the typo «постомат» is refused so the model rewrites it
    assert "оборот" in letter_checks.cliche_problem("Писал ПО постомата по приёму тары на Wecon AC60.")
    assert letter_checks.cliche_problem("Писал ПО фандомата (автомата по приёму тары) на Wecon AC60.") == ""
    # ordinary engineering prose with the same roots stays legal
    assert letter_checks.cliche_problem("ПЛК обеспечивает обмен по Modbus, уровень в баке высокий — авария.") == ""


def test_a_company_offer_knows_how_it_will_be_delivered():
    """v9.51 (decision #82): an offer answering a fitter's vacancy on hh.ru explains why a programmer writes;
    one that goes by e-mail must not mention a vacancy — the prompt tells them apart by `delivery`."""
    conn = _db()
    conn.execute("UPDATE vacancies SET lead_kind = 'company', search_pass = 'plant' WHERE id = 1")
    conn.execute("UPDATE vacancies SET lead_kind = 'company', search_pass = 'discovery', site = 'web' WHERE id = 2")
    by_hh = letter_payload(repo.lead_by_hh_id(conn, "1"))
    by_mail = letter_payload(repo.lead_by_hh_id(conn, "2"))
    assert (by_hh["kind"], by_hh["delivery"]) == ("company", "hh_response")
    assert (by_mail["kind"], by_mail["delivery"]) == ("company", "email")


def test_a_letter_opens_with_the_companys_business_not_with_the_vacancy():
    """Decision #101: «Пишу по вакансии «Слесарь» не на эту должность…» read as one more application — the letter now
    opens with what the company makes and what the author can do for it; the format closes the first paragraph."""
    from hh_scout.llm import letter_checks
    from hh_scout.llm.cover_letter import check_letter
    from hh_scout.llm.letter_checks import opening_problem
    conn = _db()
    row = _row_with_company(conn)

    new = ("Здравствуйте.\n\nДля ваших линий розлива могу взять программы ПЛК и экраны SCADA. Работаю по ИП, на подряд; "
           "задачи вакансии «Инженер АСУ» беру в этом формате.\n\nЯ инженер-программист ПЛК и SCADA." + SIGNATURE)
    assert opening_problem(new) == "" and check_letter(new, row, None) == ""
    # the openings of v9.51–v9.60 and the habits before them are refused, each with the sample to rebuild by
    for old in ("Пишу по вакансии «Инженер АСУ» с предложением не в штат, а на подряд: работаю по ИП и беру программы.",
                "Пишу с предложением подряда: работаю по ИП и беру программы ПЛК для шкафов.",
                "Откликаюсь на вакансию инженера АСУ ТП. Работаю по ИП, на подряд.",
                "Меня зовут Иван Иванов, я инженер-программист ПЛК, работаю по ИП, беру на подряд.",
                "На должность слесаря КИПиА не претендую. Работаю по ИП, беру программы на подряд.",
                "У вас линии розлива — могу взять их программы не в штат, а на подряд. Работаю по ИП."):
        refused = opening_problem("Здравствуйте.\n\n" + old + "\n\nДальше.")
        assert "начни с дела компании" in refused and "Работаю по ИП, на подряд" in refused, old
    # the format stays in the first paragraph (the aim of decision #85); «ИП» is a word, not a syllable of «типовой»
    assert opening_problem("Здравствуйте. Могу взять программы ваших линий. Работаю по ИП, на подряд.\n\nДальше.") == ""
    assert "«подряд» и «ИП»" in opening_problem("Здравствуйте.\n\nМогу взять на подряд типовой проект.\n\nРаботаю по ИП.")
    assert "«подряд» и «ИП»" in opening_problem("Здравствуйте.\n\nМогу взять программы линий. Работаю по ИП.\n\nБеру на подряд.")
    # and it is short: the reader stops after it
    long = "Здравствуйте.\n\nМогу взять программы ваших линий. Работаю по ИП, на подряд. " + "Опыт большой. " * 30
    assert "не больше 400" in opening_problem(long)
    # an offer to a company never mentions the vacancy it was found by — and gets its own sample
    conn.execute("UPDATE vacancies SET lead_kind = 'company' WHERE id = 3")
    offer_row = repo.lead_by_hh_id(conn, "3")
    good = "Здравствуйте.\n\nВы собираете шкафы управления — могу писать для них программы ПЛК. Работаю по ИП, на подряд."
    assert check_letter(good + SIGNATURE, offer_row, None) == ""
    assert check_letter("Здравствуйте.\n\nВы выиграли контракт на диспетчеризацию — могу взять его программную часть "
                        "на субподряд. Работаю по ИП." + SIGNATURE, offer_row, None) == ""
    refused = check_letter("Здравствуйте.\n\nВы собираете шкафы, как видно из вакансии сборщика, — могу писать для них "
                           "программы. Работаю по ИП, на подряд." + SIGNATURE, offer_row, None)
    assert "не упоминает вакансию" in refused and "Вы собираете шкафы управления насосами" in refused
    assert letter_checks.OPENING_RULE in letter_checks.CODE_RULES   # stored letters go stale with the rule (#50)


def _brief():
    from hh_scout.llm.schemas import CompanyBrief
    return CompanyBrief(found=True, what_they_do="Выпускает эластичный пенополиуретан", industry="химия",
                        products=["пенополиуретан"])


VAGUE = "Здравствуйте.\n" + OPENING + "Знаю, как делают пенополиуретан. " + "Опыт CODESYS и MasterSCADA. " * 30 + SIGNATURE
SPECIFIC = ("Здравствуйте.\nДля линий, где вы выпускаете пенополиуретан, могу взять программы ПЛК. Работаю по ИП, на подряд.\n\n"
            + "Опыт CODESYS и MasterSCADA. " * 30 + SIGNATURE)


def test_the_first_paragraph_must_be_about_this_company():
    """Decision #101: a word of the dossier somewhere below the opening let 71 % of letters pass for a company they
    were not written to. The opening itself must carry the name or a word the author's letters rarely contain."""
    from hh_scout.llm.cover_letter import vague_opening
    conn = _db()
    row = _row_with_company(conn)
    company = _brief().model_dump()
    few, many = ({}, 10), ({"пенополиуретан": 300, "выпускает": 300, "розлив": 2}, 1000)
    assert vague_opening(VAGUE, row, company, few) == ""                    # too few letters to know what is rare
    assert vague_opening(VAGUE, row, None, ({}, 1000)) == ""                # no dossier — nothing to ask for
    assert "любой компании" in vague_opening(VAGUE, row, company, ({}, 1000))
    assert "пенополиуретан" in vague_opening(VAGUE, row, company, ({}, 1000))            # the hint names what to say
    assert vague_opening(SPECIFIC, row, company, ({}, 1000)) == ""          # «пенополиуретан» is in the opening
    assert "любой компании" in vague_opening(SPECIFIC, row, company, many)  # …unless every third letter has it
    assert vague_opening(SPECIFIC.replace("Для линий", "Для линий ФомЛайн"), row, company, many) == ""   # the name
    # a word of the vacancy counts like a word of the dossier
    conn.execute("UPDATE vacancies SET raw_json = ? WHERE id = 1", ('{"description": "<p>Линии розлива кваса</p>"}',))
    row = repo.lead_by_hh_id(conn, "1")
    assert vague_opening(VAGUE.replace("Для ваших линий", "Для ваших линий розлива"), row, company, many) == ""


@respx.mock
def test_a_vague_opening_costs_one_rewrite_and_never_the_letter(tmp_path, monkeypatch):
    from hh_scout.llm import cover_letter
    monkeypatch.setattr(cover_letter, "SPECIFICITY_MIN_LETTERS", 0)
    s = _settings(tmp_path)
    conn = _db()
    answers = iter([VAGUE, SPECIFIC, VAGUE, VAGUE])
    route = respx.post("http://bridge.test/complete").mock(
        side_effect=lambda request: httpx.Response(200, json={"text": next(answers), "cost_usd": 0.01}))
    w = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None))
    monkeypatch.setattr(w.researcher, "for_row", lambda row, **kw: _brief())
    assert w.write_for(repo.lead_by_hh_id(conn, "1")) == SPECIFIC           # sent back once, then written properly
    assert "любой компании" in json.loads(route.calls[1].request.content)["messages"][0]["content"]
    assert w.write_for(repo.lead_by_hh_id(conn, "3")) == VAGUE              # twice vague: the old rules accept it
    assert route.call_count == 4 and w.stats.written == 2 and w.stats.failed == 0


@respx.mock
def test_the_editor_may_not_wash_the_company_out_of_the_opening(tmp_path, monkeypatch):
    from hh_scout.llm import cover_letter
    monkeypatch.setattr(cover_letter, "SPECIFICITY_MIN_LETTERS", 0)
    s = _settings(tmp_path)
    (s.prompts_dir / "letter_review.md").write_text("h\n---\nREVIEW {resume}", encoding="utf-8")
    conn = _db()
    answers = iter([SPECIFIC, VAGUE])
    respx.post("http://bridge.test/complete").mock(
        side_effect=lambda request: httpx.Response(200, json={"text": next(answers), "cost_usd": 0.01}))
    w = CoverLetterWriter(s, conn, BridgeClient(s, sleep=lambda x: None))
    monkeypatch.setattr(w.researcher, "for_row", lambda row, **kw: _brief())
    assert w.write_for(repo.lead_by_hh_id(conn, "1")) == SPECIFIC and w.stats.reviewed == 0



def test_a_letter_without_the_contact_paragraph_is_sent_back():
    """v9.60 (decision #91): the owner is often on site, the phone is off — every letter says to write instead."""
    from hh_scout.llm import letter_checks as lc

    assert "строки о связи" in lc.contact_problem("Здравствуйте. Беру программную часть.\n\nИван\nработаю по договору (ИП)")
    assert lc.contact_problem("Текст.\n\n" + lc.CONTACT_LINE + "\n\nИван") == ""
    assert lc.CONTACT_RULE in lc.CODE_RULES                       # letters in the queue are rewritten
    for name in ("cover_letter.md", "company_offer.md", "letter_review.md"):
        text = (cover_letter_mod.PROMPTS_DIR / name).read_text(encoding="utf-8") if hasattr(cover_letter_mod, "PROMPTS_DIR") else \
            open(f"prompts/{name}", encoding="utf-8").read()
        assert lc.CONTACT_LINE in text, name
