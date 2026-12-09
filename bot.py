"""
Бот для отслеживания тендеров goszakupki.by (YandexGPT 5.1 + словарь)
Финальная версия — с режимом FORCE_TEST для end-to-end проверки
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

BASE = "https://goszakupki.by"
LIST_URL = BASE + "/tenders/posted"
DATA_DIR = os.environ.get("DATA_DIR", os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(DATA_DIR, "seen.db")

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

# Создаём OpenAI-клиент для YandexGPT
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
    """Получаем куки на главной, иначе /tenders/posted редиректит на страницу входа."""
    try:
        session.get(BASE + "/", timeout=30, verify=False)
        time.sleep(2)
        log.info("сессия прогрета")
    except Exception as ex:
        log.warning("прогрев не удался: %s", ex)


def looks_like_login(html_text):
    return ("Вход" in html_text and "auc" not in html_text) or "/site/login" in html_text


def parse_list(html_text):
    """Парсер через BeautifulSoup — ищет все ссылки на тендеры."""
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
        number = customer = procedure = status = deadline = price = ""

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
            "dead": any(s in status.lower() for s in DEAD_STATUSES),
        })

    return out


def fetch_lot_text(lot):
    """Дополнительный текст со страницы лота."""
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
Профиль компании (подходит всё из этого списка):
- пищевые добавки, в том числе комплексные;
- красители (кармин, аннатто, куркумин, каротин и др.) и колеры (сахарный колер, карамельный краситель);
- ароматизаторы;
- экстракты;
- эмульгаторы: все Е471, Е472 (a-f), Е481 и аналогичные;
- лизоцим, низин;
- ферменты (химозин, липаза, лактаза и др.) и технологические вспомогательные средства для молочной отрасли.

НЕ подходят: транспорт, стройка, ремонт, уборка, оргтехника, запчасти, одежда, мебель, бумага.
Если лот про другое пищевое сырьё (сахар, мука, соль, специи, подсластители, витамины, кормовые добавки), ставь "maybe" и в reason назови, что это за ингредиент.

Ответь ТОЛЬКО JSON-массивом без пояснений и без markdown:
[{"id": 123, "verdict": "yes|maybe|no", "reason": "очень коротко, до 12 слов"}]
Для verdict "no" reason можно не писать."""


def yandex_gpt_filter(lots):
    """Возвращает (подходящие_лоты, id_обработанных_ИИ, ai_ok)."""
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
            f'процедура: {l["procedure"][:60]} | сработало: {l.get("hint", "")[:100]}'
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
            f"Процедура: {esc(lot['procedure'])} · {esc(lot['status'])}\n"
            f"Сумма: {esc(lot['price'])} · предложения до {esc(lot['deadline'])}\n"
            f"№ {esc(lot['number'])}\n"
            f"{esc(note)}\n"
            f"{lot['url']}")


def process(lots):
    """Прогоняет лоты через словарь + ИИ, возвращает количество отправленных."""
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

    # Fallback: если ИИ упал — не теряем слабые совпадения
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


def fetch_new(con, first_run):
    new = []
    for page in range(1, 4):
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
        fresh = [l for l in lots if l["id"] not in seen_ids]
        new += fresh
        if len(fresh) < len(lots) or first_run:
            break
    return new


def run_force_test():
    """End-to-end тест: прогоняет текущие 20 лотов через весь конвейер."""
    log.info("=== FORCE_TEST: начинаю end-to-end проверку ===")
    tg_send("🧪 Запуск end-to-end теста...")

    html_text = http_get(LIST_URL)
    lots = parse_list(html_text)

    if not lots:
        tg_send("❌ FORCE_TEST: тендеры не найдены на сайте")
        return

    log.info("FORCE_TEST: получено %d лотов", len(lots))
    tg_send(f"📊 Получено {len(lots)} лотов, прогоняю через словарь + ИИ...")

    n = process(lots)

    ai_status = "✅ ИИ работает" if yandex_client else "⚠️ ИИ не инициализирован"
    tg_send(
        f"🧪 <b>FORCE_TEST завершён</b>\n"
        f"Проверено лотов: {len(lots)}\n"
        f"Подходящих найдено: {n}\n"
        f"Статус ИИ: {ai_status}\n"
        f"Если n=0 — это нормально (среди случайных 20 лотов может не быть пищевых добавок)"
    )
    log.info("=== FORCE_TEST: завершено, отправлено %d ===", n)


def main():
    if not TG_TOKEN or not CHAT_IDS:
        sys.exit("Заполните TELEGRAM_TOKEN и TELEGRAM_CHAT_IDS в переменных окружения")

    warmup()

    # End-to-end тест, если включён FORCE_TEST=1
    if FORCE_TEST:
        run_force_test()
        return

    con = db()
    first_run = con.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 0
    fails = 0

    if yandex_client:
        tg_send("✅ Бот запущен и следит за goszakupki.by (с ИИ YandexGPT 5.1)")
    else:
        tg_send("✅ Бот запущен и следит за goszakupki.by (без ИИ)")

    while True:
        try:
            new = fetch_new(con, first_run)
            if first_run:
                log.info("первый запуск: запоминаю %d текущих лотов без отправки", len(new))
            else:
                log.info("новых лотов: %d", len(new))
                n = process(new)
                log.info("отправлено: %d", n)
            con.executemany("INSERT OR IGNORE INTO seen VALUES (?)", [(l["id"],) for l in new])
            con.commit()
            first_run = False
            fails = 0
        except Exception as ex:
            fails += 1
            log.error("ошибка цикла (%d подряд): %s", fails, ex)
            if fails >= 2:
                warmup()
            if fails == 5:
                tg_send(f"⚠️ Бот 5 раз подряд не смог получить данные: {ex}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
