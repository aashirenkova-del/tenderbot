"""
Бот для отслеживания тендеров goszakupki.by (YandexGPT + словарь)
Версия 5 — устойчивый парсер + прогрев сессии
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
YANDEX_MODEL = os.environ.get("YANDEX_MODEL", "yandexgpt-lite")
TEST_MODE = os.environ.get("TEST_MODE", "").strip() == "1"

BASE = "https://goszakupki.by"
LIST_URL = BASE + "/tenders/posted"
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.db")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("tenderbot")

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
})
if BY_PROXY:
    session.proxies = {"http": BY_PROXY, "https": BY_PROXY}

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
    """Получаем куки через главную страницу, чтобы сайт не редиректил на вход."""
    try:
        session.get(BASE + "/", timeout=30, verify=False)
        time.sleep(2)
    except Exception as ex:
        log.warning("прогрев не удался: %s", ex)


def parse_list(html_text):
    """
    Ищем ВСЕ ссылки на тендеры где угодно в HTML и для каждой
    извлекаем контекст из ближайшей строки таблицы.
    """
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

        # Поднимаемся к строке <tr>
        tr = a.find_parent("tr")
        number = ""
        customer = ""
        procedure = ""
        status = ""
        deadline = ""
        price = ""

        if tr:
            tds = tr.find_all(["td", "th"])
            if tds:
                # Номер закупки (auc...) — ищем в любой ячейке
                for td in tds:
                    mt = re.search(r"auc\d+", td.get_text(" ", strip=True))
                    if mt:
                        number = mt.group(0)
                        break

                # Организация — ячейка со ссылкой: текст ДО ссылки
                cell_with_link = a.find_parent(["td", "th"])
                if cell_with_link:
                    clone = BeautifulSoup(str(cell_with_link), "html.parser")
                    for x in clone.find_all("a"):
                        x.decompose()
                    org = clone.get_text(" ", strip=True)
                    # Убираем "в ГИАС: ..." и "в ИС «Тендеры»: ..."
                    org = re.sub(r"в\s+(ГИАС|ИС)\s*[«Тендеры\s:]*\d+", "", org).strip()
                    # Организация обычно в кавычках или перед названием
                    customer = org[:200]

                # Остальные ячейки по порядку после ячейки с ссылкой
                other_cells = [td.get_text(" ", strip=True) for td in tds if td is not cell_with_link]
                # Процедура — первая оставшаяся, похожая на вид процедуры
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
                    elif "byn" in low or re.search(r"\d[\d\s.,]*byn", low):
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


def diagnose(html_text):
    """Если тендеров нет — отправляем диагностику."""
    soup = BeautifulSoup(html_text, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else "?"
    n_links = len(soup.find_all("a", href=LINK_RE))
    n_tables = len(soup.find_all("table"))
    return (f"🔎 Диагностика\n"
            f"Заголовок страницы: {title}\n"
            f"Размер HTML: {len(html_text)}\n"
            f"Ссылок на тендеры: {n_links}\n"
            f"Таблиц: {n_tables}\n"
            f"Есть 'Вход': {'ДА' if 'Вход' in html_text else 'НЕТ'}\n"
            f"Есть 'auc': {'ДА' if 'auc' in html_text else 'НЕТ'}\n\n"
            f"Первые 800 символов:\n{html.escape(html_text[:800])}")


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
    if not YANDEX_API_KEY or not YANDEX_FOLDER_ID or not lots:
        return []

    system = YANDEX_SYSTEM
    if NOT_SUITABLE:
        system += "\nЯвно НЕ подходит компании: " + "; ".join(NOT_SUITABLE) + "."

    out = []
    for i in range(0, len(lots), 15):
        batch = lots[i:i + 15]
        payload = "\n".join(
            f'{l["id"]} | {l["title"][:200]} | заказчик: {l["customer"][:80]} | '
            f'процедура: {l["procedure"][:60]} | сработало: {l.get("hint", "")[:100]}'
            for l in batch
        )
        url = "https://llm.api.cloud.yandex.net/llm/v1alpha/invoke"
        headers = {"Authorization": f"Api-Key {YANDEX_API_KEY}", "Content-Type": "application/json"}
        data = {
            "modelUri": f"gpt://{YANDEX_FOLDER_ID}/{YANDEX_MODEL}/latest",
            "completionOptions": {"stream": False, "temperature": 0.1, "maxTokens": "2000"},
            "messages": [
                {"role": "system", "text": system},
                {"role": "user", "text": f"Список лотов для проверки:\n{payload}"},
            ],
        }
        try:
            resp = requests.post(url, json=data, headers=headers, timeout=30)
            resp.raise_for_status()
            text = resp.json()["result"]["alternatives"][0]["message"]["text"]
            text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
            parsed = json.loads(text)
        except Exception as ex:
            log.warning("ошибка ИИ-проверки (YandexGPT): %s", ex)
            continue

        by_id = {l["id"]: l for l in batch}
        for d in parsed:
            lot = by_id.get(int(d.get("id", -1)))
            if lot and d.get("verdict") in ("yes", "maybe"):
                out.append((lot, d["verdict"], d.get("reason", "")))
    return out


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

    for lot, verdict, reason in yandex_gpt_filter(rest):
        icon = "🤖🟢" if verdict == "yes" else "🤖🟡"
        tg_send(fmt(lot, icon, f"ИИ: {reason}"))
        sent += 1
    return sent


def db():
    con = sqlite3.connect(DB_PATH)
    con.execute("CREATE TABLE IF NOT EXISTS seen (id INTEGER PRIMARY KEY)")
    return con


def fetch_new(con, first_run):
    new = []
    for page in range(1, 4):
        html_text = http_get(LIST_URL, params={"page": page} if page > 1 else None)
        lots = parse_list(html_text)
        if not lots:
            if page == 1:
                raise RuntimeError("тендеры не найдены:\n" + diagnose(html_text))
            break
        seen_ids = {r[0] for r in con.execute(
            f"SELECT id FROM seen WHERE id IN ({','.join('?' * len(lots))})",
            [l["id"] for l in lots])}
        fresh = [l for l in lots if l["id"] not in seen_ids]
        new += fresh
        if len(fresh) < len(lots) or first_run:
            break
    return new


def main():
    if not TG_TOKEN or not CHAT_IDS:
        sys.exit("Заполните TELEGRAM_TOKEN и TELEGRAM_CHAT_IDS в переменных окружения")
    if not YANDEX_API_KEY or not YANDEX_FOLDER_ID:
        sys.exit("Заполните YANDEX_API_KEY и YANDEX_FOLDER_ID в переменных окружения")

    warmup()

    if TEST_MODE:
        html_text = http_get(LIST_URL)
        lots = parse_list(html_text)
        if not lots:
            tg_send(f"❌ Тендеры не найдены!\n{diagnose(html_text)}")
            return
        log.info("получено лотов: %d", len(lots))
        n = process(lots)
        tg_send(f"Тест завершён: из {len(lots)} последних лотов подошло {n}.")
        return

    con = db()
    first_run = con.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 0
    fails = 0
    last_diag = 0.0
    tg_send("✅ Бот запущен и следит за goszakupki.by (с ИИ YandexGPT)")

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
            if fails == 1 and time.time() - last_diag > 3600:
                last_diag = time.time()
                try:
                    warmup()
                    page = http_get(LIST_URL, tries=1)
                    lots = parse_list(page)
                    tg_send(f"⚠️ Ошибка: {ex}\n\nПовторная проверка: найдено {len(lots)} лотов\n"
                            f"{diagnose(page)}")
                except Exception as ex2:
                    tg_send(f"⚠️ Ошибка: {ex} (диагностика тоже упала: {ex2})")
            if fails == 5:
                tg_send(f"⚠️ Бот 5 раз подряд не смог получить данные: {ex}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
