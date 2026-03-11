"""Image search service — DuckDuckGo (primary) + Yandex direct (fallback). No paid APIs."""

import logging
import re
import json
import time

import httpx

logger = logging.getLogger(__name__)


class ImageCandidate:
    """A candidate image from search results."""

    def __init__(self, url: str, thumbnail_url: str = "", title: str = "", source: str = "", width: int = 0, height: int = 0):
        self.url = url
        self.thumbnail_url = thumbnail_url
        self.title = title
        self.source = source
        self.width = width
        self.height = height


# ---------------------------------------------------------------------------
# DuckDuckGo Images (primary — free, no API key needed)
# ---------------------------------------------------------------------------

def _search_ddg(query: str, num_results: int = 10) -> list[ImageCandidate]:
    """Search images via duckduckgo-search library (sync)."""
    try:
        from duckduckgo_search import DDGS

        candidates = []
        with DDGS() as ddgs:
            results = ddgs.images(
                query,
                region="ru-ru",
                safesearch="moderate",
                size="Large",
                type_image="photo",
                layout="Wide",
                max_results=num_results,
            )
            for r in results:
                img_url = r.get("image", "")
                if not img_url or not img_url.startswith("http"):
                    continue
                candidates.append(ImageCandidate(
                    url=img_url,
                    thumbnail_url=r.get("thumbnail", ""),
                    title=r.get("title", ""),
                    source=r.get("source", ""),
                    width=r.get("width", 0),
                    height=r.get("height", 0),
                ))

        logger.info("DDG search '%s': %d candidates", query, len(candidates))
        return candidates

    except Exception as e:
        logger.warning("DDG search failed for '%s': %s", query, e)
        return []


# ---------------------------------------------------------------------------
# Yandex Images direct HTTP (fallback — free but can get blocked)
# ---------------------------------------------------------------------------

YANDEX_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
}


def _parse_yandex_html(html: str) -> list[dict]:
    """Extract image URLs from Yandex Images HTML."""
    results = []

    # Method 1: serp-item JSON blobs
    serp_items = re.findall(r'data-bem=["\'](\{["\']serp-item["\'].*?\})["\']', html, re.DOTALL)
    for item_str in serp_items:
        try:
            item = json.loads(item_str)
            serp = item.get("serp-item", {})
            img_url = serp.get("img_href", "")
            if not img_url:
                preview = serp.get("preview", [{}])
                if preview and isinstance(preview, list):
                    img_url = preview[0].get("url", "")
            if img_url and img_url.startswith("http"):
                results.append({
                    "url": img_url,
                    "thumb": serp.get("thumb", {}).get("url", ""),
                    "title": serp.get("snippet", {}).get("title", ""),
                    "source": serp.get("snippet", {}).get("domain", ""),
                    "width": serp.get("img_size", {}).get("width", 0),
                    "height": serp.get("img_size", {}).get("height", 0),
                })
        except (json.JSONDecodeError, KeyError, TypeError):
            continue

    # Method 2: direct regex fallback
    if not results:
        urls = re.findall(r'"img_href"\s*:\s*"(https?://[^"]+)"', html)
        for url in urls:
            url = url.replace("\\/", "/")
            results.append({"url": url, "thumb": "", "title": "", "source": "", "width": 0, "height": 0})

    return results


async def _search_yandex(query: str, num_results: int = 10) -> list[ImageCandidate]:
    """Search Yandex Images directly via HTTP."""
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            response = await client.get(
                "https://yandex.ru/images/search",
                params={
                    "text": query,
                    "nomisspell": 1,
                    "isize": "large",
                    "itype": "photo",
                    "iorient": "horizontal",
                },
                headers=YANDEX_HEADERS,
            )
            response.raise_for_status()

        raw = _parse_yandex_html(response.text)
        candidates = []
        for r in raw[:num_results]:
            candidates.append(ImageCandidate(
                url=r["url"],
                thumbnail_url=r.get("thumb", ""),
                title=r.get("title", ""),
                source=r.get("source", ""),
                width=r.get("width", 0),
                height=r.get("height", 0),
            ))

        logger.info("Yandex search '%s': %d candidates", query, len(candidates))
        return candidates

    except Exception as e:
        logger.warning("Yandex search failed for '%s': %s", query, e)
        return []


# ---------------------------------------------------------------------------
# Combined search: DDG first, Yandex fallback
# ---------------------------------------------------------------------------

async def search_images(queries: list[str], max_candidates: int = 15) -> list[ImageCandidate]:
    """Search for images using multiple queries. DDG first, Yandex fallback. Deduplicates."""
    all_candidates = []
    seen_urls = set()

    for query in queries:
        if len(all_candidates) >= max_candidates:
            break

        # Try DuckDuckGo first (free, reliable API wrapper)
        results = _search_ddg(query, num_results=10)

        # If DDG returned nothing — try Yandex direct
        if not results:
            logger.info("DDG empty for '%s', trying Yandex", query)
            results = await _search_yandex(query, num_results=10)

        for candidate in results:
            if candidate.url not in seen_urls:
                seen_urls.add(candidate.url)
                all_candidates.append(candidate)
            if len(all_candidates) >= max_candidates:
                break

        # Small delay between queries to avoid rate limits
        time.sleep(1)

    return all_candidates


def build_search_queries(name: str, category: str) -> list[str]:
    """Build ranked search queries for an establishment."""
    category_names_ru = {
        "fitness_club": "фитнес-клуб",
        "restaurant": "ресторан",
        "cafe": "кафе",
        "supermarket": "супермаркет",
        "park": "парк",
        "school": "школа",
        "kindergarten": "детский сад",
        "hospital": "больница",
        "clinic": "клиника",
        "shopping_center": "торговый центр",
        "cinema": "кинотеатр",
        "pool": "бассейн",
        "sport_complex": "спортивный комплекс",
    }
    cat_ru = category_names_ru.get(category, "")

    queries = [
        f"{cat_ru} {name} фасад здание фото" if cat_ru else f"{name} фасад здание фото",
        f"{name} фото экстерьер",
        f"{name} здание",
    ]
    return queries
