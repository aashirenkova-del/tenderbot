"""
Тест прокси и подключения к icetrade.by
"""
import os
import requests
from dotenv import load_dotenv

load_dotenv()

BY_PROXY = os.environ.get("BY_PROXY", "").strip()

print("=" * 60)
print("ТЕСТ ПОДКЛЮЧЕНИЯ К icetrade.by")
print("=" * 60)
print(f"Прокси: {BY_PROXY}")
print()

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9",
})

if BY_PROXY:
    session.proxies = {"http": BY_PROXY, "https": BY_PROXY}
    print("✅ Прокси настроен")
else:
    print("⚠️ Прокси НЕ настроен!")

try:
    print("\nДелаем запрос к https://icetrade.by/search/auctions ...")
    r = session.get("https://icetrade.by/search/auctions", timeout=30, verify=False)
    print(f"✅ Статус: {r.status_code}")
    print(f"✅ Размер ответа: {len(r.text)} символов")
    print()
    print("=" * 60)
    print("ПЕРВЫЕ 3000 СИМВОЛОВ ОТВЕТА:")
    print("=" * 60)
    print(r.text[:3000])
    print("=" * 60)
    
    # Сохраняем полный ответ
    with open("/app/test_response.html", "w", encoding="utf-8") as f:
        f.write(r.text)
    print("\n✅ Полный ответ сохранён в /app/test_response.html")
    
except Exception as e:
    print(f"❌ Ошибка: {e}")
