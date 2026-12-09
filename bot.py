"""
Бот для отслеживания тендеров goszakupki.by (YandexGPT + словарь)
Версия 2 — универсальный парсер таблицы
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
})
if BY_PROXY:
    session.proxies = {"http": BY_PROXY, "https": BY_PROXY}

# Статусы, при которых тендер уже мёртвый — не присылаем
DEAD_STATUSES = ["заверш", "отмен", "несостояв", "определение победителя", "подписание договора"]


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


def parse_list(html_text):
    """
    Универсальный парсер: ищем любую таблицу, где есть ссылки вида /.../view/число.
    Возвращает список лотов или None, если таблиц нет.
    """
    soup = BeautifulSoup(html_text, "html.parser")

    # Ищем все таблицы, считаем в каждой количество ссылок на тендеры
    best_table = None
    best_count = 0
    for table in soup.find_all("table"):
        links = table.find_all("a", href=re.compile(r"/view/\d+"))
        if len(links) > best_count:
            best_count = len(links)
            best_table = table

    if best_table is None or best_count == 0:
        # Диагностика: отправим в Telegram фрагмент HTML для анализа
        return None, html_text[:3000]

    out = []
    for tr in best_table.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 4:
            continue

        # Ищем ссылку на тендер в любой ячейке
        link = None
        for td in tds:
            a = td.find("a", href=re.compile(r"/view/\d+"))
            if a:
                link = a
                break
        if not link:
            continue

        href = link.get("href", "")
        m = re.search(r"/view/(\d+)", href)
        if not m:
            continue

        tender_id = int(m.group(1))

        # Извлекаем текст из ячеек
        def cell_text(idx):
            if idx < len(tds):
                return tds[idx].get_text(" ", strip=True)
            return ""

        # Номер закупки — первая ячейка
        number = cell_text(0)

        # Заголовок — текст ссылки
        title = link.get_text(" ", strip=True)

        # Заказчик — текст второй ячейки БЕЗ ссылки
        customer_td = tds[1] if len(tds) > 1 else tds[0]
        clone = BeautifulSoup(str(customer_td), "html.parser")
        for a_tag in clone.find_all("a"):
            a_tag.decompose()
        customer = clone.get_text(" ", strip=True)

        # Вид процедуры, статус, дата, цена — по порядку
        # Структура может быть разной, берём по содержимому
        all_texts = [td.get_text(" ", strip=True) for td in tds]

        procedure = ""
        status = ""
        deadline = ""
        price = ""

        for txt in all_texts:
            if re.match(r"^\d{2}\.\d{2}\.\d{4}$", txt):
                deadline = txt
            elif re.search(r"\d", txt) and ("byn" in txt.lower() or "BYN" in txt or re.match(r"^[\d\s.,]+$", txt.replace(" ", ""))):
                price = txt
            elif txt in ["Подача предложений", "Подача документов/сведений", "Рассмотрение предложений",
                         "Проводятся торги", "Ожидание торгов", "Определение победителя",
                         "Подписание договора", "Завершен", "Отменен", "Признан несостоявшимся",
                         "Предварительный отбор", "Утверждение конкурсных документов",
                         "Различен по лотам", "Приостановлен", "Выбран продавец (поставщик)",
                         "Рассмотрение документов/сведений", "Завершен без выбора"]:
                status = txt

        # Вид процедуры — то, что не попало в другие категории
        known_kinds = ["Электронный аукцион", "Запрос ценовых предложений", "Открытый конкурс",
                       "Двухэтапный конкурс", "Заявка о ценах", "Заявка (запрос) о предоставлении сведений",
                       "Конкурс с ограниченным участием", "Закупка из одного источника",
                       "Иной вид процедуры"]
        for txt in all_texts:
            for kind in known_kinds:
                if kind in txt:
                    procedure = txt
                    break

        # Если не нашли статус/цену/дату по точному совпадению — берём по позициям
        # Обычно: [номер, организация+название, процедура, статус, дата, цена]
        if not procedure and len(tds) >= 3:
            procedure = cell_text(2)
        if not status and len(tds) >= 4:
            status = cell_text(3)
        if not deadline and len(tds) >= 5:
            deadline = cell_text(4)
        if not price and len(tds) >= 6:
            price = cell_text(5)

        out.append({
            "id": tender_id,
            "title": title,
            "url": BASE + href,
            "customer": customer,
            "number": number,
            "procedure": procedure,
            "status": status,
            "deadline": deadline,
            "price": price,
            "dead": any(s in status.lower() for s in DEAD_STATUSES),
        })

    return out, None


def fetch_lot_text(lot):
    """Дополнительный текст со страницы лота (для поиска по позициям)."""
    try:
        soup = BeautifulSoup(http_get(lot["url"], tries=2), "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        return soup.get_text(" ", strip=True)[:4000]
    except Exception as ex:
        log.warning("не открылась страница лота %s: %s", lot["id"], ex)
        return ""


# ---------- словарь ----------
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


# ---------- YandexGPT ----------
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


# ---------- Telegram ----------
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


# ---------- конвейер ----------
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
        lots, diag = parse_list(html_text)
        if lots is None:
            if page == 1:
                raise RuntimeError(f"таблица не найдена. Диагностика:\n{diag}")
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

    if TEST_MODE:
        html_text = http_get(LIST_URL)
        lots, diag = parse_list(html_text)
        if lots is None:
            tg_send(f"❌ Таблица не найдена!\nРазмер HTML: {len(html_text)}\n"
                    f"Первые 2000 символов:\n{html.escape(html_text[:2000])}")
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
                    page = http_get(LIST_URL, tries=1)
                    tg_send(f"⚠️ Ошибка: {ex}\nРазмер HTML: {len(page)}\n"
                            f"Первые 1000 символов:\n{html.escape(page[:1000])}")
                except Exception as ex2:
                    tg_send(f"⚠️ Ошибка: {ex} (диагностика тоже упала: {ex2})")
            if fails == 5:
                tg_send(f"⚠️ Бот 5 раз подряд не смог получить данные: {ex}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
