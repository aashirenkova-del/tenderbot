"""
Бот для отслеживания тендеров icetrade.by (версия с YandexGPT)
"""
import html
import json
import logging
import os
import re
import sqlite3
import sys
import time
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from keywords import CUSTOMER_HINTS, NOT_SUITABLE, STRONG, WEAK

load_dotenv()

TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_IDS = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_IDS", "").split(",") if c.strip()]
YANDEX_API_KEY = os.environ.get("YANDEX_API_KEY", "").strip()
YANDEX_FOLDER_ID = os.environ.get("YANDEX_FOLDER_ID", "").strip()
BY_PROXY = os.environ.get("BY_PROXY", "").strip()
INTERVAL = int(os.environ.get("CHECK_INTERVAL_MIN", "20")) * 60

BASE = "https://icetrade.by"
INDUSTRY_RE = re.compile(r"пищев\w*\s+добавк|ингредиент")
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.db")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("tenderbot")

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9",
})
if BY_PROXY:
    session.proxies = {"http": BY_PROXY, "https": BY_PROXY}

def list_params(page=1):
    p = [("search_text", ""), ("search", "Найти"), ("zakup_type[1]", "1"), ("zakup_type[2]", "1"),
         ("auc_num", ""), ("okrb", ""), ("company_title", ""), ("establishment", "0"),
         ("period", ""), ("created_from", ""), ("created_to", ""),
         ("request_end_from", ""), ("request_end_to", "")]
    for t in ["Trade", "eTrade", "Request", "singleSource", "Auction", "Other", "contractingTrades",
              "socialOrder", "negotiations", "Limited", "twoStageFirst", "twoStageSecond",
              "Marketing", "MarketingForPrice"]:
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
            r = session.get(url, params=params, timeout=40)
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

def yandex_gpt_filter(lots):
    if not YANDEX_API_KEY or not YANDEX_FOLDER_ID or not lots:
        return []
    
    system_prompt = """Ты помогаешь компании-поставщику пищевых ингредиентов отбирать тендеры.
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
    
    if NOT_SUITABLE:
        system_prompt += "\nЯвно НЕ подходит компании: " + "; ".join(NOT_SUITABLE) + "."

    out = []
    for i in range(0, len(lots), 15):
        batch = lots[i:i + 15]
        payload_text = "\n".join(
            f'ID:{l["id"]} | Тема:{l["title"][:200]} | Заказчик:{l["customer"][:80]} | '
            f'Отрасль:{l.get("details", {}).get("industry", "")[:100]} | '
            f'Позиции:{"; ".join(l.get("details", {}).get("positions", []))[:300]} | '
            f'Словарь:{l.get("hint", "")[:100]}'
            for l in batch
        )
        
        url = "https://llm.api
