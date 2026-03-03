"""
Objects Foto — веб-приложение.
Запуск: python run.py
Потом браузер откроется сам на http://localhost:8000
"""

import os, io, re, json, sys, time, base64, logging, threading, uuid, webbrowser
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import httpx
from PIL import Image
from openai import OpenAI
from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, JSONResponse, Response
import uvicorn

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

PARSE_PROMPT = """Ты — парсер описаний инфраструктуры недвижимости.

Из текста извлеки ВСЕ конкретные упомянутые заведения/организации — КАЖДОЕ отдельно.
Для каждого объекта заполни:
- name: точное название как в тексте (включая уточнение типа "Мозаика", "Дубровка" и т.п.)
- category: fitness_club / restaurant / cafe / supermarket / park / school / kindergarten / hospital / clinic / shopping_center / cinema / pool / sport_complex / other
- search_query: поисковый запрос для Яндекс Картинок, чтобы найти фото фасада этого заведения
- filename: транслит названия латиницей, слова через подчёркивание, без спецсимволов

ВАЖНО: если в тексте 2 заведения — верни 2 объекта. 3 заведения — 3 объекта. Не пропускай ни одно.

Верни ТОЛЬКО JSON-массив без markdown. Пример для 2 заведений:
[
  {"name":"NEF Дубровка","category":"fitness_club","search_query":"фитнес-клуб NEF Дубровка Москва фасад фото","filename":"NEF_Dubrovka"},
  {"name":"DDX Fitness Мозаика","category":"fitness_club","search_query":"фитнес-клуб DDX Fitness Мозаика Москва фасад фото","filename":"DDX_Fitness_Mozaika"}
]

Если конкретных названий нет — верни [].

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

# ─── 2. Поиск картинок ───────────────────────────────────────────────────────

YANDEX_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9",
}

def _yandex(query: str, n: int = 10) -> list[str]:
    try:
        with httpx.Client(timeout=25, follow_redirects=True) as c:
            r = c.get("https://yandex.ru/images/search",
                      params={"text": query, "isize": "large",
                              "itype": "photo", "iorient": "horizontal"},
                      headers=YANDEX_HEADERS)
        html = r.text
        urls = []
        # Method 1: img_href key in JSON
        for m in re.findall(r'"img_href"\s*:\s*"(https?://[^"]+)"', html):
            urls.append(m.replace("\\/", "/"))
        # Method 2: origUrl key
        if not urls:
            for m in re.findall(r'"origUrl"\s*:\s*"(https?://[^"]+)"', html):
                urls.append(m.replace("\\/", "/"))
        # Method 3: serp-item data-bem
        if not urls:
            for m in re.findall(r'data-bem=["\'](\{.*?"serp-item".*?\})["\']', html, re.DOTALL):
                try:
                    obj = json.loads(m)
                    si = obj.get("serp-item", {})
                    u = si.get("img_href") or (si.get("preview") or [{}])[0].get("url", "")
                    if u and u.startswith("http"):
                        urls.append(u)
                except Exception:
                    pass
        log.info("Яндекс '%s': %d", query[:40], len(urls))
        return list(dict.fromkeys(urls))[:n]  # deduplicate, keep order
    except Exception as e:
        log.warning("Яндекс ошибка: %s", e)
        return []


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
        # Try Yandex → DDG → Bing until we get results
        urls = _yandex(q)
        if not urls:
            time.sleep(1)
            urls = _ddg(q)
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

REL_PROMPT = """Смотришь на фотографию. Нужно определить, подходит ли она для конкретного заведения "{name}" (тип: {category}).

Ответь на все вопросы:

1. Это реальная фотография заведения типа "{category}"? (не логотип, не карта, не иллюстрация, не скриншот сайта, не рендер, не стоковое фото)
2. Видно ли на фото название "{name}" — на вывеске, фасаде, баннере или внутри помещения?
3. Видно ли на фото название ДРУГОГО заведения (не "{name}")? Чужой бренд, чужая вывеска.
4. Это фото ТОЧНО соответствует заведению "{name}", а не какому-то другому похожему месту? Если название не видно — можно ли по другим признакам (интерьер, фирменный стиль, адрес) установить что это именно "{name}"?
5. Оцени красоту фото от 1 до 10: освещение, чёткость, композиция (10 = профессиональное красивое фото).
6. Есть ли крупный водяной знак, перекрывающий основную часть?

Верни ТОЛЬКО JSON без пояснений:
{{"ok":true/false,"conf":0.0-1.0,"name_visible":true/false,"foreign_name":true/false,"matches":true/false,"beauty":1-10,"wm":true/false}}"""

def check_relevance(client: OpenAI, img_bytes: bytes, name: str, cat: str) -> dict:
    b64 = base64.b64encode(img_bytes).decode()
    prompt = REL_PROMPT.format(name=name, category=cat)
    try:
        r = client.chat.completions.create(
            model=MODEL, temperature=0.1, max_tokens=160,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {
                    "url": f"data:image/jpeg;base64,{b64}", "detail": "low"}},
            ]}],
        )
        raw = re.sub(r"```[a-z]*\n?", "", r.choices[0].message.content.strip()).strip("`").strip()
        d = json.loads(raw)
        return {
            "ok":           bool(d.get("ok")),
            "conf":         float(d.get("conf", 0)),
            "name_visible": bool(d.get("name_visible")),
            "foreign_name": bool(d.get("foreign_name")),
            "matches":      bool(d.get("matches")),
            "beauty":       int(d.get("beauty", 5)),
            "wm":           bool(d.get("wm")),
        }
    except Exception:
        return {"ok": False, "conf": 0, "name_visible": False, "foreign_name": False, "matches": False, "beauty": 0, "wm": False}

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

        _jlog(jid, "Анализирую текст...")
        ests = parse_text(client, text)
        if not ests:
            job["status"] = "error"
            job["log"].append("Не нашёл названий заведений в тексте.")
            return

        _jlog(jid, f"Нашёл {len(ests)} заведений: " + ", ".join(e["name"] for e in ests))
        job["total"] = len(ests)
        job["done_count"] = 0

        # Переименовываем папку: job_id → имена заведений
        folder_name = "__".join(e["filename"] for e in ests)[:120]
        # Если папка с таким именем уже есть — добавляем суффикс
        new_out = OUTPUT_DIR / folder_name
        if new_out.exists():
            new_out = OUTPUT_DIR / f"{folder_name}_{jid[:4]}"
        out.rename(new_out)
        out = new_out
        job["folder"] = out.name

        for est in ests:
            name, cat, sq, fn = est["name"], est["category"], est["search_query"], est["filename"]
            cat_ru = CAT_RU.get(cat, cat)
            _jlog(jid, f"Ищу фото: {name}...")

            queries = [
                f"{name} вывеска вход фото",
                sq,
                f"{cat_ru} {name} вывеска" if cat_ru else f"{name} вывеска",
                f"{name} фото",
            ]
            urls = find_urls(queries)
            if not urls:
                _jlog(jid, f"  ✗ Нет кандидатов для {name}")
                continue

            # Collect all valid candidates with scores
            saved = False
            candidates = []  # (name_visible, beauty, img_bytes, w, h)
            for url in urls:
                res = download_validate(url)
                if not res:
                    continue
                img_bytes, (w, h) = res
                rel = check_relevance(client, img_bytes, name, cat)
                if not rel["ok"] or rel["conf"] < 0.4 or rel["wm"]:
                    continue
                if rel["foreign_name"]:
                    continue  # чужое заведение на фото — пропускаем
                if not rel["matches"] and not rel["name_visible"]:
                    continue  # не соответствует объекту и название не видно — пропускаем
                candidates.append((rel["name_visible"], rel["beauty"], img_bytes, w, h))

            # Сортировка: сначала с вывеской, потом по красоте (от большей к меньшей)
            candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)

            for idx, (name_vis, beauty, img_bytes, w, h) in enumerate(candidates[:2]):
                num = idx + 1
                tag = "с вывеской" if name_vis else "без вывески"
                fname = f"{fn}_{num}"
                fpath = out / f"{fname}.jpg"
                fpath.write_bytes(img_bytes)
                _jlog(jid, f"  ✓ {name} фото {num} → {fname}.jpg ({w}x{h}) [{tag}, красота {beauty}/10]")
                job["results"].append({"name": name, "filename": fname, "job_id": jid, "w": w, "h": h})
                saved = True
            if saved:
                job["done_count"] = job.get("done_count", 0) + 1

            if not saved:
                _jlog(jid, f"  ✗ Не нашёл подходящее фото для {name}")

        job["status"] = "done"
        _jlog(jid, f"Готово! {job.get('done_count',0)}/{len(ests)} фотографий.")

    except Exception as e:
        job["status"] = "error"
        job["log"].append(f"Ошибка: {e}")
        log.exception("Pipeline error")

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
  <h1>Objects Foto</h1>
  <p class="sub">Вставь описание инфраструктуры — получишь фотографии заведений</p>

  <textarea id="txt" placeholder="Рядом расположены фитнес-клуб NEF Дубровка и DDX Fitness Мозаика..."></textarea>
  <br>
  <button id="btn" onclick="start()">Найти фотографии</button>

  <div id="log-box"></div>
  <div id="results"></div>
</div>

<script>
let _poll = null;

async function start() {
  const txt = document.getElementById('txt').value.trim();
  if (!txt) return;

  document.getElementById('btn').disabled = true;
  document.getElementById('btn').innerHTML = '<span class="spinner"></span> Обрабатываю...';
  document.getElementById('results').innerHTML = '';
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

    // show new images
    if (s.results) {
      const grid = document.getElementById('results');
      if (grid.children.length < s.results.length) {
        for (let i = grid.children.length; i < s.results.length; i++) {
          const item = s.results[i];
          const card = document.createElement('div');
          card.className = 'card';
          card.innerHTML = `<img src="/img/${item.job_id}/${item.filename}.jpg" loading="lazy">
                            <div class="card-label">${item.name}</div>`;
          grid.appendChild(card);
        }
      }
    }

    if (s.status === 'done' || s.status === 'error') {
      clearInterval(_poll);
      document.getElementById('btn').disabled = false;
      document.getElementById('btn').textContent = 'Найти фотографии';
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

# ─── Запуск ──────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    OUTPUT_DIR.mkdir(exist_ok=True)
    port = int(os.environ.get("PORT", 8000))
    is_local = port == 8000
    print("=" * 50)
    print("  Objects Foto запускается...")
    if is_local:
        print("  Открой браузер: http://localhost:8000")
        threading.Timer(1.5, lambda: webbrowser.open("http://localhost:8000")).start()
    print("=" * 50)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
