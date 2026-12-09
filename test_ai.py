"""
Проверка связи с YandexGPT 5.1 Pro через Responses API
"""
import os
from openai import OpenAI
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.environ.get("YANDEX_API_KEY", "").strip()
FOLDER_ID = os.environ.get("YANDEX_FOLDER_ID", "").strip()
MODEL = os.environ.get("YANDEX_MODEL", "yandexgpt-5.1/latest")

print("=" * 60)
print("ТЕСТ YANDEXGPT 5.1 Pro (Responses API)")
print("=" * 60)
print(f"API_KEY:    {API_KEY[:8]}...{API_KEY[-4:] if len(API_KEY) > 12 else ''}")
print(f"FOLDER_ID:  {FOLDER_ID}")
print(f"MODEL:      {MODEL}")
print()

if not API_KEY or not FOLDER_ID:
    print("❌ Не заданы API_KEY или FOLDER_ID")
    exit(1)

try:
    client = OpenAI(
        api_key=API_KEY,
        base_url="https://ai.api.cloud.yandex.net/v1",
        project=FOLDER_ID,
    )

    response = client.responses.create(
        model=f"gpt://{FOLDER_ID}/{MODEL}",
        temperature=0.1,
        instructions="Отвечай одним словом.",
        input="Какого цвета небо?",
        max_output_tokens=50,
    )

    text = response.output_text
    print(f"✅ ИИ ОТВЕТИЛ: {text}")
    print("\n🎉 YANDEXGPT РАБОТАЕТ!")

except Exception as ex:
    print(f"❌ ОШИБКА: {ex}")
    import traceback
    traceback.print_exc()
