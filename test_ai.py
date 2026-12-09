"""
Проверка связи с YandexGPT — с правильным форматом Api-Key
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
print("ТЕСТ YANDEXGPT (Api-Key формат)")
print("=" * 60)
print(f"API_KEY:    {API_KEY[:8]}...{API_KEY[-4:] if len(API_KEY) > 12 else ''}")
print(f"FOLDER_ID:  {FOLDER_ID}")
print()

if not API_KEY or not FOLDER_ID:
    print("❌ Не заданы API_KEY или FOLDER_ID")
    exit(1)

# Правильный заголовок для API-ключа AQVN...
headers = {
    "Authorization": f"Api-Key {API_KEY}",
    "Content-Type": "application/json",
}

# Вариант 1: Старый endpoint YandexGPT (должен работать с Api-Key)
print("--- Вариант 1: llm.api.cloud.yandex.net (старый API) ---")
for model in ["yandexgpt-lite", "yandexgpt-pro", "yandexgpt-lite:3.0"]:
    data = {
        "modelUri": f"gpt://{FOLDER_ID}/{model}/latest",
        "completionOptions": {"stream": False, "temperature": 0.1, "maxTokens": "50"},
        "messages": [
            {"role": "system", "text": "Отвечай одним словом."},
            {"role": "user", "text": "Какого цвета небо?"},
        ],
    }
    try:
        r = requests.post(
            "https://llm.api.cloud.yandex.net/llm/v1alpha/invoke",
            json=data, headers=headers, timeout=30, verify=False
        )
        if r.status_code == 200:
            result = r.json()
            text = result["result"]["alternatives"][0]["message"]["text"]
            print(f"  ✅ {model} → ОТВЕТ: {text}")
            print(f"\n🎉 НАЙДЕНО! Используйте:")
            print(f"  URL: https://llm.api.cloud.yandex.net/llm/v1alpha/invoke")
            print(f"  MODEL: {model}")
            print(f"  FORMAT: старый (modelUri)")
            exit(0)
        else:
            print(f"  ❌ {model} → {r.status_code}: {r.text[:150]}")
    except Exception as ex:
        print(f"  ❌ {model} → ОШИБКА: {ex}")

# Вариант 2: Новый endpoint AI Studio (тоже с Api-Key)
print("\n--- Вариант 2: api.ai.studio.yandex.ru (новый AI Studio) ---")
for model in ["yandexgpt-5.1-lite", "yandexgpt-5.1-pro", "yandexgpt-lite"]:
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
            print(f"\n🎉 НАЙДЕНО! Используйте:")
            print(f"  URL: https://api.ai.studio.yandex.ru/v1/chat/completions")
            print(f"  MODEL: {model}")
            print(f"  FORMAT: новый (OpenAI-совместимый)")
            exit(0)
        else:
            print(f"  ❌ {model} → {r.status_code}: {r.text[:150]}")
    except Exception as ex:
        print(f"  ❌ {model} → ОШИБКА: {ex}")

print("\n😔 Ни один вариант не сработал.")
