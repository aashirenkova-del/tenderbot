"""
Проверка связи с Yandex AI Studio.
Запуск: python /app/test_ai.py
"""
import os
import json
import requests
import urllib3
from dotenv import load_dotenv

# Отключаем SSL-проверку и предупреждения
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
requests.packages.urllib3.disable_warnings()

load_dotenv()

API_KEY = os.environ.get("YANDEX_API_KEY", "").strip()
FOLDER_ID = os.environ.get("YANDEX_FOLDER_ID", "").strip()
MODEL = os.environ.get("YANDEX_MODEL", "yandexgpt-5.1-lite")
URL = "https://api.ai.studio.yandex.ru/v1/chat/completions"

print("=" * 60)
print("ТЕСТ YANDEX AI STUDIO")
print("=" * 60)
print(f"API_KEY:    {API_KEY[:8]}...{API_KEY[-4:] if len(API_KEY) > 12 else ''}")
print(f"FOLDER_ID:  {FOLDER_ID}")
print(f"MODEL:      {MODEL}")
print(f"URL:        {URL}")
print()

if not API_KEY or not FOLDER_ID:
    print("❌ Не заданы API_KEY или FOLDER_ID")
    exit(1)

headers = {
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
    "x-folder-id": FOLDER_ID,
}
data = {
    "model": MODEL,
    "messages": [
        {"role": "system", "content": "Ты отвечаешь одним словом."},
        {"role": "user", "content": "Какого цвета небо? Ответь одним словом."},
    ],
    "temperature": 0.1,
    "max_tokens": 20,
}

try:
    r = requests.post(URL, json=data, headers=headers, timeout=60, verify=False)
    print(f"HTTP статус: {r.status_code}")
    if r.status_code == 200:
        result = r.json()
        text = result["choices"][0]["message"]["content"]
        print(f"✅ ИИ ОТВЕТИЛ: {text}")
        print("🎉 YandexGPT РАБОТАЕТ!")
    else:
        print("❌ ОШИБКА. Ответ сервера:")
        print(r.text[:800])
except Exception as ex:
    print(f"❌ ИСКЛЮЧЕНИЕ: {ex}")
