"""
Проверка связи с Yandex AI Studio — перебор вариантов URL и моделей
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
print("ТЕСТ YANDEX AI STUDIO — перебор вариантов")
print("=" * 60)
print(f"API_KEY:    {API_KEY[:8]}...{API_KEY[-4:] if len(API_KEY) > 12 else ''}")
print(f"FOLDER_ID:  {FOLDER_ID}")
print()

if not API_KEY or not FOLDER_ID:
    print("❌ Не заданы API_KEY или FOLDER_ID")
    exit(1)

# Варианты URL для проверки
URLS = [
    "https://api.ai.studio.yandex.net/v1/chat/completions",
    "https://api.ai.studio.yandex.ru/v1/chat/completions",
    "https://llm.api.cloud.yandex.net/llm/v1alpha/invoke",
]

# Варианты моделей
MODELS = [
    "yandexgpt-5.1-lite",
    "yandexgpt-5.1-pro",
    "yandexgpt-lite",
    "yandexgpt-pro",
]

headers_base = {
    "Content-Type": "application/json",
}

# Сначала определяем формат ключа
if API_KEY.startswith("AQVN") or API_KEY.startswith("AQVJ"):
    print("🔑 Ключ формата IAM (старый Yandex Cloud)")
    auth_header = {"Authorization": f"Bearer {API_KEY}"}
    use_folder = True
elif API_KEY.startswith("ycp_") or API_KEY.startswith("y1_"):
    print("🔑 Ключ формата AI Studio (новый)")
    auth_header = {"Authorization": f"Bearer {API_KEY}"}
    use_folder = False
else:
    print(f"🔑 Неизвестный формат ключа (начинается с {API_KEY[:4]})")
    auth_header = {"Authorization": f"Bearer {API_KEY}"}
    use_folder = True

for url in URLS:
    print(f"\n--- Проверяем URL: {url} ---")
    for model in MODELS:
        headers = {**headers_base, **auth_header}
        if use_folder:
            headers["x-folder-id"] = FOLDER_ID

        if "llm.api.cloud.yandex.net" in url:
            # Старый формат запроса
            data = {
                "modelUri": f"gpt://{FOLDER_ID}/{model}/latest",
                "completionOptions": {"stream": False, "temperature": 0.1, "maxTokens": "50"},
                "messages": [
                    {"role": "system", "text": "Отвечай одним словом."},
                    {"role": "user", "text": "Какого цвета небо?"},
                ],
            }
        else:
            # OpenAI-совместимый формат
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
            r = requests.post(url, json=data, headers=headers, timeout=30, verify=False)
            status = r.status_code
            if status == 200:
                result = r.json()
                # Пробуем оба формата ответа
                text = ""
                if "choices" in result:
                    text = result["choices"][0]["message"].get("content", "")
                elif "result" in result:
                    text = result["result"]["alternatives"][0]["message"].get("text", "")
                
                print(f"  ✅ {model} → ОТВЕТ: {text}")
                print(f"\n🎉 НАЙДЕНО! Используйте:")
                print(f"  URL: {url}")
                print(f"  MODEL: {model}")
                exit(0)
            elif status == 404:
                print(f"  ❌ {model} → 404 (не найдено)")
            elif status == 401 or status == 403:
                print(f"  ❌ {model} → {status} (проблема с ключом/папкой)")
            elif status == 400:
                err = r.text[:150]
                print(f"  ❌ {model} → 400: {err}")
            else:
                print(f"  ❌ {model} → {status}: {r.text[:100]}")
        except Exception as ex:
            print(f"  ❌ {model} → ОШИБКА: {ex}")

print("\n😔 Ни один вариант не сработал. Проверьте:")
print("  1. API ключ (создан ли в AI Studio)")
print("  2. Folder ID (совпадает ли с адресной строкой)")
print("  3. Включён ли YandexGPT в вашем аккаунте")
