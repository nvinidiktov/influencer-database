# BM Media Discovery System — Полное описание

## Что делает система

Автоматически находит **всех людей**, которые пишут, снимают, говорят или влияют на публичное поле по теме **Burning Man**: журналисты, блогеры, инфлюенсеры, подкастеры, фотографы, документалисты, исследователи, авторы книг и т.д.

**Результат:** JSON + CSV таблица со всеми найденными людьми, их контактами, платформами, описанием и оценкой влиятельности.

---

## Как запустить

```bash
python run.py
```

Откроется браузер → перейти на **http://localhost:8000/media**

На странице:
- Выбрать каналы поиска (чекбоксы)
- Опционально добавить свои запросы
- Нажать "Начать поиск"
- Дождаться завершения (30-60 мин)
- Скачать JSON / CSV

---

## Архитектура: 7-фазный пайплайн

### ФАЗА 1: Массовый поиск (10-15 мин)

**Что происходит:** Отправляем ~160+ поисковых запросов в DuckDuckGo (text, news, videos) и собираем все URL результатов.

**14 категорий запросов:**

| # | Категория | Кол-во | Примеры запросов |
|---|-----------|--------|-----------------|
| 1 | Прямые (EN) | 20 | `"Burning Man" journalist`, `"Burning Man" press pass` |
| 2 | Прямые (RU) | 7 | `"Burning Man" журналист`, `Burning Man русский блогер` |
| 3 | СМИ (site:) | 35 | `"Burning Man" site:nytimes.com`, `site:guardian.com` |
| 4 | Соцсети | 14 | `"Burning Man" site:x.com`, `#burningman site:instagram.com` |
| 5 | YouTube | 10 | `"Burning Man" documentary`, `"Burning Man" vlog` |
| 6 | Подкасты | 7 | `"Burning Man" podcast site:podcasts.apple.com` |
| 7 | Блоги | 5 | `"Burning Man" site:medium.com`, `site:substack.com` |
| 8 | BM Org | 5 | `site:burningman.org press`, `site:journal.burningman.org` |
| 9 | Фото | 3 | `"Burning Man" site:flickr.com photographer` |
| 10 | Русские | 7 | `"Burning Man" site:vk.com`, `site:t.me`, `site:habr.com` |
| 11 | Книги/Академия | 5 | `"Burning Man" book site:amazon.com`, `site:researchgate.net` |
| 12 | Кино | 3 | `"Burning Man" documentary site:imdb.com` |
| 13 | Спикеры | 4 | `"Burning Man" TEDx speaker`, `SXSW speaker` |
| 14 | Смежные темы | 12 | `"Silicon Valley" "Burning Man" journalist` |
| 15 | Прочие | 7 | `"Burning Man" site:patreon.com`, `site:behance.net` |

**Дополнительно:** 13 хештегов (`#burningman`, `#brc`, `#blackrockcity`, `#burner`, `#playalife`, `#deepplaya`, `#mutantvehicle`, `#artcar`, `#thetemple`, `#afrikaburn`, `#midburn`, `#burningmanart`, `#10principles`)

**Для медийных запросов** также идёт DDG News search, для видео-запросов — DDG Video search.

**Rate limiting:** пауза 2 сек между запросами, 1 сек между типами поиска.

**Ожидаемый результат:** 400-600 сырых URL.

---

### ФАЗА 2: Дедупликация URL (мгновенно)

**Что происходит:**
1. Нормализация URL (убираем ?параметры, #якоря, trailing slashes, приводим к lowercase)
2. Удаление дубликатов
3. Классификация по платформе (twitter/instagram/youtube/medium/web/podcast/etc.)

**Ожидаемый результат:** 300-450 уникальных URL.

---

### ФАЗА 3: Извлечение персон (15-25 мин)

**Что происходит:** Для каждого URL скачиваем HTML и извлекаем имя автора/создателя.

**5 методов извлечения (по приоритету):**

1. **Соцсети** (twitter, instagram, linkedin, etc.): парсинг `og:title` мета-тега, очистка от суффиксов (`" on X"`, `" | Instagram"`)
2. **HTML meta-теги**: `<meta name="author">`, `<meta property="article:author">`
3. **JSON-LD**: `<script type="application/ld+json">` → `@type: Article` → `author.name`
4. **Byline regex**: `By [First Last]`, `Written by [Name]`
5. **LLM фолбэк** (каждый 2-й URL): отправляем 3000 символов текста в gpt-4o-mini для извлечения

**Строгая валидация имён (_is_valid_person_name):**
- Имя 4-60 символов
- Содержит пробел (имя + фамилия)
- Нет URL, спецсимволов (`{}[]<>|@#$%`)
- Не в списке стоп-слов (~80 записей: бренды, навигация, CMS, медиа-названия)
- 2-5 слов, каждое начинается с буквы
- Не полностью в нижнем регистре

**Ожидаемый результат:** 50-150 записей о персонах.

---

### ФАЗА 4: Дедупликация персон (мгновенно)

**Что происходит:**
1. Нормализация имён (убираем Dr./Mr./Mrs., приводим к lowercase)
2. Группировка одинаковых имён
3. Мерж данных из разных источников (handles, topics, bio, platforms)
4. Выбор наиболее частого написания имени

**Ожидаемый результат:** 30-80 уникальных персон.

---

### ФАЗА 5: LLM валидация и скоринг (5-10 мин)

**Что происходит:** Каждого кандидата проверяем через gpt-4o-mini:

**Проверка verified (строгая):**
- Это реальный конкретный человек (не бренд, не организация)?
- Есть первое + последнее имя?
- Можно ли подтвердить существование этого человека?

**Скоринг (только для verified=true):**

| Метрика | 0.8-1.0 | 0.5-0.7 | 0.2-0.4 | 0.1 |
|---------|---------|---------|---------|-----|
| Relevance | Ежегодно пишет о BM | Регулярно упоминает | Написал пару раз | Косвенная связь |
| Influence | Крупное СМИ, 100K+ | Среднее, 10-100K | Маленький блог | Минимальный охват |

**Финальная сортировка:** `relevance * 0.6 + influence * 0.4` (релевантность важнее)

**Ожидаемый результат:** 15-50 верифицированных персон с оценками.

---

### ФАЗА 6: Обогащение аудитории (3-5 мин)

**Что происходит:** Для топ-50 персон заходим на их профили и парсим метрики:

- **YouTube:** `subscriberCountText` → кол-во подписчиков
- **Instagram:** `content="N Followers"` → фолловеры
- **Twitter:** `followers_count` → фолловеры
- **Medium:** `usersFollowedByCount` → фолловеры

**Примечание:** Соцсети часто блокируют скрейпинг, поэтому данные получаются не для всех.

---

### ФАЗА 7: Генерация результатов (мгновенно)

**Что сохраняется:**

**JSON** (`output/media_{job_id}/results.json`):
```json
[
  {
    "full_name": "John Smith",
    "roles": ["journalist"],
    "platforms": ["web", "twitter"],
    "sample_urls": ["https://..."],
    "emails": ["john@example.com"],
    "handles": {"twitter": "@johnsmith"},
    "topics": ["Burning Man art", "festival culture"],
    "bio": "Senior correspondent for...",
    "relevance_score": 0.85,
    "influence_score": 0.72,
    "verified": true,
    "primary_role": "journalist",
    "summary": "Covers Burning Man annually for...",
    "audience_size": {"twitter_followers": 45000},
    "discovery_count": 3
  }
]
```

**CSV** (`output/media_{job_id}/results.csv`):
Те же поля в табличном формате, сортировка по combined score.

---

## Технический стек

| Компонент | Технология |
|-----------|------------|
| Web server | FastAPI (Python) |
| Поиск | DuckDuckGo (text + news + video), бесплатно |
| AI модель | OpenAI gpt-4o-mini (~$0.10-0.30 за прогон) |
| HTTP клиент | httpx (async-совместимый) |
| HTML парсинг | regex (без BeautifulSoup для минимализма) |
| UI | Встроенный HTML (тёмная тема), polling progress |
| Данные | Файловая система (JSON + CSV), без БД |

---

## Стоимость и время

| Метрика | Значение |
|---------|---------|
| Время полного прогона | 30-60 мин |
| Стоимость OpenAI | ~$0.10-0.30 |
| Платных API | 0 (только OpenAI) |
| Ожидаемое кол-во результатов | 15-50+ персон |

---

## Каналы поиска (подробно)

### Западные СМИ (35 изданий)
NYT, Guardian, Wired, Vice, Rolling Stone, Vanity Fair, Vogue, National Geographic, Washington Post, New Yorker, SF Chronicle, Reuters, BBC, CNN, LA Times, TechCrunch, Forbes, Business Insider, BuzzFeed, HuffPost, Salon, Vox, The Atlantic, Fast Company, Outside Online, Esquire, GQ

### Русские СМИ
Meduza, The Village, VC.ru, Коммерсант, РБК, Лента.ру, Афиша

### Русскоязычные платформы
VK, Telegram (t.me + tgstat.ru), Habr, VC.ru, Pikabu, Dzen

### Соцсети
Twitter/X, Instagram, LinkedIn, Reddit, TikTok, Facebook, Threads

### Видео и подкасты
YouTube, Vimeo, Apple Podcasts, Spotify, Podchaser, ListenNotes

### Блоги
Medium, Substack, WordPress, Tumblr, LiveJournal

### Фото
Flickr, 500px, portfolio-сайты фотографов

### Книги и академия
Amazon, Goodreads, ResearchGate, Academia.edu

### Кино
IMDB, Vimeo

### Спикеры
TEDx, SXSW, конференции

### Смежные темы
Art installations, festival culture, counterculture, Silicon Valley, sustainability, gift economy, maker/DIY, electronic music, fashion, regional burns, fire arts, mutant vehicles

---

## Фильтрация мусора

### Проблема
DuckDuckGo часто возвращает нерелевантные URL (особенно при rate-limiting). HTML-парсинг og:title часто захватывает названия сайтов вместо авторов.

### Решение: 3-уровневая фильтрация

**Уровень 1 — Синтаксический (Phase 3):**
- Стоп-список из ~80 слов (бренды, навигация, CMS, медиа)
- Проверка формата имени (2-5 слов, заглавные буквы, нет спецсимволов)

**Уровень 2 — LLM-извлечение (Phase 3 fallback):**
- Строгий промпт: "вернуть ТОЛЬКО имя + фамилию реального человека"
- Дефолт: пустая строка если не уверен

**Уровень 3 — LLM-верификация (Phase 5):**
- Строгий промпт: "verified=false если НЕ реальный конкретный человек"
- Проверка: бренд? организация? generic term?
- Только verified=true попадают в итоговый результат

---

## Возможные улучшения (будущее)

1. **Snowball method:** нашли человека → парсим его контент → LLM извлекает упомянутых людей → рекурсия
2. **Wayback Machine API:** поиск по историческим страницам burningman.org
3. **Транскрипции подкастов:** поиск "Burning Man" в текстах эпизодов
4. **Граф упоминаний:** кто упоминает кого → хабы = самые влиятельные
5. **EXIF фотографий:** имя фотографа из метаданных
6. **Multiple search engines:** добавить Bing, Yandex web search
7. **BeautifulSoup:** более надёжный HTML-парсинг
