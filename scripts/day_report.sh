#!/usr/bin/env bash
# Разбор последних подходов: что ушло владельцу, с письмами или без, и как отработали стадии.
# Только чтение: БД открывается на чтение, браузер не трогается — можно запускать даже во время сбора.
# Использование: bash scripts/day_report.sh [ЧЧ:ММ | YYYY-MM-DD]   (по умолчанию — журнал за сегодня)
# До 29.09 лежал в корне как go_hh.sh; переименован — имя совпадало с личным лончером владельца (~/go_hh.sh).
set -uo pipefail
cd "$(dirname "$0")/.."
DB="data/hh_scout.db"
SINCE="${1:-today}"
q() { sqlite3 -column -header "$DB" "$1"; }
# journalctl без подсказки «you are currently not seeing messages from other users» в каждом вызове.
jr() { journalctl -q -u hh-scout --since "$SINCE" --no-pager 2>/dev/null; }
# Порог — из .env хозяйства (решение №52: 50), а не зашит в скрипт: владелец может его поменять.
THRESHOLD="$(grep -E '^SCORE_THRESHOLD=' .env 2>/dev/null | tail -1 | cut -d= -f2 | tr -dc '0-9')"
THRESHOLD="${THRESHOLD:-50}"

# Границы времени строятся через strftime с «T», как хранится в базе (`2026-09-22T01:42:55+00:00`): у datetime()
# разделитель — пробел, а ' ' < 'T', и сравнение строк втягивало лишние часы (за сутки насчитывалось 283 страницы
# вместо 86). DAY — местная полночь моментом UTC: `date('now','start of day')` это полночь UTC, то есть 03:00 МСК,
# и с ночными подходами (v9.15) такой фильтр терял всё, что случилось между полуночью и тремя часами.
DAY="strftime('%Y-%m-%dT%H:%M:%S','now','+3 hours','start of day','-3 hours')"
H24="strftime('%Y-%m-%dT%H:%M:%S','now','-24 hours')"
# Канал лида человеческими словами: по нему видно, откуда пришла компания (v9.13, v9.15).
CHANNEL="case when v.site = 'trudvsem' then 'Работа России' when v.site = 'zakupki' then 'закупки (ЕИС)'
           when v.search_pass = 'panel' then 'щитовик' when v.search_pass = 'design' then 'бюро'
           when v.search_pass = 'owen_si' then 'ОВЕН' when v.search_pass = 'plant' then 'эксплуатант'
           when v.search_pass = 'profi' then 'profi' when v.search_pass = 'similar' then 'похожие'
           else 'вакансия hh' end"
# Очередь — то же, что видит `repo.lead_queue`: выше порога или добрано дневным минимумом.
IN_QUEUE="v.status='evaluated' and v.recheck = 0 and (e.total >= $THRESHOLD or e.floor = 1)"

echo "=== Сейчас: $(date '+%d.%m %H:%M') ==="
echo "код: $(git log -1 --format='%h %ad %s' --date=format:'%d.%m %H:%M' 2>/dev/null | cut -c1-110)"
echo "порог: $THRESHOLD · незакоммичено: $(git status --porcelain 2>/dev/null | wc -l) файл(ов)"
# Режим на время отъезда (v9.42/v9.43, решения №76/№77): видно сразу, что отбор сужен и до какого числа приписка в письмах.
HOME_RE="$(grep -E '^HOME_REGIONS=' .env 2>/dev/null | tail -1 | cut -d= -f2-)"
AWAY_TO="$(grep -E '^AWAY_UNTIL=' .env 2>/dev/null | tail -1 | cut -d= -f2)"
FLOOR="$(grep -E '^DAILY_LETTERS_FLOOR=' .env 2>/dev/null | tail -1 | cut -d= -f2)"
[ -n "$HOME_RE" ] && echo "⚠️ домашние регионы (решение №77, откат — ROADMAP «По возвращении»): $(echo "$HOME_RE" | tr ',' '\n' | wc -l) шт., дневной минимум ${FLOOR:-5}"
[ -n "$AWAY_TO" ] && echo "✈️ приписка об отъезде в письмах до $AWAY_TO (решение №76)"
bash scripts/svc.sh status 2>/dev/null | grep -v '^● '
# Пока подход идёт, ключа next_crawl_at в kv нет (scheduler пишет его после прогона) — показываем сам подход.
q "select coalesce((select 'идёт #' || id || ' с ' || strftime('%H:%M', started_at, '+3 hours') from runs
                     where status='running' order by id desc limit 1),
                   (select strftime('%d.%m %H:%M', substr(value,1,19)) from kv where key='next_crawl_at'),
                   'не назначен') 'следующий подход',
         (select coalesce(sum(page_loads),0) from runs where started_at >= $DAY) || ' / ' ||
         coalesce((select value from kv where key = 'daily_cap:' || date('now','+3 hours')), '?') 'страниц за день';"

echo
echo "=== Сутки одной строкой ==="
q "select (select count(*) from runs where started_at >= $H24) подходов,
         (select count(*) from digest_items di join digests d on d.id=di.digest_id
            where d.sent_at >= $H24)                              лидов,
         (select count(*) from cover_letters where created_at >= $DAY)                   'писем сегодня',
         (select count(*) from vacancies v join evaluations e on e.vacancy_id=v.id where $IN_QUEUE) 'в очереди',
         (select count(*) from vacancies v join evaluations e on e.vacancy_id=v.id
            left join cover_letters c on c.vacancy_id=v.id
            where $IN_QUEUE and c.text is null)                                          'из них без письма';"

echo
echo "=== Прогоны за сутки ==="
q "select id, strftime('%d.%m %H:%M', started_at,'+3 hours') нач, time(finished_at,'+3 hours') кон, status, trigger,
          page_loads страниц, collected новых, prefiltered описаний, evaluated оценено,
          substr(coalesce(error,''),1,40) ошибка
     from runs where started_at >= $H24 order by id;"

echo
echo "=== Страницы по подходам за сутки: поиск / описания / в пул после оценки / чужая среда (v9.19: ночью поиск ≤ ~10) ==="
# Из журнала: «Прогон #N (…)» открывает подход, дальше «Сбор завершён: страниц X», «Описания: страниц Y»,
# «Оценка: … чужая среда W, в пул эксплуатантов Z» (v9.20: W — закрыто по единственной чужой среде). Только чтение журнала.
journalctl -q -u hh-scout --since "24 hours ago" --no-pager 2>/dev/null \
  | grep -E "Прогон #[0-9]+ \(|Сбор завершён: страниц|Описания: страниц|Оценка: оценено" \
  | sed -E 's/^[^ ]+ +[0-9]+ ([0-9]{2}:[0-9]{2}):[0-9]{2} .*Прогон #([0-9]+) .*/RUN \2 \1/;
            s/.*Сбор завершён: страниц ([0-9]+).*/SEARCH \1/;
            s/.*Описания: страниц ([0-9]+).*/DET \1/;
            s/.*Оценка: .*чужая среда ([0-9]+).*в пул эксплуатантов ([0-9]+).*/POOL \2 \1/;
            s/.*Оценка: .*в пул эксплуатантов ([0-9]+).*/POOL \1 —/;
            s/.*Оценка: .*/POOL — —/' \
  | awk '$1=="RUN"    { id=$2; when[id]=$3; order[++n]=id }
         $1=="SEARCH" { search[id]=$2 }
         $1=="DET"    { det[id]=$2 }
         $1=="POOL"   { pooled[id]=$2; locked[id]=$3 }
         END { printf "%-7s %-6s %-6s %-9s %-19s %s\n", "подход", "время", "поиск", "описаний", "в пул после оценки", "чужая среда";
               for (i=1;i<=n;i++) { id=order[i];
                 printf "#%-6s %-6s %-6s %-9s %-19s %s\n", id, when[id], (id in search ? search[id] : "—"),
                        (id in det ? det[id] : "—"), (id in pooled ? pooled[id] : "—"), (id in locked ? locked[id] : "—") } }'

echo
echo "=== Отправки за сутки (мгновенные и дайджест) ==="
q "select id, strftime('%d.%m %H:%M', sent_at, '+3 hours') время, items_count лидов,
          coalesce(note,'дайджест 12:00') вид
     from digests where sent_at >= $H24 order by id;"

echo
echo "=== Что ушло за сутки: по каналам ==="
q "select $CHANNEL канал, count(*) лидов, round(avg(e.total)) 'средний балл',
          sum(case when c.text is null then 1 else 0 end) 'без письма',
          sum(case when e.floor=1 then 1 else 0 end) 'ниже порога'
     from digest_items di
     join digests d on d.id = di.digest_id
     join vacancies v on v.id = di.vacancy_id
     left join evaluations e on e.vacancy_id = v.id
     left join cover_letters c on c.vacancy_id = v.id
    where d.sent_at >= $H24
    group by 1 order by 2 desc;"

# Лид без письма — это сбой: карточка без готового письма отправляться не должна (v9.14, v9.15).
echo
echo "=== Ушло БЕЗ письма (должно быть пусто) ==="
q "select strftime('%d.%m %H:%M', d.sent_at, '+3 hours') ушло, $CHANNEL канал,
          substr(coalesce(v.employer,'—'),1,24) компания, v.hh_id, di.letter_message_id 'id письма'
     from digest_items di
     join digests d on d.id = di.digest_id
     join vacancies v on v.id = di.vacancy_id
     left join cover_letters c on c.vacancy_id = v.id
    where d.sent_at >= $H24 and c.text is null
    order by d.sent_at;"

echo
echo "=== Последние 25 лидов (главное: есть ли письмо) ==="
q "select ушло, канал, компания, вакансия, балл, минимум, письмо from (
     select strftime('%d.%m %H:%M', d.sent_at, '+3 hours') ушло, $CHANNEL канал,
            substr(coalesce(v.employer,'—'),1,20) компания,
            substr(case when v.lead_kind='company' then '' else coalesce(v.title,'') end,1,24) вакансия,
            e.total балл,
            case when e.floor=1 then 'мин' else '' end минимум,
            case when c.text is null then 'НЕТ ПИСЬМА' else length(c.text)||' зн.' end письмо,
            d.sent_at ord, e.total tot
       from digest_items di
       join digests d on d.id = di.digest_id
       join vacancies v on v.id = di.vacancy_id
       left join evaluations e on e.vacancy_id = v.id
       left join cover_letters c on c.vacancy_id = v.id
      where d.sent_at >= $H24
      order by d.sent_at desc, e.total desc limit 25)
   order by ord, tot desc;"

echo
echo "=== Письма от первого лица (v9.27, решение №69: hh.ru отклоняет «работаем/мы» как рекламу организации) ==="
# Журнал: сколько раз правило вернуло черновик модели, сколько писем отбраковано совсем (две попытки) и сколько
# правок редактора отброшено из-за него. Единичные переписывания — норма; отклонено > 0 — смотреть «Журнал подхода».
VOICE_FIX="$(jr | grep -c "правим и переписываем: письмо от одного человека")"
VOICE_REJ="$(jr | grep -c "отклонено: письмо от одного человека")"
VOICE_ED="$(jr | grep -c "Редактор вернул текст с ошибкой (письмо от одного человека")"
echo "по журналу: переписано моделью $VOICE_FIX, отклонено после двух попыток $VOICE_REJ, правка редактора отброшена $VOICE_ED"
# База: письма за сутки, где множественное число всё же осталось (должно быть 0), и старые письма с ним — те уже
# в чате, при отправке владелец правит руками. LIKE в sqlite не знает кириллического регистра, поэтому обе формы.
PLURAL="(c.text like '%работаем%' or c.text like '%Работаем%' or c.text like '%пишем%' or c.text like '%Пишем%'
         or c.text like '%предлагаем%' or c.text like '%Предлагаем%' or c.text like '% мы %' or c.text like '%Мы %'
         or c.text like '% наши %' or c.text like '%Наши %' or c.text like '% наша %' or c.text like '%Наша %')"
q "select (select count(*) from cover_letters c where c.created_at >= $H24) 'писем за сутки',
          (select count(*) from cover_letters c where c.created_at >= $H24 and $PLURAL) 'из них с «мы/работаем» (должно быть 0)',
          (select count(*) from cover_letters c where $PLURAL) 'всего в базе с «мы/работаем» (старые — править руками)';"

echo
echo "=== Очередь, каналы компаний и что ждёт открытия ==="
q "select (select count(*) from vacancies where site='owen' and status='new')             'ОВЕН ждёт',
         (select count(*) from vacancies where site='owen' and status='sent')             'ОВЕН ушло',
         (select count(*) from vacancies where skip_reason='plant_pool')                  'эксплуатанты в пуле',
         (select count(*) from vacancies where skip_reason='plant_pool' and raw_json is not null) 'из них со страницей',
         (select count(*) from vacancies where search_pass='plant' and status='to_fetch') 'эксплуатанты к открытию',
         (select count(*) from vacancies where search_pass='plant' and status='prefiltered') 'эксплуатанты на оценке',
         (select count(*) from vacancies where search_pass='plant' and status='sent')     'эксплуатанты ушло',
         (select count(*) from vacancies where lead_kind='company' and site='hh' and status='to_fetch') 'компаний к открытию',
         (select count(*) from vacancies where lead_kind='vacancy' and status='to_fetch')               'вакансий к открытию',
         (select count(*) from vacancies where skip_reason='low_priority_expired' and updated_at >= $H24) 'списано неоткрытыми за сутки';"

echo
echo "=== Источники без браузера: «Работа России» (v9.25) и закупки (v9.26) ==="
# Строки портала: prefiltered — в оценке, new — прошли правила и ждут допуска (TRUDVSEM_PER_RUN за подход).
# Закупки: new — извещение без контракта (ждёт ежедневного запуска), prefiltered — победитель найден, в оценке.
q "select (select count(*) from vacancies where site='trudvsem' and status='new')         'РР ждут допуска',
         (select count(*) from vacancies where site='trudvsem' and status='prefiltered') 'РР в оценке',
         (select count(*) from vacancies where site='trudvsem' and status='evaluated')   'РР в очереди',
         (select count(*) from vacancies where site='trudvsem' and status='sent')        'РР ушло',
         (select count(*) from vacancies where site='trudvsem' and status='skipped' and skip_reason='no_email') 'РР без e-mail',
         (select count(*) from vacancies where site='zakupki' and status='new')          'закупки ждут контракта',
         (select count(*) from vacancies where site='zakupki' and status='prefiltered')  'победители в оценке',
         (select count(*) from vacancies where site='zakupki' and status='evaluated')    'победители в очереди',
         (select count(*) from vacancies where site='zakupki' and status='sent')         'победители ушло',
         (select count(*) from vacancies where site='zakupki' and status='skipped' and skip_reason like 'tender:%') 'закупки без контракта/поставщика';"
q "select 'Работа России' источник, coalesce(substr(replace(value,'T',' '),1,16),'—') 'последняя синхронизация (UTC)',
         coalesce(substr(value, instr(value,'|')+1),'') 'в выдаче|новых' from kv where key='trudvsem_last'
   union all
   select 'закупки', coalesce(substr(replace(value,'T',' '),1,16),'—'), coalesce(substr(value, instr(value,'|')+1),'')
   from kv where key='zakupki_last';"
q "select v.employer компания, coalesce(v.area_name,'') город, substr(coalesce(json_extract(v.raw_json,'$.contract_subject'), v.title),1,70) контракт,
         coalesce(json_extract(v.raw_json,'$.contract_signed'),'') 'от', v.status статус
   from vacancies v where v.site='zakupki' and v.employer is not null order by v.updated_at desc limit 8;"

echo
echo "=== Журнал подхода (стадии, письма, отправка) ==="
# Построчные «Письмо для … — правим и переписываем» и «Редактор поправил» сюда не берутся: при шести подходах
# по 30 писем они вытесняли из хвоста сами стадии, а длина каждого письма и так видна в таблице лидов.
# Неудачи писем («Письмо для … отклонено») остаются.
jr | grep -E "Прогон #|План сбора|Серия |Пауза |Отклики: синхрон|Префильтр|Триаж:|Описания:|Каталог ОВЕН|Эксплуатанты|допущено|Оценка:|Письма:|Бюджет времени|отклонено|прежним правилам|отправлено сразу|Дневной минимум|Добрано|Дайджест #|Карточка .* отозвана|Сбор завершён|Работа России:|Закупки:|Победитель закупки" \
  | cut -c1-200 | tail -60

echo
echo "=== Предупреждения и ошибки ==="
# Сервис пишет логи в stdout, и journald ставит всем строкам приоритет info — `journalctl -p warning` всегда пуст.
# Поэтому уровень берём из текста строки. Сетевые повторы aiogram (Telegram не ответил, повтор через N с) — шум
# самовосстановления: одной строкой-счётчиком, а не пятнадцатью строками хвоста.
WARN="$(jr | grep -E " (WARNING|ERROR|CRITICAL) |Traceback")"
if [ -z "$WARN" ]; then
  echo "чисто"
else
  NET="$(grep -cE "aiogram.dispatcher: (Failed to fetch updates|Sleep for)" <<<"$WARN")"
  [ "$NET" -gt 0 ] && echo "сетевые повторы Telegram (aiogram): $NET строк"
  echo "по уровням и источникам:"
  grep -vE "aiogram.dispatcher: (Failed to fetch updates|Sleep for)" <<<"$WARN" \
    | grep -oE " (WARNING|ERROR|CRITICAL) +[a-z_.]+" | sort | uniq -c | sort -rn | head -10
  echo "последние:"
  grep -vE "aiogram.dispatcher: (Failed to fetch updates|Sleep for|Received SIGTERM)" <<<"$WARN" | cut -c1-200 | tail -15
fi

echo
echo "=== Доступ к сайтам с хоста (решение №66: следующие источники ждут прямого маршрута на роутере) ==="
# curl без браузера, по 8 с на сайт, параллельно. Коды: 200 — открыт; 460/403 на главной — гео-блок VPN-маршрута;
# 000 — таймаут (тоже гео-блок); 429 у avito — Qrator, источник закрыт. Как только trudvsem/insat отвечают 200 —
# можно возвращаться к разработке: план в docs/ROADMAP.md, пункт «Открыть с хоста прямым маршрутом».
UA="Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
probe() {  # $1 — номер строки (порядок вывода), $2 — метка, $3 — URL, $4 — зачем
  local code
  code="$(curl -s -m 8 -o /dev/null -w '%{http_code}' -A "$UA" "$3" 2>/dev/null)"; code="${code:-000}"
  case "$code" in
    200) v="открыт" ;;
    000) v="таймаут — нужен прямой маршрут" ;;
    429) v="защита сайта (не маршрут)" ;;
    *)   v="гео-блок ($code) — нужен прямой маршрут" ;;
  esac
  printf '%s\t%-22s\t%s\t%s\n' "$1" "$2" "$v" "$4"
}
{
  probe 1 "trudvsem.ru"          "https://trudvsem.ru/"                                              "источник v9.25: открытое API «Работы России»" &
  probe 2 "opendata.trudvsem.ru" "https://opendata.trudvsem.ru/api/v1/vacancies?text=%D0%90%D0%A1%D0%A3&limit=1" "  само API (JSON, без браузера и лимита; отвечает ~9 с)" &
  probe 3 "insat.ru"             "https://insat.ru/"                                                 "2-й: каталог интеграторов MasterSCADA" &
  probe 4 "profi.ru"             "https://profi.ru/"                                                 "решение владельца: v7 готов, выключен 20.09" &
  probe 5 "zakupki.gov.ru"       "https://zakupki.gov.ru/"                                           "канал tender v9.26: RSS + страницы ЕИС, по запросу в минуту" &
  probe 6 "hh.ru"                "https://hh.ru/"                                                    "основной источник (через VPN — нероссийский IP, риск №51)" &
  probe 7 "rabota.ru"            "https://www.rabota.ru/"                                            "открыт и так; API нет" &
  probe 8 "owen.ru"              "https://owen.ru/"                                                  "каталог интеграторов ОВЕН (по воскресеньям 04:00); прямой маршрут с 15.11" &
  wait
} | sort -n | cut -f2-

