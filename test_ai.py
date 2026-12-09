"""
Проверка связи с AI Studio — Qwen3.6 35B
"""
import os
import json
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
requests.packages.urllib3.disable_warnings()

from dotenv import load_dotenv
load_dotenv()

API_KEY = os.environ.get("YANDEX_API_KEY", "").strip()
FOLDER_ID = os.environ.get("YANDEX_FOLDER_ID", "").strip()

print("=" * 60)
print("ТЕСТ AI STUDIO — Qwen3.6 35B")
print("=" * 60)
print(f"API_KEY:    {API_KEY[:8]}...{API_KEY[-4:] if len(API_KEY) > 12 else ''}")
print(f"FOLDER_ID:  {FOLDER_ID}")
print()

if not API_KEY or not FOLDER_ID:
    print("❌ Не заданы API_KEY или FOLDER_ID")
    exit(1)

headers = {
    "Authorization": f"Api-Key {API_KEY}",
    "Content-Type": "application/json",
    "x-folder-id": FOLDER_ID,
}

# Пробуем разные названия модели Qwen
models = ["qwen3.6-35b", "qwen-35b", "qwen3.6", "qwen-max", "qwen-plus"]

for model in models:
    data = {
        "model": model,
        "messages": [
            {"role": "system", "content": "Отвечай одним словом."},
            {"role": "user", "content": "Какого цвета небо?"},
        ],
        "temperature": 0.1,
        "max_tokens": 50,
    }
    try:
        r = requests.post(
            "https://api.ai.studio.yandex.ru/v1/chat/completions",
            json=data, headers=headers, timeout=30, verify=False
        )
        if r.status_code == 200:
            result = r.json()
            text = result["choices"][0]["message"]["content"]
            print(f"  ✅ {model} → ОТВЕТ: {text}")
            print(f"\n🎉 НАЙДЕНО! Используйте модель: {model}")
            exit(0)
        else:
            print(f"  ❌ {model} → {r.status_code}: {r.text[:100]}")
    except Exception as ex:
        print(f"  ❌ {model} → ОШИБКА: {ex}")

print("\n😔 Qwen не работает. Попробуем GLM-5.4...")

# Пробуем GLM
for model in ["glm-5.4", "glm-5", "glm"]:
    data = {
        "model": model,
        "messages": [
            {"role": "system", "content": "Отвечай одним словом."},
            {"role": "user", "content": "Какого цвета небо?"},
        ],
        "temperature": 0.1,
        "max_tokens": 50,
    }
    try:
        r = requests.post(
            "https://api.ai.studio.yandex.ru/v1/chat/completions",
            json=data, headers=headers, timeout=30, verify=False
        )
        if r.status_code == 200:
            result = r.json()
            text = result["choices"][0]["message"]["content"]
            print(f"  ✅ {model} → ОТВЕТ: {text}")
            print(f"\n🎉 НАЙДЕНО! Используйте модель: {model}")
            exit(0)
        else:
            print(f"  ❌ {model} → {r.status_code}: {r.text[:100]}")
    except Exception as ex:
        print(f"  ❌ {model} → ОШИБКА: {ex}")

print("\n😔 Ни одна модель не работает через API.")
