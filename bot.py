"""
Бот для отслеживания тендеров goszakupki.by (YandexGPT 5.1 + словарь)
Версия с фильтром по отрасли, охватом 200 лотов и счётчиком максимума в heartbeat
"""
import html
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib3

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from keywords import NOT_SUITABLE, STRONG, WEAK
from openai import OpenAI

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
try:
    requests.packages.urllib3.disable_warnings()
except Exception:
    pass

load_dotenv()

TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_IDS = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_IDS", "").split(",") if c.strip()]
YANDEX_API_KEY = os.environ.get("YANDEX_API_KEY", "").strip()
YANDEX_FOLDER_ID = os.environ.get("YANDEX_FOLDER_ID", "").strip()
BY_PROXY = os.environ.get("BY_PROXY", "").strip()
INTERVAL = int(os.environ.get("CHECK_INTERVAL_MIN", "20")) * 60
YANDEX_MODEL = os.environ.get("YANDEX_MODEL", "yandexgpt-5.1/latest")
FORCE_TEST = os.environ.get("FORCE_TEST", "").strip() == "1"
CHECK_ALL = os.environ.get("CHECK_ALL", "").strip() == "1"

BASE = "https://goszakupki.by"
LIST_URL = BASE + "/tenders/posted"
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.db")

HEARTBEAT_HOUR = 12
HEARTBEAT_MINUTE = 0
HEARTBEAT_TZ_OFFSET = 3

stats_checks = 0
stats_new = 0
stats_matched = 0
stats_errors = 0
stats_zero_pages = 0
stats_max_new_per_check = 0  # максимум новых лотов за одну проверку

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("tenderbot")

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9",
})
if BY_PROXY:
    session.proxies = {"http": BY_PROXY, "https": BY_PROXY}

yandex_client = None
if YANDEX_API_KEY and YANDEX_FOLDER_ID:
    try:
        yandex_client = OpenAI(
            api_key=YANDEX_API_KEY,
            base_url="https://ai.api.cloud.yandex.net/v1",
            project=YANDEX_FOLDER_ID,
        )
        log.info("YandexGPT клиент инициализирован")
    except Exception as ex:
        log.warning("не удалось инициализировать YandexGPT: %s", ex)

DEAD_STATUSES = ["заверш", "отмен", "несостояв", "определение победителя", "подписание договора"]
LINK_RE = re.compile(r"/(?:marketing|single-source|request|auction|trade|tender|purchase)/view/(\d+)")

# Отрасли, которые явно НЕ подходят
WRONG_INDUSTRIES = [
    "медицин", "здравоохран", "фармацевт", "медицинск",
    "строител", "ремонт", "архитектур",
    "транспорт", "логистик", "перевозк",
    "образован", "школ", "университет", "колледж",
    "оборон", "военн", "полици", "мчс",
    "культура", "спорт", "туризм",
    "коммунальн", "жкх", "благоустройств",
    "информационн", "программн", "компьютер",
    "энергетик", "электро", "связь", "телеком",
]


def http_get(url, params=None, tries=3):
    last = None
    for i in range(tries):
        try:
            r = session.get(url, params=params, timeout=40, verify=False)
            r.raise_for_status()
            return r.text
        except Exception as ex:
            last = ex
            time.sleep(5 * (i + 1))
    raise last


def warmup():
    try:
        session.get(BASE + "/", timeout=30, verify=False)
        time.sleep(2)
        log.info("сессия прогрета")
    except Exception as ex:
        log.warning("прогрев не удался: %s", ex)


def looks_like_login(html_text):
    return ("Вход" in html_text and "auc" not in html_text) or "/site/login" in html_text


def parse_industry_from_row(tr):
    """Извлекает отрасль из строки таблицы."""
    cells = tr.find_all(["td", "th"])
    for cell in cells:
        text = cell.get_text(" ", strip=True)
        if ">" in text and "/" in text:
            return text
    return ""


def is_wrong_industry(industry):
    """Проверяет, относится ли отрасль к явно неподходящим."""
    if not industry:
        return False
    industry_low = industry.lower()
    for wrong in WRONG_INDUSTRIES:
        if wrong in industry_low:
            return True
    return False


def parse_list(html_text):
    soup = BeautifulSoup(html_text, "html.parser")
    out = []
    seen_ids = set()

    for a in soup.find_all("a", href=LINK_RE):
        m = LINK_RE.search(a["href"])
        if not m:
            continue
        tender_id = int(m.group(1))
        if tender_id in seen_ids:
            continue
        seen_ids.add(tender_id)

        title = a.get_text(" ", strip=True)
        if not title:
            continue

        tr = a.find_parent("tr")
        number = customer = procedure = status = deadline = price = industry = ""

        if tr:
            tds = tr.find_all(["td", "th"])
            if tds:
                for td in tds:
                    mt = re.search(r"auc\d+", td.get_text(" ", strip=True))
                    if mt:
                        number = mt.group(0)
                        break

                cell_with_link = a.find_parent(["td", "th"])
                if cell_with_link:
                    clone = BeautifulSoup(str(cell_with_link), "html.parser")
                    for x in clone.find_all("a"):
                        x.decompose()
                    org = clone.get_text(" ", strip=True)
                    org = re.sub(r"в\s+(ГИАС|ИС)\s*[«Тендеры\s:]*\d+", "", org).strip()
                    customer = org[:200]

                industry = parse_industry_from_row(tr)

                other_cells = [td.get_text(" ", strip=True) for td in tds if td is not cell_with_link]
                for txt in other_cells:
                    low = txt.lower()
                    if any(k in low for k in ["аукцион", "запрос", "конкурс", "заявка", "источник", "процедура"]):
                        if not procedure:
                            procedure = txt
                    elif any(k in low for k in ["подача", "ожидание", "проводятся", "рассмотрение",
                                                 "определение", "подписание", "завершен", "отменен",
                                                 "признан", "приостановлен", "предварительный",
                                                 "утверждение", "различен", "выбран"]):
                        if not status:
                            status = txt
                    elif re.search(r"\d{2}\.\d{2}\.\d{4}", txt):
                        if not deadline:
                            deadline = txt
                    elif "byn" in low:
                        if not price:
                            price = txt

        out.append({
            "id": tender_id,
            "title": title,
            "url": BASE + a["href"],
            "customer": customer,
            "number": number,
            "procedure": procedure,
            "status": status,
            "deadline": deadline,
            "price": price,
            "industry": industry,
            "dead": any(s in status.lower() for s in DEAD_STATUSES),
        })

    return out


def fetch_lot_text(lot):
    try:
        soup = BeautifulSoup(http_get(lot["url"], tries=2), "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        return soup.get_text(" ", strip=True)[:4000]
    except Exception as ex:
        log.warning("не открылась страница лота %s: %s", lot["id"], ex)
        return ""


def norm(s):
    return s.lower().replace("ё", "е")


COMPILED = {
    level: {cat: [re.compile(p) for p in pats] for cat, pats in groups.items()}
    for level, groups in (("strong", STRONG), ("weak", WEAK))
}


def match(text):
    t = norm(text)
    for level in ("strong", "weak"):
        found = []
        for cat, pats in COMPILED[level].items():
            words = []
            for p in pats:
                m = p.search(t)
                if m:
                    words.append(m.group(0).strip())
            if words:
                found.append(f"{cat}: {', '.join(sorted(set(words)))}")
        if found:
            return level, found
    return None, []


YANDEX_SYSTEM = """Ты помогаешь компании-поставщику пищевых ингредиентов отбирать тендеры.
Профиль компании (подходит ТОЛЬКО всё из этого списка):
- пищевые добавки, в том числе комплексные;
- красители (кармин, аннатто, куркумин, каротин и др.) и колеры (сахарный колер, карамельный краситель);
- ароматизаторы;
- экстракты (только пищевые/для производства, не косметические/медицинские);
- эмульгаторы: все Е471, Е472 (a-f), Е481 и аналогичные;
- лизоцим, низин;
- ферменты: химозин, липаза, лактаза, галактозидаза, пепсин, реннин/реннет/сычужный фермент.

Явно НЕ подходят (ставь "no"):
- транспорт, стройка, ремонт, уборка, оргтехника, запчасти, одежда, мебель, бумага, канцтовары, бланочная продукция;
- медицинские товары: иммуноферментный анализ (ИФА), реагенты, тест-системы, клинико-диагностическое оборудование;
- БАДы (в таблетках/капсулах/порошках), спортивное питание, энтеральное питание;
- стабилизаторы напряжения, выпрямители, электротехника;
- косметические, текстильные, кожевенные, строительные красители (для волос, ткани, бумаги, кожи, обуви);
- готовая пищевая продукция и сырьё: яйца, рыба, мясо, хлеб, фрукты, овощи, чай, кофе, крупы, молоко, сливки, сыр, изюм, соки, вода, соль, сахар, мука, зерно, семена, солод;
- закваски, стартовые культуры, культуры для ферментации (для творога, сыра, йогурта, кефира);
- удобрения: сульфат аммония, аммиачная селитра, карбамид;
- пищевые волокна для выпечки, заменители молока.

"maybe" ставь ТОЛЬКО если лот про пищевой ингредиент, которого нет в списке профиля, но он может быть связан (лимонная кислота, пектин, крахмал, желатин, какао). В reason назови, что это за ингредиент.

Ответь ТОЛЬКО JSON-массивом без пояснений и без markdown:
[{"id": 123, "verdict": "yes|maybe|no", "reason": "очень коротко, до 12 слов"}]
Для verdict "no" reason можно не писать."""


def yandex_gpt_filter(lots):
    if not yandex_client or not lots:
        return [], set(), False

    system = YANDEX_SYSTEM
    if NOT_SUITABLE:
        system += "\nЯвно НЕ подходит компании: " + "; ".join(NOT_SUITABLE) + "."

    out = []
    processed = set()
    ai_ok = True

    for i in range(0, len(lots), 15):
        batch = lots[i:i + 15]
        payload = "\n".join(
            f'{l["id"]} | {l["title"][:200]} | заказчик: {l["customer"][:80]} | '
            f'процедура: {l["procedure"][:60]} | отрасль: {l.get("industry", "")[:80]} | сработало: {l.get("hint", "")[:100]}'
            for l in batch
        )

        try:
            response = yandex_client.responses.create(
                model=f"gpt://{YANDEX_FOLDER_ID}/{YANDEX_MODEL}",
                temperature=0.1,
                instructions=system,
                input=f"Список лотов для проверки:\n{payload}",
                max_output_tokens=2000,
            )
            text = response.output_text
            text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
            parsed = json.loads(text)
        except Exception as ex:
            log.warning("ошибка ИИ-проверки (YandexGPT): %s", ex)
            ai_ok = False
            continue

        by_id = {l["id"]: l for l in batch}
        for d in parsed:
            try:
                lid = int(d.get("id", -1))
            except Exception:
                continue
            processed.add(lid)
            lot = by_id.get(lid)
            if lot and d.get("verdict") in ("yes", "maybe"):
                out.append((lot, d["verdict"], d.get("reason", "")))
    return out, processed, ai_ok


def tg_send(text):
    for chat in CHAT_IDS:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": chat, "text": text, "parse_mode": "HTML",
                      "disable_web_page_preview": True},
                timeout=20,
            )
            if not r.ok:
                log.warning("telegram: %s %s", r.status_code, r.text[:200])
        except Exception as ex:
            log.warning("telegram error: %s", ex)


def fmt(lot, icon, note):
    esc = html.escape
    title = lot["title"] if len(lot["title"]) < 400 else lot["title"][:400] + "…"
    return (f"{icon} <b>{esc(title)}</b>\n"
            f"Заказчик: {esc(lot['customer'])}\n"
            f"Отрасль: {esc(lot.get('industry', 'не указана'))}\n"
            f"Процедура: {esc(lot['procedure'])} · {esc(lot['status'])}\n"
            f"Сумма: {esc(lot['price'])} · предложения до {esc(lot['deadline'])}\n"
            f"№ {esc(lot['number'])}\n"
            f"{esc(note)}\n"
            f"{lot['url']}")


def process(lots):
    sent = 0
    rest = []
    for lot in lots:
        if lot.get("dead"):
            continue
        level, found = match(lot["title"] + " " + lot["customer"])
        src = "в названии"
        if level != "strong":
            page_text = fetch_lot_text(lot)
            time.sleep(1)
            lvl2, found2 = match(page_text) if page_text else (None, [])
            if lvl2 == "strong" or (lvl2 and not level):
                level, found, src = lvl2, found2, "на странице лота"

        hint = "; ".join(found)
        if level == "strong":
            tg_send(fmt(lot, "🟢", f"Найдено {src} → {hint}"))
            sent += 1
        elif level == "weak":
            lot["hint"] = hint
            rest.append(lot)
        else:
            lot["hint"] = ""
            rest.append(lot)

    ai_results, processed, ai_ok = yandex_gpt_filter(rest)
    for lot, verdict, reason in ai_results:
        icon = "🤖🟢" if verdict == "yes" else "🤖🟡"
        tg_send(fmt(lot, icon, f"ИИ: {reason}"))
        sent += 1

    if not ai_ok:
        for lot in rest:
            if lot.get("hint") and lot["id"] not in processed:
                tg_send(fmt(lot, "🟡", f"Возможно → {lot['hint']}"))
                sent += 1
    return sent


def db():
    con = sqlite3.connect(DB_PATH)
    con.execute("CREATE TABLE IF NOT EXISTS seen (id INTEGER PRIMARY KEY)")
    return con


def fetch_all_pages():
    all_lots = []
    for page in range(1, 11):
        params = {"page": page} if page > 1 else None
        html_text = http_get(LIST_URL, params=params)
        lots = parse_list(html_text)
        if not lots:
            break
        all_lots += lots
        log.info("страница %d: %d лотов", page, len(lots))
    return all_lots


def fetch_new(con, first_run):
    new = []
    for page in range(1, 11):
        params = {"page": page} if page > 1 else None
        html_text = http_get(LIST_URL, params=params)
        lots = parse_list(html_text)
        if not lots and page == 1 and looks_like_login(html_text):
            log.warning("получили страницу входа — перепрогреваем сессию")
            warmup()
            html_text = http_get(LIST_URL)
            lots = parse_list(html_text)
        if not lots:
            if page == 1:
                raise RuntimeError("тендеры не найдены (сайт не пускает)")
            break

        seen_ids = {r[0] for r in con.execute(
            f"SELECT id FROM seen WHERE id IN ({','.join('?' * len(lots))})",
            [l["id"] for l in lots])}
        fresh_ids = [l["id"] for l in lots if l["id"] not in seen_ids]

        if not fresh_ids:
            break

        for lot in lots:
            if lot["id"] not in seen_ids and not is_wrong_industry(lot.get("industry", "")):
                new.append(lot)

    return new


def get_minsk_now():
    utc_ts = time.time()
    minsk_ts = utc_ts + HEARTBEAT_TZ_OFFSET * 3600
    t = time.gmtime(minsk_ts)
    return t.tm_hour, t.tm_min


def send_heartbeat():
    global stats_checks, stats_new, stats_matched, stats_errors, stats_zero_pages, stats_max_new_per_check

    ai_status = "✅ Работает" if yandex_client else "⚠️ Отключён"
    now_str = time.strftime("%d.%m.%Y %H:%M", time.localtime())

    health = "🟢"
    health_notes = []
    if stats_checks == 0:
        health = "🔴"
        health_notes.append("бот не сделал ни одной проверки за сутки")
    elif stats_checks < 50:
        health = "🟡"
        health_notes.append(f"мало проверок ({stats_checks} вместо ~72)")
    if stats_errors > 5:
        health = "🟡"
        health_notes.append(f"много ошибок ({stats_errors})")
    if stats_zero_pages > 3:
        health = "🟡"
        health_notes.append(f"сайт {stats_zero_pages} раз вернул 0 лотов — возможно, вёрстка изменилась")

    msg = (
        f"{health} <b>Статус бота</b> ({now_str})\n"
        f"🔄 Проверок за сутки: {stats_checks} (норма ~72)\n"
        f"🆕 Новых лотов: {stats_new}\n"
        f"📈 Максимум новых за одну проверку: {stats_max_new_per_check}\n"
        f"🎯 Подходящих: {stats_matched}\n"
        f"❌ Ошибок: {stats_errors}\n"
        f"⚠️ Пустых страниц: {stats_zero_pages}\n"
        f"🤖 ИИ: {ai_status}\n"
    )
    if health_notes:
        msg += "\n<i>⚠️ " + "; ".join(health_notes) + "</i>\n"
    msg += "\n<i>Если это сообщение не приходит — бот сломался</i>"

    tg_send(msg)

    stats_checks = 0
    stats_new = 0
    stats_matched = 0
    stats_errors = 0
    stats_zero_pages = 0
    stats_max_new_per_check = 0

    log.info("heartbeat отправлен")


def run_check_all():
    log.info("=== CHECK_ALL: прогоняю все текущие лоты ===")
    tg_send("🔍 <b>CHECK_ALL</b>: прогоняю все текущие лоты через словарь + ИИ...")

    lots = fetch_all_pages()
    if not lots:
        tg_send("❌ CHECK_ALL: тендеры не найдены")
        return

    log.info("CHECK_ALL: всего %d лотов", len(lots))

    con = db()
    con.executemany("INSERT OR IGNORE INTO seen VALUES (?)", [(l["id"],) for l in lots])
    con.commit()

    n = process(lots)

    tg_send(
        f"🔍 <b>CHECK_ALL завершён</b>\n"
        f"Проверено: {len(lots)} лотов\n"
        f"Подходящих найдено: {n}\n"
        f"{'Если n=0 — среди текущих лотов нет тендеров под ваш профиль' if n == 0 else 'Смотрите сообщения выше 👆'}"
    )
    log.info("=== CHECK_ALL: завершено ===")


def run_force_test():
    log.info("=== FORCE_TEST ===")
    tg_send("🧪 Запуск end-to-end теста...")
    html_text = http_get(LIST_URL)
    lots = parse_list(html_text)
    if not lots:
        tg_send("❌ FORCE_TEST: тендеры не найдены")
        return
    n = process(lots)
    tg_send(f"🧪 FORCE_TEST: проверено {len(lots)}, подошло {n}")


def main():
    global stats_checks, stats_new, stats_matched, stats_errors, stats_zero_pages, stats_max_new_per_check

    if not TG_TOKEN or not CHAT_IDS:
        sys.exit("Заполните TELEGRAM_TOKEN и TELEGRAM_CHAT_IDS в переменных окружения")

    warmup()

    if CHECK_ALL:
        run_check_all()
        return

    if FORCE_TEST:
        run_force_test()
        return

    con = db()
    first_run = con.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 0
    fails = 0

    if yandex_client:
        tg_send("✅ Бот запущен и следит за goszakupki.by (с ИИ YandexGPT 5.1, охват 200 лотов)")
    else:
        tg_send("✅ Бот запущен и следит за goszakupki.by (без ИИ, охват 200 лотов)")

    last_heartbeat_day = None

    while True:
        try:
            new = fetch_new(con, first_run)
            stats_checks += 1

            # Обновляем максимум новых за одну проверку
            if len(new) > stats_max_new_per_check:
                stats_max_new_per_check = len(new)

            if first_run:
                log.info("первый запуск: запоминаю %d текущих лотов без отправки", len(new))
            else:
                log.info("новых лотов: %d", len(new))
                stats_new += len(new)
                n = process(new)
                stats_matched += n
                log.info("отправлено: %d", n)

            con.executemany("INSERT OR IGNORE INTO seen VALUES (?)", [(l["id"],) for l in new])
            con.commit()
            first_run = False
            fails = 0
        except Exception as ex:
            fails += 1
            stats_errors += 1
            log.error("ошибка цикла (%d подряд): %s", fails, ex)
            if fails >= 2:
                warmup()
            if fails == 5:
                tg_send(f"⚠️ Бот 5 раз подряд не смог получить данные: {ex}")

        if not first_run:
            try:
                test_html = http_get(LIST_URL)
                test_lots = parse_list(test_html)
                if not test_lots:
                    stats_zero_pages += 1
                    log.warning("сайт вернул 0 лотов (пустая страница #%d)", stats_zero_pages)
                    warmup()
                    retry_html = http_get(LIST_URL)
                    retry_lots = parse_list(retry_html)
                    if retry_lots:
                        log.info("повторный запрос после warmup дал %d лотов", len(retry_lots))
                        stats_zero_pages = 0
                else:
                    stats_zero_pages = 0
            except Exception as ex:
                log.warning("проверка пустых страниц не удалась: %s", ex)

        hour, minute = get_minsk_now()
        today_key = time.strftime("%Y-%m-%d", time.gmtime(time.time() + HEARTBEAT_TZ_OFFSET * 3600))

        if today_key != last_heartbeat_day and hour >= HEARTBEAT_HOUR:
            try:
                send_heartbeat()
                last_heartbeat_day = today_key
            except Exception as ex:
                log.warning("не удалось отправить heartbeat: %s", ex)

        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
