"""Lead score and digest formatting. The AI gives sub-scores; the code owns the weights and the wording.

v3: a vacancy is a lead for the owner's contracting work. Salary and work format are shown as facts only.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import date, datetime, timedelta

from hh_scout.config import TZ, Settings
from hh_scout.hh.salary import human_from_raw
from hh_scout.llm.letter_checks import strip_role_address
from hh_scout.pipeline.outcomes import CHANNEL_RU, COMPANY_RU as _COMPANY_KIND_RU, SEARCHING_LONG_DAYS
from hh_scout.pipeline.rows import contact_email, letter_key, row_get as _row_get, row_site

log = logging.getLogger(__name__)

WORK_FORMAT_RU = {"remote": "🏠 удалёнка", "hybrid": "гибрид", "office": "🏢 офис", "field": "🚗 разъездная", "unknown": None}
EMPLOYMENT_RU = {"full": "штат", "part": "частичная занятость", "project": "📄 проектная работа", "fly_in_fly_out": "🚁 вахта", "unknown": None}
IP_RU = {"yes": "да", "maybe": "не указано", "no": "нет"}  # "maybe" = the vacancy says nothing, not "probably yes"
CONTRACT_RU = {"INDIVIDUAL_ENTREPRENEUR": "ИП", "SELF_EMPLOYED": "самозанятый", "INDIVIDUAL_PERSON": "физлицо"}
# The card shows the company kind only when the model named one; the stats tables print «не определён» instead.
COMPANY_RU = {**_COMPANY_KIND_RU, "unknown": None}


def total_score(settings: Settings, tech: int, role: int, lead: int) -> int:
    return int(round(settings.weight_tech * tech + settings.weight_role * role + settings.weight_lead * lead))


def company_total_score(settings: Settings, fit: int, lead: int) -> int:
    """A company lead (v9.13): fit and lead only — the vacancy that revealed the company is not for a programmer."""
    return int(round(settings.weight_company_fit * fit + settings.weight_company_lead * lead))


OFFER_RU = {"plc_hmi_per_panel": "программа ПЛК и панель под каждый шкаф", "templates": "типовые программы для серийных шкафов",
            "commissioning_scada": "ПНР у заказчика и SCADA", "plc_selection": "подбор ПЛК и обвязки",
            "subcontract_programming": "субподряд на программную часть",
            "modernization": "модернизация программ ПЛК и панелей на действующем оборудовании",
            "support": "программист по вызову без штата"}
CHANNEL_ICON = {"panel": "🔧", "design": "📐", "owen_si": "🟡", "plant": "🏭", "tender": "🏛", "discovery": "🌐"}


def _discovery_line(raw: dict) -> str:
    """How the web search found the company (v9.41): the task and the page that named it."""
    bits = [f"🔍 Найдена поиском: {_esc(str(raw.get('query') or ''))}",
            _esc(str(raw.get("evidence_url"))) if raw.get("evidence_url") else None]
    return "   " + " · ".join(x for x in bits if x)


def _tender_line(raw: dict) -> str:
    """What the winner has just signed (v9.26): subject, customer, price, signing date."""
    subject = raw.get("contract_subject") or raw.get("object") or ""
    bits = [f"🏛 Контракт: {_esc(subject[:160])}" if subject else "🏛 Контракт",
            f"заказчик {_esc(str(raw.get('customer'))[:60])}" if raw.get("customer") else None,
            f"{_esc(str(raw.get('contract_price') or raw.get('price')))} ₽" if (raw.get("contract_price") or raw.get("price")) else None,
            f"от {raw['contract_signed']}" if raw.get("contract_signed") else None,
            f"до {raw['contract_deadline']}" if raw.get("contract_deadline") else None]
    return "   " + " · ".join(x for x in bits if x)


def format_company_card(position: int, v: sqlite3.Row, e: sqlite3.Row) -> str:
    """A company lead (v9.13): the company is the lead, the vacancy or catalogue line is only how it was found."""
    raw = json.loads(v["raw_json"]) if _row_get(v, "raw_json") else {}
    kind = COMPANY_RU.get(e["company_kind"] or "unknown")
    channel = _row_get(v, "search_pass") or ""
    head = f"<b>{position}. {_esc(v['employer'] or 'компания не указана')}</b>" + (f" ({kind})" if kind else "")
    facts = [f"{CHANNEL_ICON.get(channel, '🏭')} {CHANNEL_RU.get(channel, channel)}",
             "🇷🇺 Работа России" if _row_get(v, "site") == "trudvsem" else None,   # a panel builder off the portal (v9.40)
             f"📍 {v['area_name']}" if v["area_name"] else None,
             f"партнёр ОВЕН: {raw['status']}" if raw.get("status") else None]
    lines = [head, "   " + " · ".join(x for x in facts if x),
             f"   👀 Найдена по: {_esc(v['title'])}" if _row_get(v, "site") not in ("owen", "web") else "",
             _discovery_line(raw) if _row_get(v, "site") == "web" else "",
             _tender_line(raw) if _row_get(v, "site") == "zakupki" else "",
             f"   ⭐ Лид: <b>{e['total']}/100</b> (соответствие {e['tech_score']} · лид {e['lead_score']})",
             f"   Что у них: {_esc(e['verdict'])}"]
    waited = _row_get(v, "waiting_days") or 0
    if waited >= 2:
        lines[1] += f" · ⏳ в очереди {waited} дн."
    about = _company_line(v)
    if about:
        lines.append(f"   🏭 О компании: {_esc(about)}")
    focus = [OFFER_RU.get(x, x) for x in json.loads(_row_get(e, "offer_focus") or "[]")]
    if focus:
        lines.append(f"   🤝 Предложить: {_esc('; '.join(focus))}")
    if e["pitch_hint"]:
        lines.append(f"   ✉️ Зацепка: {_esc(e['pitch_hint'])}")
    flags = json.loads(e["red_flags"]) if e["red_flags"] else []
    if flags:
        lines.append(f"   ⚠️ {_esc('; '.join(flags))}")
    email = contact_email(v)
    if email:
        # a company lead has no «Откликнуться» button: this address is where the offer goes (decision #56)
        lines.append(f"   📧 Писать на: <b>{_esc(email)}</b>")
    site = raw.get("site") if "." in str(raw.get("site") or "") else None   # a company site, not a source marker
    others = [x for x in (site, *(raw.get("emails") or [])[:2], *(raw.get("phones") or [])[:1]) if x]
    if not others:
        others = _dossier_contacts(v)   # a company found through someone else's vacancy: the dossier knows where to write
    contacts = [x for x in others if x.lower() != email]
    if contacts:
        lines.append(f"   📞 {_esc(' · '.join(contacts))}")
    lines.append(f"   {v['url']}")
    return "\n".join(x for x in lines if x)


def format_card(position: int, v: sqlite3.Row, e: sqlite3.Row) -> str:
    """One digest message (Telegram HTML)."""
    if letter_key(v) == "company":
        return format_company_card(position, v, e)
    salary_raw = json.loads(v["salary_raw"]) if v["salary_raw"] else None
    profi = row_site(v) == "profi"
    kind = COMPANY_RU.get(e["company_kind"] or "unknown")
    who = v["employer"] or ("заказчик не указан" if profi else "компания не указана")
    head = f"<b>{position}. {_esc(v['title'])}</b> — {_esc(who)}" + (f" ({kind})" if kind and not profi else "")
    trudvsem = row_site(v) == "trudvsem"
    facts = ["🛠 заказ на profi.ru" if profi else None, "🇷🇺 Работа России" if trudvsem else None, f"💰 {human_from_raw(salary_raw)}", WORK_FORMAT_RU.get(v["work_format"]),
             f"📍 {v['area_name']}" if v["area_name"] else None, EMPLOYMENT_RU.get(v["employment"] or "unknown")]
    lead_bits = []
    hh_note = hh_contract_note(v)
    if hh_note:
        lead_bits.append(hh_note)
    lead_bits.append(f"🤝 ИП/ГПХ: {IP_RU.get(e['ip_gph_possible'], e['ip_gph_possible'])}")
    if e["is_agency"]:
        lead_bits.append("🏷 агентство")
    flags = json.loads(e["red_flags"]) if e["red_flags"] else []
    lines = [
        head,
        "   " + " · ".join(x for x in facts if x),
        "   " + " · ".join(lead_bits),
        f"   ⭐ Лид: <b>{e['total']}/100</b> (техника {e['tech_score']} · роль {e['role_score']} · лид {e['lead_score']})",
        f"   Что им нужно: {_esc(e['verdict'])}",
    ]
    waited = _row_get(v, "waiting_days") or 0
    if waited >= 2:
        lines[1] += f" · ⏳ в очереди {waited} дн."
    searching = _row_get(v, "searching_days") or 0
    if searching >= SEARCHING_LONG_DAYS:
        lines[1] += f" · 🔁 ищут {searching} дн."
    if _row_get(e, "floor"):
        lines.append("   📉 Ниже порога, взят по дневному минимуму: письмо предлагает отделяемый кусок работы")
    about = _company_line(v)
    if about:
        lines.append(f"   🏭 О компании: {_esc(about)}")
    if e["pitch_hint"]:
        lines.append(f"   ✉️ Зацепка: {_esc(e['pitch_hint'])}")
    if flags:
        lines.append(f"   ⚠️ {_esc('; '.join(flags))}")
    if trudvsem:
        lines += _portal_contacts(v)   # no hh.ru response here: the letter goes to the address the portal states
    lines.append(f"   {v['url']}")
    return "\n".join(lines)


def _portal_contacts(v: sqlite3.Row) -> list[str]:
    """«📧 Писать на:» and the contact person/phone of a «Работа России» vacancy (v9.25)."""
    raw = json.loads(v["raw_json"]) if v["raw_json"] else {}
    email = contact_email(v)
    out = [f"   📧 Писать на: <b>{_esc(email)}</b>" if email else "   📧 адреса нет"]
    who = [raw.get("contact_person"), *(raw.get("phones") or [])[:1]]
    who = [str(x) for x in who if x]
    if who:
        out.append("   📞 " + _esc(", ".join(who)))
    return out


def _dossier_contacts(v: sqlite3.Row) -> list[str]:
    """Site, general e-mail and phone from the employer dossier (v9.15) — empty when there is no dossier yet."""
    raw = _row_get(v, "company_brief")
    if not raw:
        return []
    try:
        brief = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [str(x) for x in (brief.get("website"), brief.get("contact_email"), brief.get("contact_phone")) if x]


def _company_line(v: sqlite3.Row) -> str:
    """One line of the employer dossier, so the owner sees what the letter was built on and can spot an invention."""
    raw = _row_get(v, "company_brief")
    if not raw:
        return ""
    try:
        brief = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    return str(brief.get("what_they_do") or "")[:300]


def format_outcome_dimensions(blocks: list[tuple[str, list[dict]]], curve: list[tuple[str, int, int]],
                              mature_days: int) -> str:
    """Outcomes sliced by feature. A cell too small for a percentage shows its count instead — the whole
    point of the report is to stop a two-observation cell from looking like a finding."""
    lines = ["<b>Что различает вакансии, на которые отвечают</b>",
             f"Считаются письма старше {mature_days} дн. — младшие ещё не дозрели. "
             "«Ответ» — компания написала и не отказала; приглашения и отказы показаны отдельно, "
             "доля — ответы и приглашения вместе."]
    for title, rows in blocks:
        if not rows:
            continue
        lines.append(f"\n<b>{_esc(title)}</b>")
        lines.append("<pre>                       писем  отв. пригл. отказ  доля</pre>")
        for r in rows:
            share = f"{r['rate']}%" if r["rate"] is not None else "мало данных"
            lines.append(f"<pre>{_esc(str(r['name']))[:22]:<22} {r['tracked']:>5} {r['answered']:>5} {r['invited']:>6} "
                         f"{r['refused']:>5}  {share}</pre>")
    lines.append("\n<b>Когда компания вообще реагирует</b> (ответ, приглашение или отказ)")
    lines.append("<pre>возраст    писем  реакц.  доля</pre>")
    for name, n, answered in curve:
        if n:
            lines.append(f"<pre>{name:<9} {n:>6} {answered:>6}  {round(100 * answered / n)}%</pre>")
    return "\n".join(lines)


def format_letter(employer: str | None, text: str, key: str = "hh", *, by_email: bool = False,
                  postscript: str = "") -> str:
    """Cover letter (or a profi.ru bid) as a separate Telegram message; <pre> gives one-tap copy in Telegram clients.

    The last door before Telegram: a letter written days ago is sent from the database verbatim, so the
    role-address label is cut here too (decision #50). `by_email` — the letter goes to the company's address, not
    as an hh.ru response (a «Работа России» vacancy, v9.25): the owner pastes the header into the mail subject,
    so it reads «Предложение партнёрства для …» like a company offer, whatever prompt wrote the text. `postscript`
    (`away_note`, v9.42) goes after the signature: the owner is away and the phone will not answer.
    """
    text = strip_role_address(text)
    if postscript:
        text = text.rstrip() + "\n\n" + postscript.strip()
    if key == "profi":
        return f"✉️ Предложение для «{_esc(employer or 'заказчика')}» (profi.ru):\n<pre>{_esc(text)}</pre>"
    if key == "company" or by_email:
        return f"🤝 Предложение партнёрства для «{_esc(employer or 'компании')}»:\n<pre>{_esc(text)}</pre>"
    return f"✉️ Отклик для «{_esc(employer or 'компании')}»:\n<pre>{_esc(text)}</pre>"


MONTHS_GEN_RU = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
                 "ноября", "декабря")


def _ru_span(start: date, end: date) -> str:
    if start.month == end.month and start.year == end.year:
        return f"с {start.day} по {end.day} {MONTHS_GEN_RU[end.month - 1]}"
    return f"с {start.day} {MONTHS_GEN_RU[start.month - 1]} по {end.day} {MONTHS_GEN_RU[end.month - 1]}"


def _ru_hours(n: int) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} час"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} часа"
    return f"{n} часов"


def away_note(settings: Settings, today: date | None = None) -> str:
    """The postscript every letter ends with while the owner is away (v9.42, decision #76), or "" outside the dates.

    Owner, 02.10: 3–28 October in China, the phone is unavailable — say so at the end of the response: the dates,
    +5 hours to Moscow, phone probably unreachable, write to e-mail, he will try to answer. The dates live in `.env`
    (`AWAY_FROM`, `AWAY_UNTIL`, `AWAY_WHERE`, `AWAY_TZ_SHIFT_H`), so the note disappears by itself after the trip.
    It starts `away_lead_days` before the departure: an answer to yesterday's letter lands during the trip.
    """
    start, end = settings.away_from, settings.away_until
    if start is None or end is None or end < start:
        return ""
    today = today or datetime.now(TZ).date()
    if today < start - timedelta(days=settings.away_lead_days) or today > end:
        return ""
    tz = ""
    if settings.away_tz_shift_h:
        tz = f", разница с Москвой {'+' if settings.away_tz_shift_h > 0 else '−'}{_ru_hours(settings.away_tz_shift_h)}"
    return (f"{_ru_span(start, end).capitalize()} я {settings.away_where.strip()}{tz}. Телефон, вероятно, будет "
            "недоступен — пишите, пожалуйста, на почту, постараюсь ответить.")


def hh_contract_note(row: sqlite3.Row) -> str | None:
    """What hh itself says about the contract form — a fact from the site, not the model's guess."""
    raw = _row_get(row, "civil_law_contracts")
    forms = [CONTRACT_RU[c] for c in (json.loads(raw) if raw else []) if c in CONTRACT_RU]
    if forms:
        return "✅ hh: оформление — " + ", ".join(forms)
    if _row_get(row, "accept_temporary"):
        return "✅ hh: оформление по ГПХ/совместительству"
    return None


COLLAPSED_LABELS = {
    "responded": "✅ Написал",
    "auto_responded": "✅ Откликнулся на hh.ru",
    "disliked": "👎 Мимо",
    "closed_stale": "⌛ Устарело",
}
_REASON_RU = {"salary": "зарплата", "format": "формат", "stack": "не мой стек", "agency": "агентство",
              "archived": "вакансия в архиве"}


MAIL_OUTCOME_RU = {"answered": "💬 ответили", "invited": "🤝 разговор", "refused": "🚫 отказ"}


def format_collapsed(kind: str, row: sqlite3.Row, when: datetime | None = None, reason: str | None = None,
                     outcome: str | None = None) -> str:
    """One-line replacement for a processed lead card. `outcome` is what the company answered to an e-mail (v9.47)."""
    when = when or datetime.now(TZ)
    label = COLLAPSED_LABELS.get(kind, kind)
    tail = f" · {_REASON_RU.get(reason, reason)}" if reason else ""
    if outcome:
        tail += f" · {MAIL_OUTCOME_RU.get(outcome, outcome)}"
    return (f"{label} {when.strftime('%d.%m')}{tail} · {_esc(row['employer'] or 'компания не указана')} · "
            f"<a href=\"{row['url']}\">{_esc(row['title'])}</a>")


MESSAGE_CHARS = 3500   # Telegram allows 4096; the gap covers HTML entities the escaping adds


def format_inbox(rows: list[sqlite3.Row]) -> list[str]:
    """Open leads, one line each, split into messages Telegram will accept.

    Without a daily quota the list can run to hundreds of lines (v9.14), and a single message over 4096
    characters is rejected outright — /inbox would simply stop answering just when it is needed most.
    """
    if not rows:
        return ["Все лиды обработаны — открытых нет."]
    lines = []
    for r in rows:
        try:
            d = datetime.fromisoformat(r["sent_at"]).astimezone(TZ).strftime("%d.%m")
        except (TypeError, ValueError):
            d = "—"
        mark = "⏸ " if r["deferred"] else ""
        lines.append(f"{mark}{d} · {r['total']} · {_esc(r['employer'] or '—')} · <a href=\"{r['url']}\">{_esc(r['title'][:60])}</a>")
    head = "<b>Открытые лиды</b> (сначала старые; ⏸ — отложенные внизу):"
    tail = f"\nИтого: {len(rows)}. Закрыть: кнопки под карточкой, /done <hh_id>, /cleanup [дней]."
    return _chunked([head] + lines + [tail])


def _chunked(lines: list[str], limit: int = MESSAGE_CHARS) -> list[str]:
    """Glue lines into as few messages as fit under `limit`; a single over-long line goes out on its own."""
    parts: list[str] = []
    cur: list[str] = []
    size = 0
    for line in lines:
        if cur and size + len(line) + 1 > limit:
            parts.append("\n".join(cur))
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    if cur:
        parts.append("\n".join(cur))
    return parts


def format_queue_tail(waiting: list[sqlite3.Row], total: int) -> str:
    """The leads still waiting their turn — one line each, letter on request.

    Since v9.14 these are mostly leads whose letter is not written yet: the send itself has no quota, but the
    letter pass has a time budget. They are not rejected — the queue outlives the day.
    """
    if not waiting:
        return ""
    head = (f"<b>Ждут очереди: {total}</b>" if total <= len(waiting)
            else f"<b>Ждут очереди: {total}</b> (ближайшие {len(waiting)})")
    lines = [head + " — письма к ним ещё не готовы, но лиды не отброшены."]
    for r in waiting:
        waited = r["waiting_days"] if "waiting_days" in r.keys() else 0
        age = f" · ждёт {waited} дн." if (waited or 0) >= 2 else ""
        lines.append(f"{r['total']}/100{age} · {_esc(r['employer'] or '—')} · "
                     f"<a href=\"{r['url']}\">{_esc((r['title'] or '')[:55])}</a> · /letter {r['hh_id']}")
    lines.append("Письмо по любой из них — командой /letter &lt;id&gt;, можно с пожеланием: "
                 "<code>/letter 12345678 больше про SCADA</code>")
    return "\n".join(lines)


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def digest_header(count: int, checked: int, when: datetime | None = None, open_before: int = 0,
                  work: dict[str, int] | None = None, invited: int | None = None, invited_days: int = 14,
                  sent_today: int = 0, floor_added: int = 0) -> str:
    """`work` = repo.work_totals(): the only daily word about how the service itself is doing (quiet mode).

    `invited` = repo.invited_since(): what the letters actually bought over the last `invited_days`.
    """
    when = when or datetime.now(TZ)
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    date = f"{when.day} {months[when.month - 1]}"
    tail = f"\nРабота за сутки: подходов {work['sittings']} · страниц {work['page_loads']}" if work else ""
    tail += f"\nНеобработанных с прошлых дней: {open_before} (/inbox)" if open_before else ""
    if invited is not None:
        tail += f"\nПриглашений за {invited_days} дн.: {invited} (/stats)"
    if floor_added:
        tail += f"\nДобрано по дневному минимуму (ниже порога): {floor_added}"
    if count == 0:
        if sent_today:
            noun = _plural(sent_today, "лид", "лида", "лидов")
            return (f"<b>Итог за {date}</b>: {sent_today} {noun} уже ушло сразу после подходов, "
                    f"нового к этому часу нет. Проверено {checked} вакансий.{tail}")
        return f"Сегодня лидов не нашлось. Проверено {checked} новых вакансий.{tail}"
    noun = _plural(count, "лид", "лида", "лидов")
    head = f"<b>Лиды за {date} — {count} {noun}</b> (проверено {checked} вакансий)"
    if sent_today:
        head += f"\nЕщё {sent_today} ушло сразу после подходов"
    return head + tail


LOGIN_NOTICE_DAYS = 3  # how many days ahead the noon digest starts to warn about the Claude login


def login_notice(expires: datetime | None, now: datetime | None = None) -> str:
    """The last line of the noon digest when the Claude login is about to end (v9.66, decision #96), else "".

    Days are calendar days in the owner's zone, not 24-hour spans: "завтра" at noon means tomorrow's date."""
    if expires is None:
        return ""
    now = (now or datetime.now(TZ)).astimezone(TZ)
    end = expires.astimezone(TZ)
    days = (end.date() - now.date()).days
    if days > LOGIN_NOTICE_DAYS:
        return ""
    if end <= now:
        head = f"Вход Claude истёк {'сегодня' if days == 0 else end.strftime('%d.%m')} в {end:%H:%M}."
    elif days == 0:
        head = f"Сегодня истекает вход Claude — в {end:%H:%M}."
    elif days == 1:
        head = f"Завтра истекает вход Claude — {end:%d.%m} в {end:%H:%M}."
    else:
        head = f"Вход Claude истекает через {days} {_plural(days, 'день', 'дня', 'дней')} — {end:%d.%m} в {end:%H:%M}."
    return f"🔑 {head}\nПродлить: <code>claude auth login</code> на сервере, между подходами."


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
