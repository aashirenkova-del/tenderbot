"""
Бот для отслеживания тендеров icetrade.by (с обходом защиты и YandexGPT)
"""
import html
import json
import logging
import os
import re
import ssl
import sqlite3
import sys
import time
import urllib3

import cloudscraper
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from keywords import CUSTOMER_HINTS, NOT_SUITABLE, STRONG, WEAK
from requests.adapters import HTTPAdapter
from urllib3.poolmanager import PoolManager

# Отключаем предупреждения SSL
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

load_dotenv()

TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_IDS = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_IDS", "").split(",") if c.strip()]
YANDEX_API_KEY = os.environ.get("YANDEX_API_KEY", "").strip()
YANDEX_FOLDER_ID = os.environ.get("YANDEX_FOLDER_ID", "").strip()
BY_PROXY = os.environ.get("BY_PROXY", "").strip()
INTERVAL = int(os.environ.get("CHECK_INTERVAL_MIN", "20")) * 60
YANDEX_MODEL = os.environ.get("YANDEX_MODEL", "yandexgpt-lite")

BASE = "https://goszakupki.by"
INDUSTRY_RE = re.compile(r"пищев\w*\s+добавк|ингредиент")
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.db")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("tenderbot")

# --- Костыль для обхода ошибки "Cannot set verify_mode to CERT_NONE when check_hostname is enabled" ---
class NoVerifyAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        kwargs['ssl_context'] = ctx
        return super().init_poolmanager(*args, **kwargs)

# Создаём scraper, который обходит защиту сайта
scraper = cloudscraper.create_scraper(
    browser={'browser': 'chrome', 'platform': 'windows', 'mobile': False}
)
scraper.mount('https://', NoVerifyAdapter())
scraper.mount('http://', NoVerifyAdapter())
scraper.verify = False

if BY_PROXY:
    scraper.proxies = {"http": BY_PROXY, "https": BY_PROXY}


def list_params(page=1):
    p = [
        ("search_text", ""), ("search", "Найти"),
        ("zakup_type[1]", "1"), ("zakup_type[2]", "1"),
        ("auc_num", ""), ("okrb", ""), ("company_title", ""), ("establishment", "0"),
        ("period", ""), ("created_from", ""), ("created_to", ""),
        ("request_end_from", ""), ("request_end_to", ""),
    ]
    for t in ["Trade", "eTrade", "Request", "singleSource", "Auction", "Other",
              "contractingTrades", "socialOrder", "negotiations", "Limited",
              "twoStageFirst", "twoStageSecond", "Marketing", "MarketingForPrice"]:
        p.append((f"t[{t}]", "1"))
    for r in [1, 2, 7, 3, 4, 6, 5]:
        p.append((f"r[{r}]", str(r)))
    p += [("sort", "num:desc"), ("onPage", "100")]
    if page > 1:
        p.append(("p", str(page)))
    return p


def http_get(url, params=None, tries=3):
    last = None
    for i in range(tries):
        try:
            r = scraper.get(url, params=params, timeout=40)
            r.raise_for_status()
            return r.text
        except Exception as ex:
            last = ex
            time.sleep(5 * (i + 1))
    raise last


def parse_list(html_text):
    soup = BeautifulSoup(html_text, "html.parser")
    table = soup.find("table", id="auctions-list")
    out = []
    if not table:
        diagnostic = (
            f"⚠️ ТАБЛИЦА НЕ НАЙДЕНА!\n\n"
            f"Размер HTML: {len(html_text)} символов\n\n"
            f"Первые 1500 символов ответа сайта:\n"
            f"<code>{html.escape(html_text[:1500])}</code>"
        )
        tg_send(diagnostic)
        log.error("Таблица не найдена. Размер HTML: %d", len(html_text))
        return out

    for tr in table.find_all("tr"):
        rel = tr.get("rel")
        tds = tr.find_all("td")
        if not rel or len(tds) < 6:
            continue
        a = tds[0].find("a")
        out.append({
            "id": int(rel),
            "title": tds[0].get_text(" ", strip=True),
            "url": a["href"] if a and a.get("href") else f"{BASE}/tenders/all/view/{rel}",
            "customer": tds[1].get_text(" ", strip=True),
            "number": tds[3].get_text(" ", strip=True),
            "price": tds[4].get_text(" ", strip=True),
            "deadline": tds[5].get_text(" ", strip=True),
        })
    return out


def parse_lot(soup):
    for tag in soup(["script", "style"]):
        tag.decompose()
    fields = {}
    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"], recursive=False)]
        if len(cells) == 2 and cells[0] and cells[1]:
            fields.setdefault(cells[0], cells[1])

    def get(prefix):
        return next((v for k, v in fields.items() if prefix in k), "")

    positions = []
    for table in soup.find_all("table", id="lots_list"):
        for tr in table.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"], recursive=False)]
            if len(cells) >= 3 and cells[0].isdigit():
                positions.append(f"{cells[1]} ({cells[2]})")

    d = {
        "procedure": get("Название процедуры"),
        "industry": get("Отрасль"),
        "okrb": get("ОКРБ"),
        "positions": positions,
    }
    d["text"] = " ".join([d["procedure"], d["industry"]] + positions)
    return d


def fetch_lot_details(lot):
    empty = {"procedure": "", "industry": "", "okrb": "", "positions": [], "text": ""}
    try:
        return parse_lot(BeautifulSoup(http_get(lot["url"], tries=2), "html.parser"))
    except Exception as ex:
        log.warning("не открылась страница лота %s: %s", lot["id"], ex)
        return empty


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

НЕ подходят: транспорт, стройка, ремонт, уборка, оргтехника, запчасти.
Если лот про другое пищевое сырьё (сахар, мука, соль, специи, подсластители, витамины), ставь "maybe" и в reason назови, что это за ингредиент.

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
            f'отрасль: {l.get("details", {}).get("industry", "")[:100]} | '
            f'позиции: {"; ".join(l.get("details", {}).get("positions", []))[:300]} | '
            f'сработало: {l.get("hint", "")[:100]}'
            for l in batch
        )

        url = "https://llm.api.cloud.yandex.net/llm/v1alpha/invoke"
        headers = {
            "Authorization": f"Api-Key {YANDEX_API_KEY}",
            "Content-Type": "application/json",
        }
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
            result = resp.json()
            text = result["result"]["alternatives"][0]["message"]["text"]
            text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
            data_json = json.loads(text)
        except Exception as ex:
            log.warning("ошибка ИИ-проверки (YandexGPT): %s", ex)
            continue

        by_id = {l["id"]: l for l in batch}
        for d in data_json:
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
    d = lot.get("details", {})
    parts = [
        f"{icon} <b>{esc(title)}</b>",
        f"Заказчик: {esc(lot['customer'])}",
        f"Сумма: {esc(lot['price'])} · предложения до {esc(lot['deadline'])}",
        f"№ {esc(lot['number'])}",
    ]
    if d.get("industry"):
        parts.append(f"Отрасль: {esc(d['industry'])}")
    if d.get("positions"):
        parts.append(f"Позиции: {esc('; '.join(d['positions'])[:500])}")
    parts.append(esc(note))
    parts.append(lot["url"])
    return "\n".join(parts)


def process(lots):
    sent = 0
    rest = []
    for lot in lots:
        d = fetch_lot_details(lot)
        time.sleep(1)
        lot["details"] = d
        level, found = match(lot["title"])
        src = "в названии"
        if level != "strong":
            lvl2, found2 = match(d["text"]) if d["text"] else (None, [])
            if lvl2 == "strong" or (lvl2 and not level):
                level, found, src = lvl2, found2, "на странице лота"

        hint = "; ".join(found)
        if not level and INDUSTRY_RE.search(norm(d["industry"])):
            hint = f"отрасль на сайте: {d['industry']}"
            level = "weak"

        if level == "strong":
            tg_send(fmt(lot, "🟢", f"Найдено {src} → " + hint))
            sent += 1
        elif level == "weak" and not YANDEX_API_KEY:
            tg_send(fmt(lot, "🟡", f"Возможно, {src} → " + hint))
            sent += 1
        else:
            lot["hint"] = hint if level else ""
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
    for page in range(1, 6):
        lots = parse_list(http_get(f"{BASE}/search/auctions", params=list_params(page)))
        if not lots:
            if page == 1:
                raise RuntimeError("таблица лотов не найдена (сайт изменился или не пускает)")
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

    # ТЕСТОВЫЙ РЕЖИМ: проверяем все текущие лоты прямо сейчас
    if True:  # ВАЖНО: после теста поменяйте обратно на if "--test" in sys.argv:
        lots = parse_list(http_get(f"{BASE}/search/auctions", params=list_params(1)))
        log.info("получено лотов: %d", len(lots))
        n = process(lots)
        tg_send(f"Тест завершён: из {len(lots)} последних лотов подошло {n}.")
        return

    con = db()
    first_run = con.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 0
    fails = 0
    tg_send("✅ Бот запущен и следит за icetrade.by (с ИИ YandexGPT + cloudscraper)")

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
            if fails == 5:
                tg_send(f"⚠️ Бот 5 раз подряд не смог получить данные с icetrade.by: {ex}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
