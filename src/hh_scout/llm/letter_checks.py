"""Deterministic checks on a cover letter's text — the rules no model is trusted to keep on its own.

Used on the way in (the bridge answer, and again the editor's answer) and on the way out (`ranker.format_letter`
sends a letter written days ago from the database verbatim). `CODE_RULES` is folded into the letter's rules
stamp (`cover_letter.rules_hash`), so tightening a regex here makes stored letters stale the same way a prompt
edit does — decision #50 was born from a code rule that stored letters violated.
"""

from __future__ import annotations

import logging
import re

log = logging.getLogger(__name__)

# The letter must never quote money — neither the owner's figure nor the vacancy's (decisions #22-24).
# 1) a figure next to a currency word; 2) a five-or-six-digit figure (with or without a thousands space) next to
# money context; 3) «ставка от 2500», «2500 в час»; 4) shorthand like 300k / 300к; 5) a percentage under 100.
# A phone (+7 …, digits with dashes), a vacancy id, a year, «100 %» and a project size («SCADA на 2500 тегов»)
# are not money and must not trip the rule.
_CONTEXT = r"(?:вилк|ставк|бюджет|оклад|доход|зарплат|ориентир|сумм|стоимост|оплат|гонорар|тариф|смет)"
_SPACE = "[   ]?"
_NOT_A_SIZE = r"(?!\s*(?:тег|точ|сигнал|параметр|переменн))"                 # 2500 тегов / точек / сигналов
_FIGURE = r"(?<![\d+\-()])\d{2,3}" + _SPACE + r"\d{3}(?![\d\-])" + _NOT_A_SIZE   # 120 000 / 120000, not a phone or an id
MONEY_RE = re.compile(
    r"\d[\d   ]{2,}\s*(?:₽|руб|р\.|тыс|на руки)"
    r"|(?:₽|руб|тыс)\s*\d"
    r"|" + _CONTEXT + r"[^\n.]{0,40}?" + _FIGURE +
    r"|" + _FIGURE + r"[^\n.]{0,40}?" + _CONTEXT +
    r"|" + _CONTEXT + r"[^\n.]{0,25}?(?<![\d+\-()])\d{4,6}(?![\d\-])" + _NOT_A_SIZE +
    r"|(?<![\d+\-()])\d{3,6}\s*(?:в|за)\s*(?:час|день|смену|месяц|мес\b)"
    r"|(?<![\w+\-])\d{2,3}\s?[kк](?![\w-])"
    r"|(?<!\d)[1-9]\d?\s?%",
    re.IGNORECASE)

# Phrases that make the letter read as a mailshot or as flattery of the recruiter.
BANNED = ("помогу закрыть", "закрыть позицию", "закрыть вакансию", "уникальн", "инновацион", "уважаемые",
          "динамично развивающ", "выполните kpi", "сэкономите на зарплате", "сэкономите бюджет", "сэкономить бюджет",
          # v9.51 (decision #82): the unambiguous marks of machine and brochure prose. Only whole phrases — a bare
          # «обеспечивает» or «является» is a matter for the prompt and the editor, a substring ban would refuse good letters
          "важно отметить", "стоит отметить", "следует подчеркнуть", "богатый опыт", "богатым опытом",
          "индивидуальный подход", "индивидуальным подходом", "высокий уровень", "высоком уровне", "лучшие практики",
          "лучших практик", "в современных условиях", "надеюсь на сотрудничество", "надеюсь на дальнейшее",
          "надеюсь на плодотворное",
          # decision #83: the reverse-vending machine is «фандомат» and nothing else — «постомат» was a typo that
          # had spread from the resume into 43 letters; the owner never built a parcel locker
          "постомат", "постамат")

# The letter must never sort its reader by job title: "Для отдела кадров: подряд не требует…" reads as a mailshot,
# and the owner deleted that label by hand from every letter that had it (v9.6, decision #38). Cutting the label is
# cheaper and surer than regenerating the whole letter, so it is cut, not rejected.
# Three shapes: «(Отдельно) для <кого-то>:», «<Отделу|Службе|Менеджеру …> <кадров|подбора…>:» and
# «Кадровой службе:» / «HR-отделу:» opening a sentence.
ROLE_ADDRESS_RE = re.compile(
    r"(?:\A|\n|(?<=\.)[ \t])[ \t]*(?:"
    r"(?:отдельно\s+)?для\s+[^:\n]{0,60}?(?:кадр|подбор|персонал|hr|рекрут|руководител|директор|начальник|менеджер)[^:\n]{0,20}"
    r"|(?:отдел[уа]?|служб[еа]|менеджер[уа]?|специалист[уа]?|руководител[юя]|директор[уа]?|коллег[иа]м?)\s+[^:\n]{0,40}?"
    r"(?:кадр|подбор|персонал|hr|рекрут|проект|производств)[^:\n]{0,20}"
    r"|(?:кадров\w*\s+|hr[- ]?)(?:служб|отдел|част|специалист|менеджер)\w*"
    r"):[ \t]*",
    re.IGNORECASE)

PHONE_RE = re.compile(r"\+?\d[\d\s()\-]{8,}\d")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

# The letter is written by one person and must read so (decision #69): hh.ru refused a response that said
# «Работаем по договору с ИП…» («нарушает правила сервиса») and took the same text once the owner changed it to
# «Работаю…» — the plural reads as a firm advertising its services, which the site's rules forbid. Explicit forms,
# not `наш\w*`: «нашёл вашу вакансию» is a perfectly good first line. A hit is refused, not cut: one verb changes the
# agreement of the whole sentence, so the model rewrites.
PLURAL_VOICE_RE = re.compile(
    r"(?<![\w-])(?:мы|нас|нам|нами|наш|наша|наше|наши|нашего|нашей|нашему|нашим|наших|нашими|нашу"
    r"|работаем|предлагаем|делаем|пишем|берём|берем|берёмся|беремся|выезжаем|можем|сделаем|напишем"
    r"|подключимся|приедем)(?![\w-])",
    re.IGNORECASE)

# The stamp is the text of the rules themselves, so any edit above changes it without anyone remembering to bump it.
# The signature rule lives in `signature_problem`, not in a regex, so its shape is stamped by hand (decision #58).
# A letter that goes by e-mail (trudvsem, catalogue companies, tenders) goes alone: no resume is attached and there is
# no hh.ru page beside it (decision #70). «Резюме прикладываю к письму» promises what the reader never gets, and «ориентир
# в резюме» points at a figure they cannot see; the letter must carry its facts itself. Refused, not cut: the money
# sentence is rebuilt as a whole, not by deleting three words.
ATTACHMENT_RE = re.compile(
    r"резюме\s+(?:прикладываю|прилагаю|приложено|приложил|прикрепл\w*|во\s+вложении|в\s+приложении|в\s+прикреплённом)"
    r"|(?:прикладываю|прилагаю|прикрепляю|приложу)\s+(?:к\s+письму\s+)?резюме"
    r"|во\s+вложении|в\s+прикреплённом\s+файле|см\.\s*резюме|в\s+приложенном\s+резюме"
    r"|(?:ориентир\w*|сумм\w*|цифр\w*|указан\w*)\s+в\s+(?:моём\s+)?резюме|резюме\s+на\s+hh",
    re.IGNORECASE)

# The first paragraph is all a reader is sure to read, so it carries the offer itself (decision #101, v9.71): what the
# company makes and what the author can do for it, then the format — «Работаю по ИП, на подряд». Until v9.71 it opened
# with the vacancy («Пишу по вакансии «Слесарь» не на эту должность и не в штат…», decision #85): ~127 characters
# before the point, and the reader saw one more application. Now the paragraph must carry «подряд» and «ИП», be short,
# and not open with the vacancy, the author's name or a disclaimer. Refused, not patched: the model rewrites it.
GREETING_RE = re.compile(r"\A\s*(?:здравствуйте|добрый\s+день|доброе\s+утро|добрый\s+вечер)[^\n.!]{0,40}[.!,]?[ \t]*",
                         re.IGNORECASE)
_IP_RE = re.compile(r"(?<![\w-])ИП(?![\w-])")
OPENING_MAX_CHARS = 400   # the prompts ask for two sentences, ~250 characters
_OPENING_START_RE = re.compile(r"\A\W*(?:пишу|откликаюсь|обращаюсь|меня\s+зовут|на\s+должность|по\s+вакансии|"
                               r"в\s+ответ\s+на|увидел|нашёл|нашел)\b", re.IGNORECASE)
_OPENING_DISCLAIMER_RE = re.compile(r"не\s+претендую|не\s+на\s+эту\s+должность|не\s+в\s+штат", re.IGNORECASE)
OPENING_RULE = (f"opening:first-paragraph/подряд+ИП/max{OPENING_MAX_CHARS}/{_OPENING_START_RE.pattern}/"
                f"{_OPENING_DISCLAIMER_RE.pattern}/offer-no-vacancy")

# v9.60 (decision #91, owner 22.12.2026): he is often on site or travelling and the phone is out of reach, so every
# letter says how to reach him — a message or an e-mail, answered within a day. The wording is fixed in the prompts;
# the check only asks for its three anchors, so a letter is not thrown away over a comma.
CONTACT_LINE = ("Я часто бываю на объектах и в командировках, телефон там не всегда доступен. Надёжнее написать в Telegram"
                " или WhatsApp на этот номер либо на почту — стараюсь отвечать в течение суток.")
CONTACT_RULE = "contact:telegram+whatsapp+в течение суток/before-signature"

CODE_RULES = "\n".join((MONEY_RE.pattern, "|".join(BANNED), ROLE_ADDRESS_RE.pattern, PLURAL_VOICE_RE.pattern,
                         ATTACHMENT_RE.pattern, "signature:4-lines/ИП/phone/email", OPENING_RULE, CONTACT_RULE))


def strip_role_address(text: str) -> str:
    """Drop a "Для отдела кадров:" label, keeping the sentence it introduced (decision #38).

    The owner did exactly this by hand before sending: the thought is right, naming the reader's job is not.
    """
    out: list[str] = []
    cuts: list[int] = []   # where in the result the sentence that lost its label now begins
    last = pos = 0
    for m in ROLE_ADDRESS_RE.finditer(text):
        log.info("Убрал из письма обращение по должности: «%s»", m.group(0).strip())
        lead = m.group(0)[0]
        chunk = text[last:m.start()] + (lead if lead.isspace() else "")   # keep the break, drop the label
        out.append(chunk)
        pos += len(chunk)
        cuts.append(pos)
        last = m.end()
    if not cuts:
        return text
    out.append(text[last:])
    chars = list("".join(out))
    for i in cuts:                       # the label carried the capital letter — give it back
        if i < len(chars):
            chars[i] = chars[i].upper()
    return "".join(chars)


def money_problem(text: str) -> str:
    return "в тексте есть денежная сумма — ни одной цифры про деньги быть не должно" if MONEY_RE.search(text) else ""


def cliche_problem(text: str) -> str:
    low = text.lower()
    for phrase in BANNED:
        if phrase in low:
            return f"запрещённый оборот «{phrase}» — письмо должно быть деловым, без штампов и лести"
    return ""


def voice_problem(text: str) -> str:
    """The author speaks for himself: «мы», «работаем», «наши инженеры» make the letter a firm's advertisement.

    hh.ru's moderation refused exactly such a response (decision #69), and a sole trader has no «мы» anyway.
    """
    m = PLURAL_VOICE_RE.search(text)
    if not m:
        return ""
    return (f"письмо от одного человека, а «{m.group(0)}» читается как отклик от имени организации — hh.ru отклоняет "
            "такой отклик как рекламу услуг; пиши от первого лица единственного числа: работаю, беру, приеду")


def opening_paragraph(text: str) -> str:
    """The first paragraph after the greeting — what a recruiter actually reads."""
    body = GREETING_RE.sub("", text.strip(), count=1)
    for line in body.splitlines():
        if line.strip():
            return line.strip()
    return ""


def opening_problem(text: str, offer: bool = False) -> str:
    """The letter opens with the company's business and the offer, then the format (decision #101).

    `offer` — a partnership offer to a company: its first paragraph does not mention the vacancy it was found by.
    """
    first = opening_paragraph(text)
    low = first.lower()
    sample = ("«Вы собираете шкафы управления насосами — могу писать для них программы ПЛК и панелей оператора. "
              "Работаю по ИП, на подряд.»" if offer else
              "«Для ваших линий розлива могу взять программы ПЛК и экраны SCADA. Работаю по ИП, на подряд; задачи "
              "вакансии «…» беру в этом формате.»")
    how = ("первый абзац после приветствия — две короткие фразы: что делает компания (её словами) и что я могу для "
           f"этого сделать, затем формат; образец: {sample}")
    m = _OPENING_START_RE.search(first) or _OPENING_DISCLAIMER_RE.search(first)
    if m:
        return (f"письмо начинается с «{m.group(0).strip()}» — читатель видит обычный отклик и дальше не читает; начни "
                f"с дела компании, без слов о вакансии, должности и штате: {how}")
    if offer and "ваканси" in low:
        return f"первый абзац предложения компании не упоминает вакансию — только её дело и что я для него делаю: {how}"
    if "подряд" not in low or not _IP_RE.search(first):
        return f"в первом абзаце должны стоять слова «подряд» и «ИП» — формат виден сразу: {how}"
    if len(first) > OPENING_MAX_CHARS:
        return (f"первый абзац — {len(first)} знаков, нужно не больше {OPENING_MAX_CHARS}: дальше него читают редко; "
                f"{how}, а всё остальное — вторым абзацем")
    return ""


def attachment_problem(text: str) -> str:
    """An e-mail letter must not promise a resume or point at one (decision #70): there is none beside it."""
    m = ATTACHMENT_RE.search(text)
    if not m:
        return ""
    return (f"письмо уходит по e-mail без резюме — «{m.group(0)}» обещает то, чего читатель не получит; всё об опыте "
            "должно быть в самом тексте, а про деньги — одна фраза без отсылки к резюме")


def contact_problem(text: str) -> str:
    """The letter must say how to reach the owner when the phone is off (decision #91)."""
    low = text.lower()
    if "telegram" in low and "whatsapp" in low and "в течение суток" in low:
        return ""
    return f"нет строки о связи — отдельным абзацем перед подписью, дословно: «{CONTACT_LINE}»"


def signature_problem(text: str) -> str:
    """The last four non-empty lines must be: name, «… работаю по договору (ИП)», phone, e-mail (prompt §7).

    The one structural rule no regex could *repair* (decision #50) — but it can be *checked*, and a letter
    without the format line is the one the reader cannot place months later. The e-mail line came with
    decision #58: a customer often finds it easier to write or to send documents than to call.
    """
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if len(lines) < 4:
        return "подпись не найдена — в конце должны быть четыре строки: имя, формат работы, телефон, e-mail"
    name, fmt, phone, email = lines[-4], lines[-3], lines[-2], lines[-1]
    if not EMAIL_RE.search(email) or len(email) > 60:
        return "последняя строка подписи должна быть e-mail из резюме"
    if not PHONE_RE.search(phone) or len(phone) > 40:
        return "предпоследняя строка подписи должна быть телефоном из резюме"
    if "ип" not in fmt.lower() or len(fmt) > 120:
        return "вторая строка подписи должна называть формат работы: «… работаю по договору (ИП)»"
    if len(name) > 60 or name.endswith((".", "!", "?")):
        return "первая строка подписи должна быть именем из резюме, без предложений"
    return ""
