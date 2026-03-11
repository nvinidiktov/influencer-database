"""LLM service — text parsing and image relevance checking via OpenAI API."""

import base64
import json
import logging

from openai import OpenAI

from app.config import settings

logger = logging.getLogger(__name__)

_client = None


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=settings.openai_api_key)
    return _client


PARSE_PROMPT = """Ты — парсер текстовых описаний инфраструктуры недвижимости.

Из текста ниже извлеки ВСЕ упомянутые конкретные заведения/объекты инфраструктуры.
Для каждого объекта определи:
- name: точное название (как в тексте)
- category: тип (fitness_club, restaurant, cafe, supermarket, park, school, kindergarten, hospital, clinic, shopping_center, cinema, pool, sport_complex, other)
- search_query: поисковый запрос для Яндекса чтобы найти фото фасада/экстерьера этого заведения
- filename: имя файла на латинице (транслит названия, без пробелов, с подчёркиванием)

Верни JSON массив. Пример:
[
  {"name": "World Class", "category": "fitness_club", "search_query": "фитнес-клуб World Class фасад здание фото", "filename": "World_Class"},
  {"name": "Лента", "category": "supermarket", "search_query": "супермаркет Лента фасад здание фото", "filename": "Lenta"}
]

Если в тексте нет конкретных названий заведений — верни пустой массив [].
Верни ТОЛЬКО JSON, без markdown-обёртки.

Текст:
"""


def parse_description(text: str) -> list[dict]:
    """Parse free-text property description, extract establishment names and categories."""
    client = _get_client()

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            temperature=0.1,
            max_tokens=2048,
            messages=[
                {"role": "system", "content": "You are a JSON-only parser. Return only valid JSON arrays."},
                {"role": "user", "content": PARSE_PROMPT + text},
            ],
        )
        raw = response.choices[0].message.content.strip()

        # Strip markdown code fences if present
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()

        establishments = json.loads(raw)
        if not isinstance(establishments, list):
            logger.error("LLM returned non-list: %s", raw)
            return []

        result = []
        for est in establishments:
            if isinstance(est, dict) and "name" in est:
                result.append({
                    "name": est.get("name", ""),
                    "category": est.get("category", "other"),
                    "search_query": est.get("search_query", est.get("name", "")),
                    "filename": est.get("filename", est.get("name", "unknown").replace(" ", "_")),
                })
        return result

    except (json.JSONDecodeError, Exception) as e:
        logger.error("Failed to parse LLM response: %s", e)
        return []


RELEVANCE_PROMPT = """Проанализируй изображение и определи:
1. Это фото реального здания/заведения "{name}" (тип: {category})?
2. Есть ли на фото водяной знак?

Критерии релевантности:
- На фото должен быть реальный фасад, интерьер или экстерьер заведения данного типа
- НЕ подходят: логотипы, карты, скриншоты, коллажи, иллюстрации, рекламные баннеры

Верни ТОЛЬКО JSON:
{{"is_relevant": true/false, "confidence": 0.0-1.0, "has_watermark": true/false, "watermark_severity": "none"/"small"/"large"}}"""


def check_image_relevance(image_bytes: bytes, name: str, category: str) -> dict:
    """Check if an image is relevant to the given establishment using OpenAI vision."""
    client = _get_client()

    prompt = RELEVANCE_PROMPT.format(name=name, category=category)
    b64 = base64.b64encode(image_bytes).decode()

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            temperature=0.1,
            max_tokens=256,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "low"}},
                    ],
                }
            ],
        )
        raw = response.choices[0].message.content.strip()

        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()

        result = json.loads(raw)
        return {
            "is_relevant": bool(result.get("is_relevant", False)),
            "confidence": float(result.get("confidence", 0.0)),
            "has_watermark": bool(result.get("has_watermark", False)),
            "watermark_severity": result.get("watermark_severity", "none"),
        }

    except Exception as e:
        logger.error("Relevance check failed: %s", e)
        return {
            "is_relevant": False,
            "confidence": 0.0,
            "has_watermark": False,
            "watermark_severity": "none",
        }
