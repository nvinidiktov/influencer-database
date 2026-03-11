"""
Objects Foto — веб-приложение.
Запуск: python run.py
Потом браузер откроется сам на http://localhost:8000
"""

import os, io, re, json, sys, time, base64, logging, threading, uuid, webbrowser, csv
from pathlib import Path
from urllib.parse import urlparse, urljoin

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import httpx
from PIL import Image
from openai import OpenAI
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
import uvicorn

# Parallel.ai SDK (optional — works without it)
try:
    from parallel import Parallel as _ParallelClass
    _HAS_PARALLEL = True
except ImportError:
    _HAS_PARALLEL = False

# ─── Настройки ───────────────────────────────────────────────────────────────

OUTPUT_DIR = Path("./Infrastructure Photos")
MIN_WIDTH, MIN_HEIGHT = 1024, 500
MIN_ASPECT, MAX_ASPECT = 1.2, 3.5
MODEL = "gpt-4o-mini"          # самая дешёвая модель с vision

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("objects_foto")

def get_client():
    env = Path(".env")
    if env.exists():
        for line in env.read_text("utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())
    key = os.environ.get("OPENAI_API_KEY", "")
    if not key:
        raise RuntimeError("Нет OPENAI_API_KEY — добавь его в файл .env")
    return OpenAI(api_key=key)

# ─── Хранилище задач (в памяти, без БД) ─────────────────────────────────────

_jobs: dict[str, dict] = {}

def _new_job() -> str:
    jid = str(uuid.uuid4())[:8]
    _jobs[jid] = {"status": "running", "log": [], "results": [], "folder": jid}
    return jid

def _jlog(jid: str, msg: str):
    _jobs[jid]["log"].append(msg)
    log.info("[%s] %s", jid, msg)

# ─── 1. Парсинг текста через OpenAI ─────────────────────────────────────────

PARSE_PROMPT = """Ты — эксперт по выбору ключевых объектов инфраструктуры.

Из текста выбери МАКСИМУМ 2 самых значимых и крупных заведения.

КРИТЕРИИ ЗНАЧИМОСТИ (по убыванию приоритета):
1. Крупные якорные объекты: торговый центр, фитнес-клуб, ресторан, супермаркет, кинотеатр, бассейн, спортивный комплекс
2. Встроенные объекты "в доме" / "на первом этаже" — берём, если нет более крупных
3. Объект с конкретным названием > просто тип заведения без имени
4. Если несколько крупных — предпочти разные категории (не два ресторана)
5. Если только 1 значимый объект — верни только его

Для каждого выбранного объекта заполни:
- name: точное название как в тексте
- category: fitness_club / restaurant / cafe / supermarket / park / school / kindergarten / hospital / clinic / shopping_center / cinema / pool / sport_complex / other
- search_query: поисковый запрос для Яндекс Картинок — название + адрес если есть + "вход фото"
- filename: транслит названия латиницей, слова через подчёркивание, без спецсимволов

Верни ТОЛЬКО JSON-массив (1 или 2 объекта) без markdown. Пример:
[
  {"name":"Afimall City","category":"shopping_center","search_query":"Afimall City Москва Сити вход фото","filename":"Afimall_City"},
  {"name":"World Class","category":"fitness_club","search_query":"World Class Пресненская набережная фото фасад","filename":"World_Class"}
]

Если значимых заведений нет — верни [].

Текст:
"""

def parse_text(client: OpenAI, text: str) -> list[dict]:
    r = client.chat.completions.create(
        model=MODEL, temperature=0.1, max_tokens=2048,
        messages=[
            {"role": "system", "content": "Return only valid JSON arrays."},
            {"role": "user",   "content": PARSE_PROMPT + text},
        ],
    )
    raw = r.choices[0].message.content.strip()
    raw = re.sub(r"^```[a-z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw)
    items = json.loads(raw.strip())
    return [
        {
            "name":         i["name"],
            "category":     i.get("category", "other"),
            "search_query": i.get("search_query", i["name"]),
            "filename":     i.get("filename", re.sub(r"\s+", "_", i["name"])),
        }
        for i in items if isinstance(i, dict) and "name" in i
    ]

# ─── 1b. Поиск адреса объекта ────────────────────────────────────────────────

def find_address(client: OpenAI, name: str, context: str) -> str:
    try:
        r = client.chat.completions.create(
            model=MODEL, temperature=0.1, max_tokens=80,
            messages=[{"role": "user", "content":
                f'Определи точный адрес заведения "{name}" — из текста ниже или по своим знаниям.\n'
                f'Контекст: {context[:500]}\n'
                f'Верни ТОЛЬКО адрес (улица, дом, город) или пустую строку если неизвестно. Без пояснений.'}],
        )
        addr = r.choices[0].message.content.strip().strip('"').strip("'")
        return addr if 5 < len(addr) < 150 else ""
    except Exception:
        return ""

# ─── 2. Поиск картинок ───────────────────────────────────────────────────────

YANDEX_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9",
}

def _yandex(query: str, n: int = 10) -> list[tuple[str, str]]:
    """Возвращает список (url, caption) — горизонтальные фото с Яндекс.Картинок."""
    try:
        with httpx.Client(timeout=25, follow_redirects=True) as c:
            r = c.get("https://yandex.ru/images/search",
                      params={"text": query, "isize": "large",
                              "itype": "photo", "iorient": "horizontal"},
                      headers=YANDEX_HEADERS)
        html = r.text
        results = []   # [(url, caption), ...]
        seen = set()

        # Method 1: serp-item data-bem — содержит и url, и snippet/title
        for m in re.findall(r'data-bem=["\'](\{.*?"serp-item".*?\})["\']', html, re.DOTALL):
            try:
                obj = json.loads(m)
                si = obj.get("serp-item", {})
                u = si.get("img_href") or (si.get("preview") or [{}])[0].get("url", "")
                if u and u.startswith("http"):
                    u = u.replace("\\/", "/")
                    if u not in seen:
                        seen.add(u)
                        caption = si.get("snippet", {}).get("title", "") or si.get("title", "")
                        results.append((u, str(caption)))
            except Exception:
                pass

        # Method 2: img_href JSON key (без caption)
        if not results:
            for m in re.findall(r'"img_href"\s*:\s*"(https?://[^"]+)"', html):
                u = m.replace("\\/", "/")
                if u not in seen:
                    seen.add(u)
                    results.append((u, ""))

        # Method 3: origUrl (без caption)
        if not results:
            for m in re.findall(r'"origUrl"\s*:\s*"(https?://[^"]+)"', html):
                u = m.replace("\\/", "/")
                if u not in seen:
                    seen.add(u)
                    results.append((u, ""))

        log.info("Яндекс '%s': %d", query[:40], len(results))
        return results[:n]
    except Exception as e:
        log.warning("Яндекс ошибка: %s", e)
        return []


def find_yandex_top3(query: str) -> list[tuple[str, str]]:
    """Первые 3 результата Яндекс.Картинок для одного запроса."""
    return _yandex(query, n=3)


def _ddg(query: str, n: int = 10) -> list[str]:
    for attempt in range(2):  # retry once on rate limit
        try:
            from duckduckgo_search import DDGS
            with DDGS() as d:
                results = d.images(query, region="ru-ru", safesearch="moderate",
                                   size="Large", type_image="photo",
                                   layout="Wide", max_results=n)
                urls = [r["image"] for r in results if r.get("image", "").startswith("http")]
                log.info("DDG '%s': %d", query[:40], len(urls))
                return urls
        except Exception as e:
            msg = str(e)
            if "Ratelimit" in msg and attempt == 0:
                log.warning("DDG rate limit, жду 5 сек...")
                time.sleep(5)
            else:
                log.warning("DDG ошибка: %s", msg)
                return []
    return []


BING_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

def _bing_api(query: str, n: int = 10) -> list[str]:
    """Официальный Bing Image Search API (Azure). Требует BING_SEARCH_KEY в .env."""
    key = os.environ.get("BING_SEARCH_KEY", "")
    if not key:
        return []
    try:
        with httpx.Client(timeout=25) as c:
            r = c.get(
                "https://api.bing.microsoft.com/v7.0/images/search",
                params={"q": query, "count": n, "imageType": "Photo",
                        "size": "Large", "safeSearch": "Moderate"},
                headers={"Ocp-Apim-Subscription-Key": key},
            )
        data = r.json()
        urls = [v["contentUrl"] for v in data.get("value", [])
                if v.get("contentUrl", "").startswith("http")]
        log.info("Bing API '%s': %d", query[:40], len(urls))
        return urls[:n]
    except Exception as e:
        log.warning("Bing API ошибка: %s", e)
        return []


def _bing(query: str, n: int = 10) -> list[str]:
    try:
        with httpx.Client(timeout=25, follow_redirects=True) as c:
            r = c.get(
                "https://www.bing.com/images/search",
                params={"q": query, "form": "HDRSC2", "first": 1},
                headers=BING_HEADERS,
            )
        html = r.text
        # Bing escapes quotes as &quot; in HTML attributes
        urls = re.findall(r'murl&quot;:&quot;(https?://[^&]+)&quot;', html)
        urls = list(dict.fromkeys(urls))[:n]  # deduplicate
        log.info("Bing '%s': %d", query[:40], len(urls))
        return urls
    except Exception as e:
        log.warning("Bing ошибка: %s", e)
        return []


def find_urls(queries: list[str], max_total: int = 20) -> list[str]:
    seen, result = set(), []
    for q in queries:
        if len(result) >= max_total:
            break
        # Try Yandex → DDG → Bing API → Bing HTML until we get results
        urls = _yandex(q)
        if not urls:
            time.sleep(1)
            urls = _ddg(q)
        if not urls:
            time.sleep(1)
            urls = _bing_api(q)
        if not urls:
            time.sleep(1)
            urls = _bing(q)
        for u in urls:
            if u not in seen:
                seen.add(u)
                result.append(u)
            if len(result) >= max_total:
                break
        time.sleep(2)  # пауза между запросами — меньше блокировок
    return result

# ─── 3. Скачивание и валидация ───────────────────────────────────────────────

def download_validate(url: str):
    try:
        with httpx.Client(timeout=20, follow_redirects=True,
                          headers={"User-Agent": YANDEX_HEADERS["User-Agent"]}) as c:
            resp = c.get(url); resp.raise_for_status()
        data = resp.content
        if not (50_000 <= len(data) <= 20_000_000):
            return None
        img = Image.open(io.BytesIO(data))
        w, h = img.size
        if w < MIN_WIDTH or h < MIN_HEIGHT:
            return None
        if not (MIN_ASPECT <= w / h <= MAX_ASPECT):
            return None
        img = img.convert("RGB")
        if w > 1920:
            img = img.resize((1920, int(h * 1920 / w)), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=88)
        return buf.getvalue(), img.size
    except Exception:
        return None

# ─── 4. Проверка релевантности через OpenAI Vision ──────────────────────────

REL_PROMPT = """Ты — строгий эксперт по верификации фотографий заведений. Проверь МАКСИМАЛЬНО ТЩАТЕЛЬНО, соответствует ли фото именно этому заведению.

Заведение: "{name}" (тип: {category}){address_part}{caption_part}

!!! САМЫЙ ВАЖНЫЙ ШАГ — ПРОЧИТАЙ ВСЕ НАДПИСИ !!!
Внимательно прочитай КАЖДЫЙ текст на фото: вывески, баннеры, витрины, таблички, постеры, наклейки, надписи на стенах — на ЛЮБОМ языке. Запиши ВСЕ прочитанные тексты в поле visible_texts.

КРИТИЧЕСКОЕ ПРАВИЛО СРАВНЕНИЯ НАЗВАНИЙ:
- Сравни каждую надпись с "{name}" ПОСИМВОЛЬНО.
- Перевод на другой язык — это ДРУГОЕ заведение! ("Art of Boxing" ≠ "Время бокса", "Gold's Gym" ≠ "Голдс Джим")
- Транслитерация — это ДРУГОЕ заведение! ("McDonald's" ≠ "Макдональдс" если ищем именно "McDonald's")
- Похожее название — это ДРУГОЕ заведение! ("Boxing Time" ≠ "Art of Boxing")
- Если на вывеске написано НЕ ТОЧНО "{name}" → это foreign_name=true!

Проверь каждый пункт:

1. РЕАЛЬНОСТЬ: Это реальная фотография реального места? Отклоняй: логотипы, карты, иллюстрации, скриншоты сайтов, 3D-рендеры, стоковые фото с моделями, промо-материалы.
2. НАЗВАНИЕ: Видно ли ТОЧНОЕ название "{name}" на вывеске? Совпадение должно быть БУКВАЛЬНЫМ (допускается разница в регистре). Перевод или транслитерация = НЕ совпадение.
3. ЧУЖОЕ НАЗВАНИЕ: Видно ли на фото название ДРУГОГО заведения или бренда (на любом языке)? Если да — foreign_name=true, даже если название "похоже" или является переводом "{name}".
4. СООТВЕТСТВИЕ КОНКРЕТНОМУ АДРЕСУ: Это фото ИМЕННО филиала по адресу{address_part}? У одного бренда может быть много филиалов — нужен ИМЕННО этот. Проверь:
   - Видны ли на фото номер дома, название улицы, район?
   - Если виден адрес — совпадает ли он с{address_part}?
   - Если адрес НЕ виден — оцени по косвенным признакам: здание, окружение, район, вид из окна, соседние заведения.
   - Если на фото виден ДРУГОЙ адрес — это wrong_address=true, doubt=true.
5. ГОРОД И РАЙОН: Совпадают ли признаки города/района с ожидаемым{address_part}? Номера машин, язык вывесок соседних заведений, архитектура, ландшафт.
6. СТИЛЬ: Соответствует ли интерьер/экстерьер/оформление известному фирменному стилю "{name}"?
7. КАЧЕСТВО ФОТО: оцени 1-10 (освещение, чёткость, ракурс, профессионализм).
8. ВОДЯНОЙ ЗНАК: есть ли крупный водяной знак поверх основной части?

СОМНЕНИЕ (doubt=true) если хотя бы одно из:
- название "{name}" не читается нигде на фото
- видно название другого заведения/бренда (на любом языке!)
- на вывеске написано что-то другое, пусть даже похожее или переведённое
- на фото виден адрес, НЕ совпадающий с{address_part}
- признаки другого филиала, района или города
- фото слишком типовое — подошло бы к любому похожему месту
- стиль/оформление не соответствует бренду "{name}"
- признаки другого города или страны
- рендер, реклама, промо или не реальное фото

Верни ТОЛЬКО JSON без пояснений:
{{"ok":true/false,"conf":0.0-1.0,"name_visible":true/false,"foreign_name":true/false,"wrong_address":true/false,"matches":true/false,"beauty":1-10,"wm":true/false,"doubt":true/false,"doubt_reason":"кратко или пусто","visible_texts":["текст1","текст2"]}}"""

def check_relevance(client: OpenAI, img_bytes: bytes, name: str, cat: str, address: str = "", caption: str = "") -> dict:
    b64 = base64.b64encode(img_bytes).decode()
    address_part = f", адрес: {address}" if address else ""
    caption_part = f"\nПодпись к фото из поиска: «{caption}»" if caption else ""
    prompt = REL_PROMPT.format(name=name, category=cat, address_part=address_part, caption_part=caption_part)
    try:
        r = client.chat.completions.create(
            model=MODEL, temperature=0.1, max_tokens=350,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {
                    "url": f"data:image/jpeg;base64,{b64}", "detail": "low"}},
            ]}],
        )
        raw = re.sub(r"```[a-z]*\n?", "", r.choices[0].message.content.strip()).strip("`").strip()
        d = json.loads(raw)
        return {
            "ok":            bool(d.get("ok")),
            "conf":          float(d.get("conf", 0)),
            "name_visible":  bool(d.get("name_visible")),
            "foreign_name":  bool(d.get("foreign_name")),
            "wrong_address": bool(d.get("wrong_address")),
            "matches":       bool(d.get("matches")),
            "beauty":        int(d.get("beauty", 5)),
            "wm":            bool(d.get("wm")),
            "doubt":         bool(d.get("doubt", True)),
            "doubt_reason":  str(d.get("doubt_reason", "")),
            "visible_texts": list(d.get("visible_texts", [])),
        }
    except Exception:
        return {"ok": False, "conf": 0, "name_visible": False, "foreign_name": False,
                "wrong_address": False, "matches": False, "beauty": 0, "wm": False,
                "doubt": True, "doubt_reason": "parse error", "visible_texts": []}

# ─── 5. Пайплайн ─────────────────────────────────────────────────────────────

CAT_RU = {
    "fitness_club": "фитнес-клуб", "restaurant": "ресторан", "cafe": "кафе",
    "supermarket": "супермаркет", "park": "парк", "school": "школа",
    "kindergarten": "детский сад", "hospital": "больница", "clinic": "клиника",
    "shopping_center": "торговый центр", "cinema": "кинотеатр",
    "pool": "бассейн", "sport_complex": "спортивный комплекс",
}

def run_pipeline(jid: str, text: str):
    job = _jobs[jid]
    try:
        client = get_client()
        out = OUTPUT_DIR / jid
        out.mkdir(parents=True, exist_ok=True)

        _jlog(jid, "Анализирую текст, выбираю 2 наиболее значимых объекта...")
        ests = parse_text(client, text)
        if not ests:
            job["status"] = "error"
            job["log"].append("Не нашёл значимых заведений в тексте.")
            return

        _jlog(jid, f"Выбрано объектов: {len(ests)} — " + ", ".join(e["name"] for e in ests))
        job["total"] = len(ests)
        job["done_count"] = 0

        # Переименовываем папку: job_id → имена заведений
        folder_name = "__".join(e["filename"] for e in ests)[:120]
        new_out = OUTPUT_DIR / folder_name
        if new_out.exists():
            new_out = OUTPUT_DIR / f"{folder_name}_{jid[:4]}"
        out.rename(new_out)
        out = new_out
        job["folder"] = out.name

        for est in ests:
            name, cat, fn = est["name"], est["category"], est["filename"]

            # Ищем адрес объекта
            address = find_address(client, name, text)
            addr_q = f" {address}" if address else ""
            if address:
                _jlog(jid, f"Ищу фото: {name} ({address})...")
            else:
                _jlog(jid, f"Ищу фото: {name}...")

            # Один точный запрос в Яндекс.Картинки — первые 3 результата
            query = f"{name}{addr_q} вход вывеска фото"
            candidates_raw = find_yandex_top3(query)  # [(url, caption), ...]

            if not candidates_raw:
                _jlog(jid, f"  ✗ Яндекс не вернул результатов для «{name}»")
                continue

            _jlog(jid, f"  Получено {len(candidates_raw)} кандидата(ов) от Яндекса")

            # Верифицируем каждый из 3 кандидатов
            verified = []    # прошли строгую проверку: (beauty, conf, matches, nv, img_bytes, w, h)
            best_fallback = None  # лучший из отклонённых (для гарантии хоть чего-то)

            for url, caption in candidates_raw:
                res = download_validate(url)
                if not res:
                    _jlog(jid, f"    ~ не прошло валидацию")
                    continue
                img_bytes, (w, h) = res

                cap_short = caption[:60] if caption else ""
                if cap_short:
                    _jlog(jid, f"    → проверяю: «{cap_short}»")

                rel = check_relevance(client, img_bytes, name, cat, address, caption)

                # Жёсткие отклонения
                if not rel["ok"]:
                    _jlog(jid, f"    ✗ не реальное фото"); continue
                if rel["wm"]:
                    _jlog(jid, f"    ✗ водяной знак"); continue
                if rel["foreign_name"]:
                    texts = ", ".join(rel.get("visible_texts", []))
                    _jlog(jid, f"    ✗ чужое заведение (надписи: {texts})"); continue
                if rel["wrong_address"]:
                    _jlog(jid, f"    ✗ другой адрес/филиал"); continue

                m  = 1 if rel["matches"] else 0
                nv = 1 if rel["name_visible"] else 0
                conf   = rel["conf"]
                beauty = rel["beauty"]
                reason = rel["doubt_reason"] or ""

                if rel["doubt"] or conf < 0.65:
                    # Сохраняем как запасной — вдруг лучше не найдём
                    _jlog(jid, f"    ~ под вопросом (conf={conf:.2f}, красота={beauty}/10, {reason})")
                    if best_fallback is None or conf > best_fallback[1]:
                        best_fallback = (beauty, conf, m, nv, img_bytes, w, h)
                    continue

                _jlog(jid, f"    ✓ подходит (matches={m}, вывеска={nv}, conf={conf:.2f}, красота={beauty}/10)")
                verified.append((beauty, conf, m, nv, img_bytes, w, h))

            # Выбираем лучшую: сначала из прошедших → потом из запасных
            chosen = None
            if verified:
                # Приоритет: matches → name_visible → beauty → conf
                verified.sort(key=lambda x: (x[2], x[3], x[0], x[1]), reverse=True)
                chosen = verified[0]
                _jlog(jid, f"  → выбрана лучшая из {len(verified)} подходящих")
            elif best_fallback:
                chosen = best_fallback
                _jlog(jid, f"  ↩ используем запасную (лучшее из доступного)")
            else:
                _jlog(jid, f"  ✗ Нет ни одной подходящей фотографии для «{name}»")
                continue

            beauty, conf, matches, name_vis, img_bytes, w, h = chosen
            tag = "точное совпадение" if matches else ("с вывеской" if name_vis else "без вывески")
            fpath = out / f"{fn}.jpg"
            fpath.write_bytes(img_bytes)
            _jlog(jid, f"  ✓ {name} → {fn}.jpg ({w}x{h}) [{tag}, conf={conf:.2f}, красота={beauty}/10]")
            job["results"].append({"name": name, "filename": fn, "job_id": jid, "w": w, "h": h,
                                   "conf": conf, "beauty": beauty, "category": cat,
                                   "matches": matches, "name_visible": name_vis})
            job["done_count"] = job.get("done_count", 0) + 1

        job["status"] = "done"
        _jlog(jid, f"Готово! {job.get('done_count', 0)}/{len(ests)} фотографий найдено.")

    except Exception as e:
        job["status"] = "error"
        job["log"].append(f"Ошибка: {e}")
        log.exception("Pipeline error")

# ═══════════════════════════════════════════════════════════════════════════════
# ─── MEDIA DISCOVERY: Burning Man Journalists / Influencers / Bloggers ────────
# ═══════════════════════════════════════════════════════════════════════════════

MEDIA_OUTPUT_DIR = Path("./output")

# ─── Поисковые запросы ────────────────────────────────────────────────────────

DIRECT_QUERIES_EN = [
    '"Burning Man" journalist',
    '"Burning Man" reporter writer',
    '"Burning Man" blogger "writes about"',
    '"Burning Man" columnist',
    '"Burning Man" correspondent',
    '"Burning Man" editor arts culture',
    '"Burning Man" photographer press',
    '"Burning Man" podcaster podcast host',
    '"Burning Man" influencer',
    '"Burning Man" YouTuber "YouTube channel"',
    '"Burning Man" vlogger',
    '"Burning Man" documentary filmmaker',
    '"Burning Man" author book',
    '"Burning Man" "content creator"',
    '"Burning Man" reviewer critic',
    '"Burning Man" "media coverage"',
    '"Burning Man" "press pass"',
    '"Burning Man" "media accreditation"',
    '"Black Rock City" journalist writer',
    '"Burning Man" "Media Mecca"',
    '"Black Rock Beacon" newspaper',
]

DIRECT_QUERIES_RU = [
    '"Burning Man" журналист',
    '"Burning Man" блогер',
    '"Burning Man" подкаст',
    '"Burning Man" обзор репортаж',
    '"Бёрнинг Мэн" журналист блогер',
    'Burning Man русский блогер',
    'Burning Man российский журналист',
]

# site:-запросы по конкретным СМИ
SITE_QUERIES = [
    '"Burning Man" site:nytimes.com',
    '"Burning Man" site:theguardian.com',
    '"Burning Man" site:wired.com',
    '"Burning Man" site:vice.com',
    '"Burning Man" site:rollingstone.com',
    '"Burning Man" site:vanityfair.com',
    '"Burning Man" site:vogue.com',
    '"Burning Man" site:nationalgeographic.com',
    '"Burning Man" site:washingtonpost.com',
    '"Burning Man" site:newyorker.com',
    '"Burning Man" site:sfchronicle.com',
    '"Burning Man" site:reuters.com',
    '"Burning Man" site:bbc.com',
    '"Burning Man" site:cnn.com',
    '"Burning Man" site:latimes.com',
    '"Burning Man" site:techcrunch.com',
    '"Burning Man" site:forbes.com',
    '"Burning Man" site:businessinsider.com',
    '"Burning Man" site:buzzfeed.com',
    '"Burning Man" site:huffpost.com',
    '"Burning Man" site:salon.com',
    '"Burning Man" site:vox.com',
    '"Burning Man" site:theatlantic.com',
    '"Burning Man" site:fastcompany.com',
    '"Burning Man" site:outsideonline.com',
    '"Burning Man" site:esquire.com',
    '"Burning Man" site:gq.com',
    # RU media
    '"Burning Man" site:meduza.io',
    '"Burning Man" site:the-village.ru',
    '"Burning Man" site:vc.ru',
    '"Burning Man" site:kommersant.ru',
    '"Burning Man" site:rbc.ru',
    '"Burning Man" site:lenta.ru',
    '"Burning Man" site:afisha.ru',
]

# Соцсети
SOCIAL_QUERIES = [
    '"Burning Man" site:x.com',
    '"Burning Man" site:twitter.com',
    '#burningman site:x.com',
    '"Burning Man" journalist site:x.com',
    '"Burning Man" site:instagram.com',
    '#burningman site:instagram.com',
    '"Burning Man" photographer instagram',
    '"Burning Man" journalist site:linkedin.com/in/',
    '"Burning Man" blogger site:linkedin.com/in/',
    'site:reddit.com/r/BurningMan journalist AMA',
    '"Burning Man" site:tiktok.com',
    '#burningman site:tiktok.com',
    '"Burning Man" site:facebook.com journalist',
    '"Burning Man" site:threads.net',
]

# YouTube
YOUTUBE_QUERIES = [
    '"Burning Man" documentary',
    '"Burning Man" vlog',
    '"Burning Man" experience review',
    '"Burning Man" art',
    '"Burning Man" guide',
    '"Burning Man" behind the scenes',
    '"Burning Man" drone footage',
    '"Burning Man" 2024',
    '"Burning Man" 2025',
    '"Black Rock City" vlog',
]

# Подкасты
PODCAST_QUERIES = [
    '"Burning Man" podcast',
    '"Burning Man" podcast host interview',
    'burning man podcast guest',
    '"Burning Man" podcast site:podcasts.apple.com',
    '"Burning Man" podcast site:open.spotify.com',
    '"Burning Man" site:podchaser.com',
    '"Burning Man" site:listennotes.com',
]

# Блог-платформы
BLOG_QUERIES = [
    '"Burning Man" site:medium.com',
    '"Burning Man" site:substack.com',
    '"Burning Man" blog wordpress.com',
    '"Burning Man" site:tumblr.com',
    '"Burning Man" site:livejournal.com',
]

# Burning Man Organization
BM_ORG_QUERIES = [
    'site:burningman.org press media journalist',
    'site:journal.burningman.org author',
    '"Burning Man" "Media Mecca"',
    '"Burning Man" "press accreditation" list',
    '"Burning Man Project" communications',
]

# Фото-платформы
PHOTO_QUERIES = [
    '"Burning Man" site:flickr.com photographer',
    '"Burning Man" site:500px.com',
    '"Burning Man" photographer portfolio',
]

# Русскоязычные
RU_QUERIES = [
    '"Burning Man" site:vk.com',
    '"Burning Man" site:t.me',
    '"Burning Man" site:tgstat.ru',
    '"Burning Man" site:habr.com',
    '"Burning Man" site:vc.ru',
    '"Burning Man" site:pikabu.ru',
    '"Burning Man" site:dzen.ru',
]

# Книги и академия
BOOK_ACADEMIC_QUERIES = [
    '"Burning Man" book author site:amazon.com',
    '"Burning Man" book site:goodreads.com',
    '"Burning Man" site:researchgate.net',
    '"Burning Man" site:academia.edu',
    '"Burning Man" ethnography research',
]

# Документалистика
FILM_QUERIES = [
    '"Burning Man" documentary site:imdb.com',
    '"Burning Man" film site:imdb.com',
    '"Burning Man" documentary site:vimeo.com',
]

# Спикеры
SPEAKER_QUERIES = [
    '"Burning Man" TEDx speaker',
    '"Burning Man" SXSW speaker',
    '"Burning Man" keynote conference',
    '"Burning Man" decompression speaker',
]

# Смежные темы
RELATED_QUERIES = [
    '"art installation" "Burning Man" journalist OR blogger',
    '"festival culture" "Burning Man" writer',
    '"counterculture" "Burning Man" author writer',
    '"Silicon Valley" "Burning Man" journalist tech',
    '"sustainability" "Burning Man" "leave no trace" writer',
    '"gift economy" "Burning Man" author',
    '"maker" OR "DIY" "Burning Man" blogger',
    '"electronic music" "Burning Man" journalist',
    '"Burning Man" fashion blogger influencer',
    '"AfrikaBurn" OR "Midburn" OR "Nowhere" journalist OR blogger',
    '"fire arts" "Burning Man" photographer',
    '"mutant vehicle" "art car" "Burning Man" media',
]

# Прочие
MISC_QUERIES = [
    '"Burning Man" site:patreon.com',
    '"Burning Man" site:ko-fi.com',
    '"Burning Man" site:behance.net',
    '"Burning Man" site:deviantart.com',
    '"Burning Man" site:eventbrite.com organizer',
    '"Burning Man" newsletter subscribe',
    '"Burning Man" site:ted.com',
]

ALL_MEDIA_QUERIES = (
    DIRECT_QUERIES_EN + DIRECT_QUERIES_RU + SITE_QUERIES +
    SOCIAL_QUERIES + YOUTUBE_QUERIES + PODCAST_QUERIES +
    BLOG_QUERIES + BM_ORG_QUERIES + PHOTO_QUERIES +
    RU_QUERIES + BOOK_ACADEMIC_QUERIES + FILM_QUERIES +
    SPEAKER_QUERIES + RELATED_QUERIES + MISC_QUERIES
)

# ─── Хештеги для дополнительного поиска ──────────────────────────────────────

HASHTAGS = [
    "#burningman", "#brc", "#blackrockcity", "#burner", "#burnerlife",
    "#playalife", "#deepplaya", "#burningmanart", "#mutantvehicle",
    "#artcar", "#thetemple", "#afrikaburn", "#midburn",
]

# ─── Утилиты ─────────────────────────────────────────────────────────────────

def _classify_platform(url: str) -> str:
    domain = urlparse(url).netloc.lower()
    mapping = {
        "twitter.com": "twitter", "x.com": "twitter",
        "instagram.com": "instagram", "linkedin.com": "linkedin",
        "facebook.com": "facebook", "reddit.com": "reddit",
        "youtube.com": "youtube", "youtu.be": "youtube",
        "medium.com": "medium", "tiktok.com": "tiktok",
        "t.me": "telegram", "vk.com": "vk", "flickr.com": "flickr",
        "threads.net": "threads", "substack.com": "substack",
        "podcasts.apple.com": "podcast", "open.spotify.com": "podcast",
        "podchaser.com": "podcast", "listennotes.com": "podcast",
        "imdb.com": "film", "vimeo.com": "video",
        "patreon.com": "patreon", "goodreads.com": "books",
        "amazon.com": "books", "researchgate.net": "academic",
        "academia.edu": "academic", "ted.com": "speaker",
        "eventbrite.com": "events", "behance.net": "art",
        "deviantart.com": "art", "500px.com": "photo",
    }
    for key, val in mapping.items():
        if key in domain:
            return val
    if "substack.com" in domain:
        return "substack"
    return "web"


def _normalize_url(url: str) -> str:
    """Normalize URL for deduplication."""
    url = url.split("?")[0].split("#")[0].rstrip("/")
    return url.lower()


def _normalize_name(name: str) -> str:
    """Normalize a person name for dedup."""
    name = name.strip().lower()
    for prefix in ("dr.", "mr.", "mrs.", "ms.", "prof.", "dr ", "mr ", "mrs ", "ms ", "prof "):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return " ".join(name.split())


# ─── Фаза 1: Массовый поиск ─────────────────────────────────────────────────

def _ddg_text(query: str, max_results: int = 15) -> list[dict]:
    """DuckDuckGo text search."""
    try:
        from duckduckgo_search import DDGS
        with DDGS() as d:
            results = d.text(query, max_results=max_results)
            return [{"url": r["href"], "title": r.get("title", ""),
                     "body": r.get("body", ""), "query": query, "engine": "ddg_text"}
                    for r in results if r.get("href")]
    except Exception as e:
        log.warning("DDG text '%s' error: %s", query[:40], e)
        return []


def _ddg_news(query: str, max_results: int = 10) -> list[dict]:
    """DuckDuckGo news search."""
    try:
        from duckduckgo_search import DDGS
        with DDGS() as d:
            results = d.news(query, max_results=max_results)
            return [{"url": r.get("url", ""), "title": r.get("title", ""),
                     "body": r.get("body", ""), "query": query, "engine": "ddg_news",
                     "date": r.get("date", ""), "source": r.get("source", "")}
                    for r in results if r.get("url")]
    except Exception as e:
        log.warning("DDG news '%s' error: %s", query[:40], e)
        return []


def _ddg_videos(query: str, max_results: int = 10) -> list[dict]:
    """DuckDuckGo video search for YouTube etc."""
    try:
        from duckduckgo_search import DDGS
        with DDGS() as d:
            results = d.videos(query, max_results=max_results)
            return [{"url": r.get("content", ""), "title": r.get("title", ""),
                     "body": r.get("description", ""), "query": query,
                     "engine": "ddg_videos", "publisher": r.get("publisher", "")}
                    for r in results if r.get("content")]
    except Exception as e:
        log.warning("DDG videos '%s' error: %s", query[:40], e)
        return []


def _get_parallel_client():
    """Get Parallel.ai client if API key is set."""
    if not _HAS_PARALLEL:
        return None
    key = os.environ.get("PARALLEL_API_KEY", "")
    if not key:
        return None
    return _ParallelClass(api_key=key)


def _parallel_search(query: str, max_results: int = 10) -> list[dict]:
    """Parallel.ai Search API — returns results in same format as DDG."""
    client = _get_parallel_client()
    if not client:
        return []
    try:
        search = client.beta.search(
            objective=f"Find people, journalists, bloggers, influencers related to: {query}",
            search_queries=[query],
            mode="fast",
            excerpts={"max_chars_per_result": 5000},
        )
        results = []
        for r in search.results[:max_results]:
            results.append({
                "url": r.url,
                "title": getattr(r, "title", ""),
                "body": " ".join(getattr(r, "excerpts", []))[:500] if hasattr(r, "excerpts") else "",
                "query": query,
                "engine": "parallel",
            })
        return results
    except Exception as e:
        log.warning("Parallel search '%s' error: %s", query[:40], e)
        return []


def media_phase1_search(jid: str, queries: list[str]) -> list[dict]:
    """Execute all search queries, collect raw results."""
    raw = []
    total = len(queries)
    empty_streak = 0  # track consecutive empty results (rate limit indicator)
    has_parallel = _get_parallel_client() is not None
    if has_parallel:
        _jlog(jid, "[1/7] Parallel.ai подключён — используем как доп. источник")

    for i, query in enumerate(queries):
        _jlog(jid, f"[1/7] Поиск {i+1}/{total}: {query[:60]}...")

        # Text search (DDG)
        results = _ddg_text(query, 15)

        # Track empty results — sign of rate limiting
        if not results:
            empty_streak += 1
            if empty_streak >= 5:
                _jlog(jid, f"[1/7] DDG rate limit detected ({empty_streak} пустых), пауза 30 сек...")
                time.sleep(30)
                empty_streak = 0
        else:
            empty_streak = 0
            raw.extend(results)

        # Parallel.ai Search (additional source, every 3rd query to save credits)
        if has_parallel and i % 3 == 0:
            par_results = _parallel_search(query, 10)
            if par_results:
                raw.extend(par_results)

        # Also news for journalist/media queries
        if any(kw in query.lower() for kw in ["journalist", "reporter", "media", "press",
                                                "журналист", "блогер", "репортаж"]):
            time.sleep(2)
            news = _ddg_news(query, 8)
            if news:
                raw.extend(news)

        # Video search for YouTube queries
        if any(kw in query.lower() for kw in ["youtube", "vlog", "documentary", "video",
                                               "drone", "behind the scenes"]):
            time.sleep(2)
            vids = _ddg_videos(query, 8)
            if vids:
                raw.extend(vids)

        time.sleep(3)  # longer pause to avoid rate limiting

    # Hashtag bonus search
    for tag in HASHTAGS:
        _jlog(jid, f"[1/7] Хештег: {tag}...")
        results = _ddg_text(f'{tag} site:instagram.com OR site:x.com', 5)
        if results:
            raw.extend(results)
        time.sleep(3)

    _jlog(jid, f"[1/7] Собрано {len(raw)} сырых результатов")
    return raw


# ─── Фаза 2: Дедупликация URL + классификация + релевантность ────────────────

_BM_KEYWORDS = [
    "burning man", "burningman", "black rock city", "blackrockcity",
    "black rock desert", "playa", "burner", "burning man project",
    "afrikaburn", "midburn", "nowhere festival", "art car",
    "mutant vehicle", "deep playa", "media mecca", "brc",
    "decompression", "regional burn", "10 principles", "radical inclusion",
    "temple burn", "the man burn", "art installation burning",
    "gift economy", "leave no trace", "radical self-reliance",
    "бёрнинг мэн", "бернинг мэн", "горящий человек",
]


def _is_bm_relevant(r: dict) -> bool:
    """Check if a search result is likely about Burning Man based on URL, title, body."""
    text = " ".join([
        r.get("url", ""),
        r.get("title", ""),
        r.get("body", ""),
        r.get("source", ""),
    ]).lower()
    return any(kw in text for kw in _BM_KEYWORDS)


def media_phase2_dedup(raw: list[dict]) -> list[dict]:
    """Remove duplicate URLs, classify by platform, filter for BM relevance."""
    seen = set()
    unique = []
    skipped = 0
    for r in raw:
        url = r.get("url", "")
        if not url or not url.startswith("http"):
            continue
        norm = _normalize_url(url)
        if norm in seen:
            continue
        seen.add(norm)

        # Pre-filter: skip URLs with no BM relevance in title/body/URL
        if not _is_bm_relevant(r):
            skipped += 1
            continue

        r["platform"] = _classify_platform(url)
        unique.append(r)

    log.info("Phase 2: kept %d relevant, skipped %d irrelevant", len(unique), skipped)
    return unique


# ─── Фаза 3: Извлечение персон из страниц ───────────────────────────────────

def _fetch_page(url: str, timeout: int = 15):
    """Fetch a page's HTML. Returns None on failure."""
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True,
                          headers={"User-Agent": YANDEX_HEADERS["User-Agent"]}) as c:
            resp = c.get(url)
            resp.raise_for_status()
            return resp.text[:50000]  # cap at 50k chars
    except Exception:
        return None


def _extract_author_html(html: str) -> dict:
    """Extract author from HTML using meta tags, JSON-LD, byline regex."""
    result = {"name": "", "url": "", "title": "", "date": ""}

    # Strategy 1: meta tags
    for pattern in [
        r'<meta\s+(?:name|property)\s*=\s*["\'](?:author|article:author)["\']\s+content\s*=\s*["\']([^"\']+)',
        r'<meta\s+content\s*=\s*["\']([^"\']+)["\']\s+(?:name|property)\s*=\s*["\'](?:author|article:author)',
    ]:
        m = re.search(pattern, html, re.I)
        if m:
            result["name"] = m.group(1).strip()
            break

    # Strategy 2: JSON-LD
    if not result["name"]:
        for block in re.findall(r'<script\s+type\s*=\s*["\']application/ld\+json["\']\s*>(.*?)</script>', html, re.DOTALL):
            try:
                data = json.loads(block)
                if isinstance(data, list):
                    data = data[0] if data else {}
                if data.get("@type") in ("Article", "NewsArticle", "BlogPosting",
                                          "ReportageNewsArticle", "WebPage"):
                    author = data.get("author", {})
                    if isinstance(author, dict):
                        result["name"] = author.get("name", "")
                    elif isinstance(author, list) and author:
                        result["name"] = author[0].get("name", "") if isinstance(author[0], dict) else str(author[0])
                    result["title"] = data.get("headline", "")
                    result["date"] = data.get("datePublished", "")
                    if result["name"]:
                        break
            except Exception:
                pass

    # Strategy 3: og:title for social profiles
    if not result["title"]:
        m = re.search(r'<meta\s+property\s*=\s*["\']og:title["\']\s+content\s*=\s*["\']([^"\']+)', html, re.I)
        if m:
            result["title"] = m.group(1).strip()

    # Strategy 4: byline regex
    if not result["name"]:
        m = re.search(r'(?:by|By|BY|Author:|Written by)\s+([A-Z][a-z]+(?: [A-Z][a-z]+){1,3})', html)
        if m:
            result["name"] = m.group(1).strip()

    return result


def _extract_from_social_meta(html: str, url: str) -> dict:
    """Extract person info from social media profile pages via meta tags."""
    result = {"name": "", "bio": "", "platform": _classify_platform(url)}

    # og:title often has the name
    m = re.search(r'<meta\s+(?:property|name)\s*=\s*["\']og:title["\']\s+content\s*=\s*["\']([^"\']+)', html, re.I)
    if m:
        title = m.group(1).strip()
        # Clean up common suffixes
        for suffix in [" on X", " (@", " | Instagram", " | LinkedIn", " on Instagram",
                       " - YouTube", " | Facebook", " | Medium", " | TikTok"]:
            if suffix in title:
                title = title[:title.index(suffix)]
        result["name"] = title.strip()

    # og:description for bio/followers
    m = re.search(r'<meta\s+(?:property|name)\s*=\s*["\']og:description["\']\s+content\s*=\s*["\']([^"\']+)', html, re.I)
    if m:
        result["bio"] = m.group(1).strip()[:300]

    return result


MEDIA_PERSON_EXTRACT_PROMPT = """Analyze this webpage and find the INDIVIDUAL PERSON who created/wrote this Burning Man content.

URL: {url}
Title: {title}
Content (truncated):
{content}

RULES:
- Return ONLY a real person's full name (first name + last name). Example: "John Smith"
- NEVER return a brand name, publication name, organization, website title, or username
- NEVER return generic terms like "Staff Writer", "Editorial Team", "Admin"
- If you cannot identify a specific individual person's real name, return {{"name": ""}}
- The person must have some connection to Burning Man content

Extract:
- name: full name (first + last) of the individual author/creator, or "" if not identifiable
- role: journalist / blogger / photographer / podcaster / youtuber / influencer / filmmaker / author / researcher / artist / other
- bio: 1-2 sentences about this person
- email: if visible (else "")
- social_handles: dict of handles (e.g. {{"twitter": "@handle"}})
- topics: list of BM-related topics they cover

Return JSON only. Default: {{"name": ""}}"""


def _llm_extract_person(client: OpenAI, html: str, url: str, title: str) -> dict:
    """Use LLM to extract person info from HTML when parsing fails."""
    # Strip HTML tags, keep text only
    text = re.sub(r'<script[^>]*>.*?</script>', '', html, flags=re.DOTALL | re.I)
    text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL | re.I)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()[:3000]

    prompt = MEDIA_PERSON_EXTRACT_PROMPT.format(url=url, title=title, content=text)
    try:
        r = client.chat.completions.create(
            model=MODEL, temperature=0.1, max_tokens=300,
            messages=[
                {"role": "system", "content": "Return only valid JSON."},
                {"role": "user", "content": prompt},
            ],
        )
        raw = r.choices[0].message.content.strip()
        raw = re.sub(r"^```[a-z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw)
        return json.loads(raw.strip())
    except Exception:
        return {"name": ""}


_SKIP_NAMES = [
    "burning man", "black rock", "404", "page not found", "error",
    "sign in", "log in", "cookie", "privacy", "terms", "youtube",
    "linkedin", "instagram", "facebook", "twitter", "reddit", "tiktok",
    "wikipedia", "admin", "editor", "wordpress", "rank math",
    "slider revolution", "download", "subscribe", "newsletter",
    "home page", "homepage", "about us", "contact us", "menu",
    "http://", "https://", ".com", ".org", ".net", ".ru",
    "offres d'emploi", "connexion", "s'identifier", "learning",
    "topic start", "video comment", "currency", "convert",
    "google", "amazon", "pinterest", "tumblr", "medium", "substack",
    "the guardian", "the new york times", "the washington post",
    "bbc news", "cnn", "reuters", "associated press", "ap news",
    "huffpost", "buzzfeed", "vice news", "rolling stone", "vogue",
    "vanity fair", "esquire", "wired", "forbes", "techcrunch",
    "business insider", "fast company", "the atlantic", "salon",
    "vox media", "national geographic", "new yorker", "gq",
    "search results", "page title", "untitled", "not found",
    "access denied", "forbidden", "loading", "please wait",
    "javascript", "enable cookies", "captcha", "verify",
    "podcast", "channel", "playlist", "category", "archive",
    "tag:", "topic:", "section:", "department",
]


def _is_valid_person_name(name: str) -> bool:
    """Strict validation: is this likely a real person's name?"""
    if not name or len(name) < 4 or len(name) > 60:
        return False
    low = name.lower().strip()
    # Must contain a space (first + last name)
    if " " not in name.strip():
        return False
    # No URLs
    if name.startswith("http") or "www." in low:
        return False
    # No special characters that don't belong in names
    if any(c in name for c in "{}[]<>|\\@#$%^&*()+=~`"):
        return False
    # Skip known non-person strings
    if any(skip in low for skip in _SKIP_NAMES):
        return False
    # Must have at least 2 words, each starting with a letter
    words = name.strip().split()
    if len(words) < 2:
        return False
    # Each word should start with a letter (allow unicode letters)
    for w in words:
        if not w[0].isalpha():
            return False
    # Reject if too many words (probably a title/sentence)
    if len(words) > 5:
        return False
    # Reject all-lowercase (likely a tag or generic term)
    if name == name.lower() and not any(c for c in name if c.isalpha() and c.isupper()):
        return False
    return True


def media_phase3_extract(jid: str, results: list[dict], client: OpenAI) -> list[dict]:
    """Fetch each URL and extract person information."""
    persons = []
    total = len(results)
    batch_size = min(total, 300)  # cap fetches

    for i, result in enumerate(results[:batch_size]):
        if i % 20 == 0:
            _jlog(jid, f"[3/7] Извлечение персон {i+1}/{batch_size}...")

        url = result["url"]
        platform = result["platform"]

        html = _fetch_page(url)
        if not html:
            continue

        # Try HTML parsing first
        if platform in ("twitter", "instagram", "linkedin", "facebook",
                        "tiktok", "threads", "vk", "telegram", "youtube"):
            info = _extract_from_social_meta(html, url)
        else:
            info = _extract_author_html(html)

        name = info.get("name", "").strip()

        if _is_valid_person_name(name):
            persons.append({
                "name": name,
                "bio": info.get("bio", ""),
                "platform": platform,
                "sample_url": url,
                "title": result.get("title", info.get("title", "")),
                "date": info.get("date", result.get("date", "")),
                "source_query": result.get("query", ""),
                "engine": result.get("engine", ""),
            })
            continue

        # Fallback: LLM extraction (every 2nd URL to balance cost/coverage)
        if i % 2 == 0:
            info = _llm_extract_person(client, html, url, result.get("title", ""))
            name = info.get("name", "").strip()
            if _is_valid_person_name(name):
                persons.append({
                    "name": name,
                    "role": info.get("role", ""),
                    "bio": info.get("bio", ""),
                    "email": info.get("email", ""),
                    "social_handles": info.get("social_handles", {}),
                    "topics": info.get("topics", []),
                    "platform": platform,
                    "sample_url": url,
                    "title": result.get("title", ""),
                    "source_query": result.get("query", ""),
                    "engine": result.get("engine", ""),
                })

        time.sleep(0.3)

    _jlog(jid, f"[3/7] Извлечено {len(persons)} записей о персонах")
    return persons


# ─── Фаза 4: Дедупликация персон ────────────────────────────────────────────

def media_phase4_dedup(jid: str, persons_raw: list[dict]) -> list[dict]:
    """Merge records for the same person."""
    groups: dict[str, list[dict]] = {}
    for p in persons_raw:
        key = _normalize_name(p.get("name", ""))
        if not key or len(key) < 3:
            continue
        if key not in groups:
            groups[key] = []
        groups[key].append(p)

    merged = []
    for key, group in groups.items():
        # Pick most common name spelling
        names = [g["name"] for g in group]
        best_name = max(set(names), key=names.count)

        m = {
            "full_name": best_name,
            "roles": list(set(g.get("role", "") for g in group if g.get("role"))),
            "platforms": list(set(g.get("platform", "") for g in group)),
            "sample_urls": list(set(g.get("sample_url", "") for g in group if g.get("sample_url")))[:5],
            "emails": list(set(g.get("email", "") for g in group if g.get("email"))),
            "handles": {},
            "topics": [],
            "bio": "",
            "discovery_count": len(group),
        }

        # Merge handles, topics, bio
        for g in group:
            if g.get("social_handles") and isinstance(g["social_handles"], dict):
                m["handles"].update(g["social_handles"])
            if g.get("topics") and isinstance(g["topics"], list):
                m["topics"].extend(g["topics"])
            if g.get("bio") and len(g.get("bio", "")) > len(m["bio"]):
                m["bio"] = g["bio"]

        m["topics"] = list(set(m["topics"]))[:10]
        merged.append(m)

    _jlog(jid, f"[4/7] После дедупликации: {len(merged)} уникальных персон (из {len(persons_raw)} записей)")
    return merged


# ─── Фаза 5: LLM валидация и скоринг ────────────────────────────────────────

MEDIA_VALIDATE_PROMPT = """Evaluate whether "{name}" is a real person who creates content about Burning Man.

Data collected:
- Roles: {roles}
- Platforms: {platforms}
- URLs: {urls}
- Bio: {bio}
- Found {count} time(s).

VERIFIED CHECK:
- verified=true if the name looks like a real person's name (first + last name) and they have some
  connection to Burning Man content (wrote articles, took photos, made videos, etc.)
- verified=false ONLY if it's clearly NOT a person: a brand name, organization, website title,
  generic term, or clearly fictional/placeholder name.
- When in doubt (name looks like a real person but you're not 100% sure), set verified=true.

SCORING (for all entries):

1. RELEVANCE (0.0-1.0): Connection to Burning Man?
   0.8-1.0 = dedicated BM coverage, writes/photographs annually
   0.5-0.7 = covers BM regularly among other topics
   0.3-0.4 = mentioned/covered BM a few times
   0.1-0.2 = tangential

2. INFLUENCE (0.0-1.0): Media reach?
   0.8-1.0 = major publication, 100K+ audience
   0.5-0.7 = mid-tier, 10K-100K
   0.2-0.4 = small blog/channel
   0.1 = minimal

3. ROLE: journalist / blogger / photographer / podcaster / youtuber / influencer / filmmaker / author / researcher / artist / other

Return JSON:
{{"relevance": 0.5, "influence": 0.3, "verified": true, "role": "journalist", "summary": "brief description"}}"""


def media_phase5_score(jid: str, persons: list[dict], client: OpenAI) -> list[dict]:
    """LLM validation and scoring."""
    total = len(persons)
    scored = []

    for i, person in enumerate(persons):
        if i % 10 == 0:
            _jlog(jid, f"[5/7] Скоринг {i+1}/{total}...")

        prompt = MEDIA_VALIDATE_PROMPT.format(
            name=person["full_name"],
            roles=", ".join(person.get("roles", [])) or "unknown",
            platforms=", ".join(person.get("platforms", [])),
            urls="\n".join(person.get("sample_urls", [])[:3]),
            bio=person.get("bio", "")[:200],
            count=person.get("discovery_count", 1),
        )

        try:
            r = client.chat.completions.create(
                model=MODEL, temperature=0.1, max_tokens=200,
                messages=[
                    {"role": "system", "content": "Return only valid JSON."},
                    {"role": "user", "content": prompt},
                ],
            )
            raw = r.choices[0].message.content.strip()
            raw = re.sub(r"^```[a-z]*\n?", "", raw)
            raw = re.sub(r"\n?```$", "", raw)
            scores = json.loads(raw.strip())

            person["relevance_score"] = min(1.0, max(0.0, float(scores.get("relevance", 0))))
            person["influence_score"] = min(1.0, max(0.0, float(scores.get("influence", 0))))
            person["verified"] = bool(scores.get("verified", False))
            person["primary_role"] = scores.get("role", "unknown")
            person["summary"] = scores.get("summary", "")

        except Exception:
            person["relevance_score"] = 0.3
            person["influence_score"] = 0.1
            person["verified"] = False
            person["primary_role"] = "unknown"
            person["summary"] = ""

        scored.append(person)
        time.sleep(0.2)

    # Filter verified only, sort by combined score
    scored = [p for p in scored if p.get("verified", False)]
    scored.sort(key=lambda p: p["relevance_score"] * 0.6 + p["influence_score"] * 0.4, reverse=True)

    _jlog(jid, f"[5/7] Верифицировано: {len(scored)} персон")
    return scored


# ─── Фаза 6: Обогащение (audience size) ─────────────────────────────────────

def media_phase6_enrich(jid: str, persons: list[dict]) -> list[dict]:
    """Fetch profile pages for top persons to get audience metrics."""
    top_n = min(50, len(persons))
    _jlog(jid, f"[6/7] Обогащение топ-{top_n} персон...")

    for person in persons[:top_n]:
        audience = {}
        for url in person.get("sample_urls", [])[:2]:
            html = _fetch_page(url, timeout=10)
            if not html:
                continue

            platform = _classify_platform(url)

            if platform == "youtube":
                m = re.search(r'"subscriberCountText"[^}]*?"simpleText"\s*:\s*"([\d.]+[KMB]?)\s*subscriber', html, re.I)
                if m:
                    audience["youtube_subs"] = m.group(1)

            elif platform == "instagram":
                m = re.search(r'content="([\d,.]+[KMB]?)\s*Follower', html, re.I)
                if m:
                    audience["instagram_followers"] = m.group(1)

            elif platform == "twitter":
                m = re.search(r'"followers_count"\s*:\s*(\d+)', html)
                if m:
                    audience["twitter_followers"] = int(m.group(1))

            elif platform == "medium":
                m = re.search(r'"usersFollowedByCount"\s*:\s*(\d+)', html)
                if m:
                    audience["medium_followers"] = int(m.group(1))

            time.sleep(0.3)

        if audience:
            person["audience_size"] = audience

    return persons


# ─── Фаза 7: Генерация выходных файлов ──────────────────────────────────────

def media_phase7_output(jid: str, persons: list[dict]) -> str:
    """Generate JSON and CSV output files."""
    out_dir = MEDIA_OUTPUT_DIR / f"media_{jid}"
    out_dir.mkdir(parents=True, exist_ok=True)

    # JSON
    with open(out_dir / "results.json", "w", encoding="utf-8") as f:
        json.dump(persons, f, ensure_ascii=False, indent=2)

    # CSV
    with open(out_dir / "results.csv", "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "Name", "Role", "Platforms", "Email", "Social Handles",
            "Audience Size", "Relevance", "Influence", "Topics",
            "Sample URLs", "Bio/Summary", "Found Times"
        ])
        for p in persons:
            writer.writerow([
                p.get("full_name", ""),
                p.get("primary_role", ""),
                "; ".join(p.get("platforms", [])),
                "; ".join(p.get("emails", [])),
                json.dumps(p.get("handles", {}), ensure_ascii=False) if p.get("handles") else "",
                json.dumps(p.get("audience_size", {}), ensure_ascii=False) if p.get("audience_size") else "",
                f"{p.get('relevance_score', 0):.2f}",
                f"{p.get('influence_score', 0):.2f}",
                "; ".join(p.get("topics", [])),
                "; ".join(p.get("sample_urls", [])[:3]),
                p.get("summary", "") or p.get("bio", ""),
                p.get("discovery_count", 1),
            ])

    _jlog(jid, f"[7/7] Сохранено: {out_dir / 'results.json'} и results.csv")
    return str(out_dir)


# ─── Основной пайплайн Media Discovery ──────────────────────────────────────

def run_media_pipeline(jid: str, config: dict):
    """Full media discovery pipeline."""
    job = _jobs[jid]
    try:
        client = get_client()

        # Build query list based on config
        queries = []
        if config.get("direct", True):
            queries += DIRECT_QUERIES_EN + DIRECT_QUERIES_RU
        if config.get("media_sites", True):
            queries += SITE_QUERIES
        if config.get("social", True):
            queries += SOCIAL_QUERIES
        if config.get("youtube", True):
            queries += YOUTUBE_QUERIES
        if config.get("podcasts", True):
            queries += PODCAST_QUERIES
        if config.get("blogs", True):
            queries += BLOG_QUERIES
        if config.get("bm_org", True):
            queries += BM_ORG_QUERIES
        if config.get("photo", True):
            queries += PHOTO_QUERIES
        if config.get("russian", True):
            queries += RU_QUERIES
        if config.get("books_academic", True):
            queries += BOOK_ACADEMIC_QUERIES
        if config.get("film", True):
            queries += FILM_QUERIES
        if config.get("speakers", True):
            queries += SPEAKER_QUERIES
        if config.get("related", True):
            queries += RELATED_QUERIES
        if config.get("misc", True):
            queries += MISC_QUERIES

        # Add custom queries from user
        custom = config.get("custom_queries", "")
        if custom:
            for line in custom.strip().splitlines():
                line = line.strip()
                if line:
                    queries.append(line)

        if not queries:
            queries = ALL_MEDIA_QUERIES

        job["total_queries"] = len(queries)
        _jlog(jid, f"Запуск Media Discovery: {len(queries)} запросов")

        # Phase 1: Mass search
        raw = media_phase1_search(jid, queries)

        # Phase 2: Dedup URLs + relevance filter
        _jlog(jid, f"[2/7] Дедупликация URL + фильтр релевантности...")
        unique = media_phase2_dedup(raw)
        _jlog(jid, f"[2/7] Релевантных URL: {len(unique)} (из ~{len(raw)} сырых)")

        # Phase 3: Extract persons
        persons_raw = media_phase3_extract(jid, unique, client)

        # Phase 4: Dedup persons
        persons_merged = media_phase4_dedup(jid, persons_raw)

        # Save intermediate data for debugging
        debug_dir = MEDIA_OUTPUT_DIR / f"media_{jid}"
        debug_dir.mkdir(parents=True, exist_ok=True)
        with open(debug_dir / "debug_phase4_merged.json", "w", encoding="utf-8") as f:
            json.dump(persons_merged, f, ensure_ascii=False, indent=2)

        # Phase 5: LLM scoring
        persons_scored = media_phase5_score(jid, persons_merged, client)

        # Phase 6: Enrich audience
        persons_enriched = media_phase6_enrich(jid, persons_scored)

        # Phase 7: Output
        out_path = media_phase7_output(jid, persons_enriched)

        job["status"] = "done"
        job["results"] = persons_enriched
        job["output_path"] = out_path
        _jlog(jid, f"Готово! Найдено {len(persons_enriched)} верифицированных персон.")
        _jlog(jid, f"Результаты: {out_path}")

    except Exception as e:
        job["status"] = "error"
        job["log"].append(f"Ошибка: {e}")
        log.exception("Media pipeline error")


# ═══════════════════════════════════════════════════════════════════════════════
# ─── 6. Веб-интерфейс ────────────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Objects Foto</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       background: #f5f5f5; color: #222; }
.wrap { max-width: 900px; margin: 0 auto; padding: 32px 16px; }
h1 { font-size: 24px; font-weight: 700; margin-bottom: 4px; }
.sub { color: #666; font-size: 14px; margin-bottom: 28px; }
textarea { width: 100%; height: 130px; padding: 12px; border: 1.5px solid #ddd;
           border-radius: 10px; font-size: 15px; resize: vertical;
           font-family: inherit; outline: none; }
textarea:focus { border-color: #3b82f6; }
button { margin-top: 12px; padding: 12px 28px; background: #3b82f6;
         color: #fff; border: none; border-radius: 8px; font-size: 15px;
         font-weight: 600; cursor: pointer; }
button:hover { background: #2563eb; }
button:disabled { background: #93c5fd; cursor: default; }
#log-box { margin-top: 24px; background: #1e1e1e; color: #d4d4d4;
           border-radius: 10px; padding: 16px; font-size: 13px;
           font-family: monospace; min-height: 60px; max-height: 220px;
           overflow-y: auto; display: none; white-space: pre-wrap; }
#results { margin-top: 28px; display: grid;
           grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 16px; }
.card { background: #fff; border-radius: 12px; overflow: hidden;
        box-shadow: 0 2px 8px rgba(0,0,0,.08); }
.card img { width: 100%; aspect-ratio: 4/3; object-fit: cover; display: block; }
.card-label { padding: 10px 14px; font-weight: 600; font-size: 14px; }
.spinner { display: inline-block; width: 16px; height: 16px;
           border: 2px solid #ddd; border-top-color: #3b82f6;
           border-radius: 50%; animation: spin .7s linear infinite; vertical-align: middle; }
@keyframes spin { to { transform: rotate(360deg); } }
</style>
</head>
<body>
<div class="wrap">
  <div style="margin-bottom:20px; font-size:14px;">
    <a href="/" style="color:#3b82f6; font-weight:600; margin-right:16px;">Objects Foto</a>
    <a href="/media" style="color:#3b82f6; margin-right:16px;">Media Discovery</a>
    <a href="/contacts" style="color:#3b82f6;">Contact Finder</a>
  </div>
  <h1>Objects Foto</h1>
  <p class="sub">Вставь описание инфраструктуры — получишь фотографии заведений</p>

  <textarea id="txt" placeholder="Рядом расположены фитнес-клуб NEF Дубровка и DDX Fitness Мозаика..."></textarea>
  <br>
  <button id="btn" onclick="start()">Найти фотографии</button>

  <div id="log-box"></div>

  <div id="top-section" style="display:none; margin-top:32px;">
    <div style="font-size:12px; font-weight:700; color:#888; letter-spacing:.1em; text-transform:uppercase; margin-bottom:14px;">⭐ Лучшие фотографии</div>
    <div id="top-photos" style="display:grid; grid-template-columns:1fr 1fr; gap:16px;"></div>
  </div>
</div>

<script>
let _poll = null;

async function start() {
  const txt = document.getElementById('txt').value.trim();
  if (!txt) return;

  document.getElementById('btn').disabled = true;
  document.getElementById('btn').innerHTML = '<span class="spinner"></span> Обрабатываю...';
  document.getElementById('top-section').style.display = 'none';
  document.getElementById('top-photos').innerHTML = '';
  const logBox = document.getElementById('log-box');
  logBox.style.display = 'block';
  logBox.textContent = 'Запускаю...\n';

  const form = new FormData();
  form.append('text', txt);
  const r = await fetch('/process', {method:'POST', body: form});
  const {job_id} = await r.json();

  let lastLen = 0;
  _poll = setInterval(async () => {
    const s = await (await fetch('/status/' + job_id)).json();

    // append new log lines
    const newLines = s.log.slice(lastLen);
    if (newLines.length) {
      logBox.textContent += newLines.join('\n') + '\n';
      logBox.scrollTop = logBox.scrollHeight;
      lastLen = s.log.length;
    }

    if (s.status === 'done' || s.status === 'error') {
      clearInterval(_poll);
      document.getElementById('btn').disabled = false;
      document.getElementById('btn').textContent = 'Найти фотографии';

      if (s.status === 'done' && s.results && s.results.length > 0) {
        // Приоритет: точное соответствие > вывеска > достоверность > красота
        const sorted = [...s.results].sort((a, b) =>
          (b.matches || 0) - (a.matches || 0)
          || (b.name_visible || 0) - (a.name_visible || 0)
          || (b.conf || 0) - (a.conf || 0)
          || (b.beauty || 0) - (a.beauty || 0));
        // Выбираем 2 фото из РАЗНЫХ категорий (сфер деятельности), если возможно
        let top2 = [];
        if (sorted.length > 0) {
          top2.push(sorted[0]);
          const diffCat = sorted.slice(1).find(r => r.category !== sorted[0].category);
          top2.push(diffCat || sorted[1] || sorted[0]);
        }
        const topSection = document.getElementById('top-section');
        const topPhotos = document.getElementById('top-photos');
        topSection.style.display = 'block';
        top2.forEach(item => {
          const card = document.createElement('div');
          card.className = 'card';
          card.innerHTML = `<img src="/img/${item.job_id}/${item.filename}.jpg" loading="lazy">
                            <div class="card-label">${item.name} <span style="color:#f59e0b; font-weight:400">★ ${item.beauty}/10</span></div>`;
          topPhotos.appendChild(card);
        });
      }
    }
  }, 1500);
}
</script>
</body>
</html>"""

app = FastAPI()

@app.get("/", response_class=HTMLResponse)
def index():
    return HTML

@app.post("/process")
def process(text: str = Form(...)):
    jid = _new_job()
    threading.Thread(target=run_pipeline, args=(jid, text), daemon=True).start()
    return {"job_id": jid}

@app.get("/status/{jid}")
def status(jid: str):
    return _jobs.get(jid, {"status": "not_found"})

@app.get("/img/{jid}/{filename}")
def get_image(jid: str, filename: str):
    job = _jobs.get(jid, {})
    folder = job.get("folder", jid)
    path = OUTPUT_DIR / folder / filename
    if not path.exists():
        return Response(status_code=404)
    return Response(content=path.read_bytes(), media_type="image/jpeg")


# ─── Media Discovery: UI и роуты ────────────────────────────────────────────

MEDIA_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>BM Media Discovery</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       background: #0f0f0f; color: #e0e0e0; }
.wrap { max-width: 1100px; margin: 0 auto; padding: 32px 16px; }
h1 { font-size: 26px; font-weight: 700; margin-bottom: 4px; color: #ff6b35; }
.sub { color: #888; font-size: 14px; margin-bottom: 24px; }
a { color: #ff6b35; text-decoration: none; }
a:hover { text-decoration: underline; }

/* Channels grid */
.channels { display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
            gap: 8px; margin-bottom: 20px; }
.ch-item { display: flex; align-items: center; gap: 6px; font-size: 13px; }
.ch-item input { accent-color: #ff6b35; }

/* Custom queries */
textarea { width: 100%; height: 80px; padding: 10px; border: 1px solid #333;
           border-radius: 8px; font-size: 13px; resize: vertical;
           font-family: monospace; background: #1a1a1a; color: #ddd; outline: none; }
textarea:focus { border-color: #ff6b35; }
.hint { font-size: 12px; color: #666; margin-top: 4px; margin-bottom: 16px; }

button { padding: 12px 32px; background: #ff6b35; color: #fff; border: none;
         border-radius: 8px; font-size: 15px; font-weight: 600; cursor: pointer; }
button:hover { background: #e55a2b; }
button:disabled { background: #664428; cursor: default; }

#log-box { margin-top: 20px; background: #111; color: #aaa; border: 1px solid #222;
           border-radius: 8px; padding: 14px; font-size: 12px;
           font-family: monospace; min-height: 50px; max-height: 300px;
           overflow-y: auto; display: none; white-space: pre-wrap; }

/* Results table */
#results-section { margin-top: 28px; display: none; }
.stats { display: flex; gap: 20px; margin-bottom: 16px; flex-wrap: wrap; }
.stat-card { background: #1a1a1a; border: 1px solid #333; border-radius: 10px;
             padding: 14px 20px; min-width: 120px; }
.stat-num { font-size: 28px; font-weight: 700; color: #ff6b35; }
.stat-label { font-size: 12px; color: #888; margin-top: 2px; }

.export-btns { margin-bottom: 16px; display: flex; gap: 10px; }
.export-btns button { padding: 8px 16px; font-size: 13px; background: #333; }
.export-btns button:hover { background: #444; }

table { width: 100%; border-collapse: collapse; font-size: 13px; }
th { background: #1a1a1a; padding: 10px 8px; text-align: left; font-weight: 600;
     color: #ff6b35; border-bottom: 2px solid #333; cursor: pointer; user-select: none; }
th:hover { color: #ff8855; }
td { padding: 8px; border-bottom: 1px solid #222; vertical-align: top; }
tr:hover { background: #1a1a1a; }
.score { display: inline-block; padding: 2px 8px; border-radius: 4px;
         font-weight: 600; font-size: 12px; }
.score-high { background: #1a4d2e; color: #4ade80; }
.score-mid { background: #4d3d1a; color: #fbbf24; }
.score-low { background: #4d1a1a; color: #f87171; }
.role-tag { display: inline-block; padding: 2px 8px; border-radius: 4px;
            font-size: 11px; background: #2a2a3a; color: #a0a0ff; margin: 1px; }
.platform-tag { display: inline-block; padding: 2px 6px; border-radius: 4px;
                font-size: 11px; background: #1a2a2a; color: #80d0d0; margin: 1px; }
.spinner { display: inline-block; width: 16px; height: 16px;
           border: 2px solid #444; border-top-color: #ff6b35;
           border-radius: 50%; animation: spin .7s linear infinite; vertical-align: middle; }
@keyframes spin { to { transform: rotate(360deg); } }
</style>
</head>
<body>
<div class="wrap">
  <div style="margin-bottom:20px; font-size:14px;">
    <a href="/">Objects Foto</a>&nbsp;&nbsp;
    <a href="/media" style="color:#fff; font-weight:600;">Media Discovery</a>&nbsp;&nbsp;
    <a href="/contacts">Contact Finder</a>
  </div>
  <h1>BM Media Discovery</h1>
  <p class="sub">Поиск журналистов, блогеров, инфлюенсеров, подкастеров — все, кто пишет о Burning Man</p>

  <div style="font-size:13px; font-weight:600; color:#aaa; margin-bottom:8px;">Каналы поиска:</div>
  <div class="channels">
    <label class="ch-item"><input type="checkbox" name="ch" value="direct" checked> Прямые запросы</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="media_sites" checked> СМИ (40 изданий)</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="social" checked> Соцсети</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="youtube" checked> YouTube</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="podcasts" checked> Подкасты</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="blogs" checked> Блоги</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="bm_org" checked> BM Organization</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="photo" checked> Фото-платформы</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="russian" checked> Русскоязычные</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="books_academic" checked> Книги / Академия</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="film" checked> Кино / Документалистика</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="speakers" checked> Спикеры</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="related" checked> Смежные темы</label>
    <label class="ch-item"><input type="checkbox" name="ch" value="misc" checked> Прочие</label>
  </div>

  <textarea id="custom" placeholder="Дополнительные поисковые запросы (по одному на строку)..."></textarea>
  <div class="hint">Можно добавить свои запросы, например: "Burning Man" site:mysite.com journalist</div>

  <button id="btn" onclick="startMedia()">Начать поиск</button>

  <div id="log-box"></div>

  <div id="results-section">
    <div class="stats">
      <div class="stat-card"><div class="stat-num" id="stat-total">0</div><div class="stat-label">Найдено</div></div>
      <div class="stat-card"><div class="stat-num" id="stat-journalists">0</div><div class="stat-label">Журналисты</div></div>
      <div class="stat-card"><div class="stat-num" id="stat-bloggers">0</div><div class="stat-label">Блогеры</div></div>
      <div class="stat-card"><div class="stat-num" id="stat-other">0</div><div class="stat-label">Другие</div></div>
    </div>
    <div class="export-btns">
      <button onclick="downloadFile('json')">Скачать JSON</button>
      <button onclick="downloadFile('csv')">Скачать CSV</button>
    </div>
    <table>
      <thead><tr>
        <th onclick="sortTable(0)">#</th>
        <th onclick="sortTable(1)">Имя</th>
        <th onclick="sortTable(2)">Роль</th>
        <th onclick="sortTable(3)">Платформы</th>
        <th onclick="sortTable(4)">Релевантность</th>
        <th onclick="sortTable(5)">Влиятельность</th>
        <th>Описание</th>
      </tr></thead>
      <tbody id="results-body"></tbody>
    </table>
  </div>
</div>

<script>
let _mediaPoll = null;
let _mediaJobId = null;
let _mediaResults = [];

function scoreClass(v) {
  if (v >= 0.7) return 'score-high';
  if (v >= 0.4) return 'score-mid';
  return 'score-low';
}

async function startMedia() {
  const btn = document.getElementById('btn');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> Поиск запущен...';
  document.getElementById('results-section').style.display = 'none';

  const logBox = document.getElementById('log-box');
  logBox.style.display = 'block';
  logBox.textContent = 'Запускаю...\n';

  // Collect config
  const channels = {};
  document.querySelectorAll('input[name="ch"]').forEach(cb => {
    channels[cb.value] = cb.checked;
  });
  channels.custom_queries = document.getElementById('custom').value;

  const r = await fetch('/media/start', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(channels)
  });
  const {job_id} = await r.json();
  _mediaJobId = job_id;

  let lastLen = 0;
  _mediaPoll = setInterval(async () => {
    const s = await (await fetch('/media/status/' + job_id)).json();

    const newLines = s.log.slice(lastLen);
    if (newLines.length) {
      logBox.textContent += newLines.join('\n') + '\n';
      logBox.scrollTop = logBox.scrollHeight;
      lastLen = s.log.length;
    }

    if (s.status === 'done' || s.status === 'error') {
      clearInterval(_mediaPoll);
      btn.disabled = false;
      btn.textContent = 'Начать поиск';

      if (s.status === 'done' && s.results && s.results.length > 0) {
        _mediaResults = s.results;
        renderResults(s.results);
      }
    }
  }, 2000);
}

function renderResults(results) {
  const section = document.getElementById('results-section');
  section.style.display = 'block';

  // Stats
  document.getElementById('stat-total').textContent = results.length;
  document.getElementById('stat-journalists').textContent =
    results.filter(r => ['journalist', 'reporter', 'correspondent', 'editor'].includes(r.primary_role)).length;
  document.getElementById('stat-bloggers').textContent =
    results.filter(r => ['blogger', 'influencer', 'youtuber', 'podcaster'].includes(r.primary_role)).length;
  document.getElementById('stat-other').textContent =
    results.filter(r => !['journalist','reporter','correspondent','editor','blogger','influencer','youtuber','podcaster'].includes(r.primary_role)).length;

  // Table
  const tbody = document.getElementById('results-body');
  tbody.innerHTML = '';
  results.forEach((p, i) => {
    const tr = document.createElement('tr');
    const platforms = (p.platforms || []).map(pl => `<span class="platform-tag">${pl}</span>`).join(' ');
    const relScore = (p.relevance_score || 0).toFixed(2);
    const infScore = (p.influence_score || 0).toFixed(2);
    const urls = (p.sample_urls || []).slice(0, 2).map(u => `<a href="${u}" target="_blank">${new URL(u).hostname}</a>`).join(', ');
    tr.innerHTML = `
      <td>${i+1}</td>
      <td><strong>${p.full_name || ''}</strong>${urls ? '<br><small>' + urls + '</small>' : ''}</td>
      <td><span class="role-tag">${p.primary_role || '?'}</span></td>
      <td>${platforms}</td>
      <td><span class="score ${scoreClass(p.relevance_score)}">${relScore}</span></td>
      <td><span class="score ${scoreClass(p.influence_score)}">${infScore}</span></td>
      <td><small>${(p.summary || p.bio || '').substring(0, 120)}</small></td>
    `;
    tbody.appendChild(tr);
  });
}

function sortTable(col) {
  const keys = ['_idx', 'full_name', 'primary_role', 'platforms', 'relevance_score', 'influence_score', 'summary'];
  const key = keys[col];
  if (key === '_idx') { renderResults(_mediaResults); return; }
  const sorted = [..._mediaResults].sort((a, b) => {
    const va = typeof a[key] === 'number' ? a[key] : String(a[key] || '').toLowerCase();
    const vb = typeof b[key] === 'number' ? b[key] : String(b[key] || '').toLowerCase();
    if (typeof va === 'number') return vb - va;
    return va < vb ? -1 : va > vb ? 1 : 0;
  });
  renderResults(sorted);
}

function downloadFile(type) {
  if (!_mediaJobId) return;
  const url = `/media/download/${_mediaJobId}/${type}`;
  window.open(url, '_blank');
}
</script>
</body>
</html>"""


@app.get("/media", response_class=HTMLResponse)
def media_page():
    return MEDIA_HTML


@app.post("/media/start")
async def media_start(request: Request):
    try:
        config = await request.json()
    except Exception:
        config = {}
    jid = _new_job()
    threading.Thread(target=run_media_pipeline, args=(jid, config), daemon=True).start()
    return {"job_id": jid}


@app.get("/media/status/{jid}")
def media_status(jid: str):
    job = _jobs.get(jid, {"status": "not_found"})
    # Serialize results for JSON response (strip large fields)
    result = {
        "status": job.get("status"),
        "log": job.get("log", []),
        "results": [],
    }
    for p in job.get("results", []):
        result["results"].append({
            "full_name": p.get("full_name", ""),
            "primary_role": p.get("primary_role", ""),
            "platforms": p.get("platforms", []),
            "relevance_score": p.get("relevance_score", 0),
            "influence_score": p.get("influence_score", 0),
            "summary": p.get("summary", ""),
            "bio": p.get("bio", ""),
            "sample_urls": p.get("sample_urls", [])[:3],
            "emails": p.get("emails", []),
            "handles": p.get("handles", {}),
            "audience_size": p.get("audience_size", {}),
            "discovery_count": p.get("discovery_count", 1),
        })
    return result


@app.get("/media/download/{jid}/{filetype}")
def media_download(jid: str, filetype: str):
    out_dir = MEDIA_OUTPUT_DIR / f"media_{jid}"
    if filetype == "json":
        path = out_dir / "results.json"
        if path.exists():
            return Response(content=path.read_bytes(), media_type="application/json",
                           headers={"Content-Disposition": f"attachment; filename=bm_media_{jid}.json"})
    elif filetype == "csv":
        path = out_dir / "results.csv"
        if path.exists():
            return Response(content=path.read_bytes(), media_type="text/csv",
                           headers={"Content-Disposition": f"attachment; filename=bm_media_{jid}.csv"})
    return Response(status_code=404)


# ═══════════════════════════════════════════════════════════════════════════════
# ─── CONTACTS: Поиск контактов людей через Parallel.ai FindAll ───────────────
# ═══════════════════════════════════════════════════════════════════════════════

CONTACTS_OUTPUT_DIR = Path("./output")


def run_contacts_pipeline(jid: str, query: str):
    """FindAll pipeline: find people matching user query via Parallel.ai."""
    job = _jobs[jid]
    try:
        client = _get_parallel_client()
        if not client:
            job["status"] = "error"
            _jlog(jid, "Ошибка: PARALLEL_API_KEY не задан в .env")
            return

        # Step 1: Create FindAll run
        _jlog(jid, "[1/4] Создаю задачу FindAll...")
        headers = {
            "Content-Type": "application/json",
            "x-api-key": os.environ["PARALLEL_API_KEY"],
            "parallel-beta": "findall-2025-09-15",
        }

        # First ingest to get schema
        _jlog(jid, "[1/4] Анализирую запрос...")
        ingest_resp = httpx.post(
            "https://api.parallel.ai/v1beta/findall/ingest",
            headers=headers,
            json={"objective": query},
            timeout=30,
        )
        ingest_resp.raise_for_status()
        ingest_data = ingest_resp.json()
        _jlog(jid, f"[1/4] Схема готова: {json.dumps(ingest_data.get('entity_type', 'people'), ensure_ascii=False)}")

        # Step 2: Start FindAll run
        _jlog(jid, "[2/4] Запускаю поиск...")
        run_payload = {
            "objective": query,
            "entity_type": ingest_data.get("entity_type", "people"),
            "generator": "core",
            "match_limit": 50,
        }
        if "match_conditions" in ingest_data:
            run_payload["match_conditions"] = ingest_data["match_conditions"]

        run_resp = httpx.post(
            "https://api.parallel.ai/v1beta/findall/runs",
            headers=headers,
            json=run_payload,
            timeout=30,
        )
        run_resp.raise_for_status()
        run_data = run_resp.json()
        findall_id = run_data.get("findall_id") or run_data.get("id", "")
        _jlog(jid, f"[2/4] Задача создана: {findall_id}")

        # Step 3: Poll for completion
        _jlog(jid, "[3/4] Ожидаю результаты...")
        for attempt in range(120):  # max ~10 min
            time.sleep(5)
            status_resp = httpx.get(
                f"https://api.parallel.ai/v1beta/findall/runs/{findall_id}",
                headers=headers,
                timeout=15,
            )
            status_resp.raise_for_status()
            status_data = status_resp.json()
            st = status_data.get("status", "")
            matched = status_data.get("matched_count", status_data.get("results_count", 0))
            _jlog(jid, f"[3/4] Статус: {st}, найдено: {matched}")

            if st in ("completed", "done", "finished"):
                break
            if st in ("failed", "error", "cancelled"):
                job["status"] = "error"
                _jlog(jid, f"[3/4] Ошибка FindAll: {st}")
                return
        else:
            job["status"] = "error"
            _jlog(jid, "[3/4] Таймаут — задача не завершилась за 10 мин")
            return

        # Step 4: Fetch results
        _jlog(jid, "[4/4] Загружаю результаты...")
        result_resp = httpx.get(
            f"https://api.parallel.ai/v1beta/findall/runs/{findall_id}/result",
            headers=headers,
            timeout=30,
        )
        result_resp.raise_for_status()
        result_data = result_resp.json()

        # Extract entities
        entities = result_data.get("entities", result_data.get("results", result_data.get("data", [])))
        _jlog(jid, f"[4/4] Получено {len(entities)} контактов")

        # Save results
        out_dir = CONTACTS_OUTPUT_DIR / f"contacts_{jid}"
        out_dir.mkdir(parents=True, exist_ok=True)

        # JSON
        with open(out_dir / "results.json", "w", encoding="utf-8") as f:
            json.dump(entities, f, ensure_ascii=False, indent=2)

        # CSV
        if entities:
            all_keys = set()
            for e in entities:
                if isinstance(e, dict):
                    all_keys.update(e.keys())
            all_keys = sorted(all_keys)
            with open(out_dir / "results.csv", "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=all_keys, extrasaction="ignore")
                w.writeheader()
                for e in entities:
                    if isinstance(e, dict):
                        row = {}
                        for k, v in e.items():
                            row[k] = json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else str(v)
                        w.writerow(row)

        job["results"] = entities
        job["status"] = "done"
        _jlog(jid, f"Готово! Найдено {len(entities)} контактов.")

    except Exception as e:
        job["status"] = "error"
        _jlog(jid, f"Ошибка: {e}")
        log.exception("Contacts pipeline error")


# ─── Contacts UI ─────────────────────────────────────────────────────────────

CONTACTS_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Contact Finder — Parallel.ai</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       background: #0f0f0f; color: #e0e0e0; }
.wrap { max-width: 1100px; margin: 0 auto; padding: 32px 16px; }
h1 { font-size: 26px; font-weight: 700; margin-bottom: 4px; color: #00c9a7; }
.sub { color: #888; font-size: 14px; margin-bottom: 24px; }
a { color: #00c9a7; text-decoration: none; }
a:hover { text-decoration: underline; }
.nav { margin-bottom: 24px; font-size: 14px; }
.nav a { margin-right: 16px; }
textarea { width: 100%; height: 80px; padding: 12px; border: 1.5px solid #333;
           border-radius: 10px; font-size: 15px; resize: vertical;
           font-family: inherit; outline: none; background: #1a1a1a; color: #e0e0e0; }
textarea:focus { border-color: #00c9a7; }
button { margin-top: 12px; padding: 12px 28px; background: #00c9a7;
         color: #000; border: none; border-radius: 8px; font-size: 15px;
         font-weight: 600; cursor: pointer; }
button:hover { background: #00b397; }
button:disabled { background: #335; cursor: default; color: #888; }
#log-box { margin-top: 20px; background: #1e1e1e; color: #d4d4d4;
           border-radius: 10px; padding: 16px; font-size: 13px;
           font-family: monospace; min-height: 60px; max-height: 200px;
           overflow-y: auto; display: none; white-space: pre-wrap; }
.dl-btns { margin-top: 16px; display: none; }
.dl-btns button { background: #222; color: #00c9a7; border: 1px solid #00c9a7;
                  padding: 8px 18px; margin-right: 8px; font-size: 13px; }
.dl-btns button:hover { background: #00c9a7; color: #000; }
table { width: 100%; margin-top: 20px; border-collapse: collapse; font-size: 13px; display: none; }
th { background: #1a1a1a; padding: 10px 8px; text-align: left; border-bottom: 1px solid #333;
     color: #00c9a7; font-weight: 600; cursor: pointer; }
th:hover { color: #fff; }
td { padding: 8px; border-bottom: 1px solid #1a1a1a; vertical-align: top; max-width: 300px;
     overflow: hidden; text-overflow: ellipsis; }
tr:hover td { background: #1a1a1a; }
.spinner { display: inline-block; width: 16px; height: 16px;
           border: 2px solid #333; border-top-color: #00c9a7;
           border-radius: 50%; animation: spin .7s linear infinite; vertical-align: middle; }
@keyframes spin { to { transform: rotate(360deg); } }
.badge { display: inline-block; background: #1a3a2a; color: #00c9a7;
         padding: 2px 8px; border-radius: 4px; font-size: 11px; margin: 1px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="nav">
    <a href="/">Objects Foto</a>
    <a href="/media">Media Discovery</a>
    <a href="/contacts" style="color:#fff; font-weight:600;">Contact Finder</a>
  </div>
  <h1>Contact Finder</h1>
  <p class="sub">Поиск контактов людей через Parallel.ai FindAll API</p>

  <textarea id="query" placeholder="Опишите кого ищете, например: журналисты пишущие про Burning Man, фотографы в Москве, AI researchers at Google"></textarea>
  <br>
  <button id="btn" onclick="startSearch()">Найти контакты</button>

  <div id="log-box"></div>

  <div class="dl-btns" id="dl-btns">
    <button onclick="downloadFile('json')">Скачать JSON</button>
    <button onclick="downloadFile('csv')">Скачать CSV</button>
  </div>

  <table id="results-table">
    <thead>
      <tr id="table-head"></tr>
    </thead>
    <tbody id="table-body"></tbody>
  </table>
</div>

<script>
let _jobId = null;

async function startSearch() {
  const query = document.getElementById('query').value.trim();
  if (!query) return;
  const btn = document.getElementById('btn');
  const logBox = document.getElementById('log-box');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> Ищу...';
  logBox.style.display = 'block';
  logBox.textContent = '';
  document.getElementById('dl-btns').style.display = 'none';
  document.getElementById('results-table').style.display = 'none';

  const resp = await fetch('/contacts/start', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({query: query})
  });
  const data = await resp.json();
  _jobId = data.job_id;

  const poll = setInterval(async () => {
    const s = await (await fetch('/contacts/status/' + _jobId)).json();
    logBox.textContent = (s.log || []).join('\n');
    logBox.scrollTop = logBox.scrollHeight;
    if (s.status === 'done' || s.status === 'error') {
      clearInterval(poll);
      btn.disabled = false;
      btn.textContent = 'Найти контакты';
      if (s.status === 'done' && s.results && s.results.length > 0) {
        document.getElementById('dl-btns').style.display = 'block';
        renderTable(s.results);
      }
    }
  }, 3000);
}

function renderTable(entities) {
  const table = document.getElementById('results-table');
  const head = document.getElementById('table-head');
  const body = document.getElementById('table-body');
  head.innerHTML = '';
  body.innerHTML = '';

  if (!entities.length) return;

  // Collect all keys
  const keys = [];
  const keySet = new Set();
  for (const e of entities) {
    for (const k of Object.keys(e)) {
      if (!keySet.has(k)) { keySet.add(k); keys.push(k); }
    }
  }

  // Prioritize common columns
  const priority = ['name', 'full_name', 'email', 'title', 'role', 'company', 'url', 'website', 'linkedin', 'twitter'];
  const sorted = [...priority.filter(k => keySet.has(k)), ...keys.filter(k => !priority.includes(k))];

  // Header
  for (const k of sorted) {
    const th = document.createElement('th');
    th.textContent = k;
    head.appendChild(th);
  }

  // Rows
  for (const e of entities) {
    const tr = document.createElement('tr');
    for (const k of sorted) {
      const td = document.createElement('td');
      const val = e[k];
      if (val === null || val === undefined) {
        td.textContent = '';
      } else if (Array.isArray(val)) {
        td.innerHTML = val.map(v => `<span class="badge">${String(v).substring(0, 60)}</span>`).join(' ');
      } else if (typeof val === 'object') {
        td.textContent = JSON.stringify(val);
      } else if (typeof val === 'string' && val.startsWith('http')) {
        td.innerHTML = `<a href="${val}" target="_blank">${val.substring(0, 40)}...</a>`;
      } else {
        td.textContent = String(val).substring(0, 200);
      }
      tr.appendChild(td);
    }
    body.appendChild(tr);
  }

  table.style.display = 'table';
}

function downloadFile(type) {
  if (!_jobId) return;
  window.open(`/contacts/download/${_jobId}/${type}`, '_blank');
}
</script>
</body>
</html>"""


@app.get("/contacts", response_class=HTMLResponse)
def contacts_page():
    return CONTACTS_HTML


@app.post("/contacts/start")
async def contacts_start(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    query = data.get("query", "")
    if not query:
        return JSONResponse({"error": "query is required"}, status_code=400)
    jid = _new_job()
    threading.Thread(target=run_contacts_pipeline, args=(jid, query), daemon=True).start()
    return {"job_id": jid}


@app.get("/contacts/status/{jid}")
def contacts_status(jid: str):
    job = _jobs.get(jid, {"status": "not_found"})
    return {
        "status": job.get("status"),
        "log": job.get("log", []),
        "results": job.get("results", [])[:100],  # limit for JSON response
    }


@app.get("/contacts/download/{jid}/{filetype}")
def contacts_download(jid: str, filetype: str):
    out_dir = CONTACTS_OUTPUT_DIR / f"contacts_{jid}"
    if filetype == "json":
        path = out_dir / "results.json"
        if path.exists():
            return Response(content=path.read_bytes(), media_type="application/json",
                           headers={"Content-Disposition": f"attachment; filename=contacts_{jid}.json"})
    elif filetype == "csv":
        path = out_dir / "results.csv"
        if path.exists():
            return Response(content=path.read_bytes(), media_type="text/csv",
                           headers={"Content-Disposition": f"attachment; filename=contacts_{jid}.csv"})
    return Response(status_code=404)


# ─── Запуск ──────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    OUTPUT_DIR.mkdir(exist_ok=True)
    MEDIA_OUTPUT_DIR.mkdir(exist_ok=True)
    port = int(os.environ.get("PORT", 8000))
    is_local = port == 8000
    print("=" * 50)
    print("  Objects Foto запускается...")
    if is_local:
        print(f"  Objects Foto:       http://localhost:{port}")
        print(f"  Media Discovery:    http://localhost:{port}/media")
        print(f"  Contact Finder:     http://localhost:{port}/contacts")
        threading.Timer(1.5, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    print("=" * 50)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
