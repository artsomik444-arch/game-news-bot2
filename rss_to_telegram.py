#!/usr/bin/env python3
"""
Автопостинг из RSS/Atom в Telegram-канал.

Работает без сторонних библиотек (только стандартный Python 3.9+).

Настройки (переменные окружения):
  BOT_TOKEN          токен бота от @BotFather            (обязательно)
  CHANNEL_ID         @username канала или -100...         (обязательно)
  MAX_POSTS_PER_RUN  сколько постов максимум за один запуск (по умолч. 5)
  POST_ON_FIRST_RUN  1 — опубликовать свежие записи при первом запуске,
                     0 — только запомнить их (по умолч. 0, чтобы не заспамить канал)
  WITH_IMAGES        1 — публиковать картинку из записи, если она есть (по умолч. 1)
  POST_INTERVAL_MINUTES  промежуток между постами в минутах, ±20 % случайно (по умолч. 20; 0 — без паузы)
  MAX_POSTS_PER_DAY  не больше стольких постов в сутки (по умолч. 40)
  POST_HOURS         часы публикации, например 8-23 = с 8:00 до 23:00 (по умолч. 8-23; 0-24 — круглосуточно)
  MAX_AGE_HOURS      новости старше стольких часов пропускаются (по умолч. 6)
  TZ_OFFSET_HOURS    часовой пояс для лимита и часов работы, смещение от UTC (по умолч. 3 — Москва)
  WITH_LINK          1 — добавлять ссылку «Читать полностью» на оригинал (по умолч. 0 — без ссылки)
  DRY_RUN            1 — ничего не отправлять, только показать, что было бы опубликовано

Пересказ нейросетью (включается, если задан AI_API_KEY):
  AI_API_KEY         ключ API от посредника или сервиса нейросети
  AI_BASE_URL        адрес API из инструкции посредника, например https://.../v1
  AI_MODEL           название модели точно как в списке посредника
  AI_API_FORMAT      openai (по умолч., подходит почти всегда) или anthropic
  AI_MIN_CHARS / AI_MAX_CHARS  желаемая длина текста поста (по умолч. 300–600)

Запуск:
  python rss_to_telegram.py            один проход (для GitHub Actions / cron)
  python rss_to_telegram.py --loop 15  проверять каждые 15 минут (для своего компьютера)
"""

import email.utils
import html
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
FEEDS_FILE = BASE_DIR / "feeds.txt"
STATE_FILE = BASE_DIR / "posted.json"
KEEP_IDS_PER_FEED = 500
USER_AGENT = "Mozilla/5.0 (compatible; tg-autopost/1.0)"

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "media": "http://search.yahoo.com/mrss/",
    "content": "http://purl.org/rss/1.0/modules/content/",
}


def env_flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "да")


# ---------------------------------------------------------------- загрузка ленты

def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def text_of(el) -> str:
    return (el.text or "").strip() if el is not None else ""


def strip_html(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style).*?</\1>", "", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>", "\n", raw)
    raw = re.sub(r"<[^>]+>", "", raw)
    raw = html.unescape(raw)
    raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
    raw = re.sub(r"\n\s*\n+", "\n\n", raw)
    return raw.strip()


def first_img_in_html(raw: str) -> str:
    m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', raw or "", re.I)
    return html.unescape(m.group(1)) if m else ""


def find_image(item) -> str:
    for tag in ("media:content", "media:thumbnail"):
        for el in item.findall(tag, NS):
            url = el.get("url", "")
            if url and (el.get("medium") in (None, "image") or tag == "media:thumbnail"):
                return url
    for el in item.findall("enclosure") + item.findall("atom:link[@rel='enclosure']", NS):
        if (el.get("type") or "").startswith("image/"):
            return el.get("url") or el.get("href") or ""
    return ""


def parse_date(raw: str):
    """Дата публикации записи в секундах (Unix time) или None, если её нет."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return email.utils.parsedate_to_datetime(raw).timestamp()  # RSS: «Tue, 01 Dec 2026 12:00:00 +0300»
    except (TypeError, ValueError, IndexError):
        pass
    try:
        d = datetime.fromisoformat(raw.replace("Z", "+00:00"))  # Atom: «2026-12-01T12:00:00Z»
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


def parse_feed(data: bytes):
    """Возвращает список записей от старых к новым: dict(id, title, link, summary, image)."""
    root = ET.fromstring(data)
    entries = []

    items = root.findall("./channel/item") or root.findall(".//item")
    if items:  # RSS 2.0
        for it in items:
            link = text_of(it.find("link"))
            desc_raw = text_of(it.find("content:encoded", NS)) or text_of(it.find("description"))
            entries.append({
                "id": text_of(it.find("guid")) or link or text_of(it.find("title")),
                "title": strip_html(text_of(it.find("title"))),
                "link": link,
                "summary": strip_html(desc_raw),
                "image": find_image(it) or first_img_in_html(desc_raw),
                "date": parse_date(text_of(it.find("pubDate"))),
            })
    else:  # Atom
        for it in root.findall("atom:entry", NS):
            link = ""
            for l in it.findall("atom:link", NS):
                if l.get("rel", "alternate") == "alternate":
                    link = l.get("href", "")
                    break
            desc_raw = text_of(it.find("atom:summary", NS)) or text_of(it.find("atom:content", NS))
            entries.append({
                "id": text_of(it.find("atom:id", NS)) or link,
                "title": strip_html(text_of(it.find("atom:title", NS))),
                "link": link,
                "summary": strip_html(desc_raw),
                "image": find_image(it) or first_img_in_html(desc_raw),
                "date": parse_date(text_of(it.find("atom:published", NS))
                                   or text_of(it.find("atom:updated", NS))),
            })

    entries.reverse()  # в лентах сверху самые новые — публикуем по порядку
    return [e for e in entries if e["id"]]


# ---------------------------------------------------------------- Telegram

def tg_call(token: str, method: str, params: dict) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    body = urllib.parse.urlencode(params).encode()
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            info = json.loads(e.read() or b"{}")
            wait = info.get("parameters", {}).get("retry_after")
            if e.code == 429 and wait and attempt < 2:
                print(f"  Telegram просит подождать {wait} с…")
                time.sleep(wait + 1)
                continue
            raise RuntimeError(f"{method}: {info.get('description', e)}") from None
    raise RuntimeError(f"{method}: не удалось отправить")


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def build_post(e: dict, limit: int) -> str:
    title = html.escape(e["title"])
    link = html.escape(e["link"], quote=True)
    with_link = env_flag("WITH_LINK", "0")
    tail = f'\n\n<a href="{link}">Читать полностью →</a>' if link and with_link else ""
    head = f"<b>{title}</b>" if title else ""
    room = limit - len(head) - len(tail) - 2
    summary = ""
    if e["summary"] and e["summary"] != e["title"] and room > 50:
        max_text = max(600, int(os.environ.get("AI_MAX_CHARS", "600")) + 100)
        summary = html.escape(cut(e["summary"], min(room, max_text)))
    return "\n\n".join(p for p in (head, summary) if p) + tail


def publish(token: str, chat: str, e: dict, with_images: bool, dry: bool):
    if dry:
        print("  [DRY_RUN] " + build_post(e, 4096).replace("\n", " ")[:200])
        return
    if with_images and e["image"]:
        try:
            tg_call(token, "sendPhoto", {
                "chat_id": chat, "photo": e["image"],
                "caption": build_post(e, 1024), "parse_mode": "HTML",
            })
            return
        except RuntimeError as err:
            print(f"  картинка не отправилась ({err}), публикую текстом")
    tg_call(token, "sendMessage", {
        "chat_id": chat, "text": build_post(e, 4096), "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    })


# ---------------------------------------------------------------- нейросеть (пересказ)

AI_PROMPT = """Ты редактор новостного Telegram-канала. Перескажи новость своими словами на русском языке.

Правила:
- Сохрани все факты, имена, названия, даты и цифры. Ничего не выдумывай и не добавляй от себя.
- Пиши живо и понятно, другими словами, чем в исходнике, — текст должен быть уникальным.
- Объём основного текста: {min_len}–{max_len} символов.
- Без ссылок, хэштегов, эмодзи и без разметки (никаких **, #, кавычек-ёлочек вокруг заголовка).
- Не упоминай, что это пересказ, и не обращайся к читателю с вопросами в конце.

Ответ строго в формате:
первая строка — короткий заголовок (до 100 символов),
пустая строка,
дальше текст новости."""


AI_MAX_FAILS_IN_ROW = 3  # после стольких ошибок подряд бот останавливается, чтобы не тратить баланс


class AIFatalError(RuntimeError):
    """Ошибка, после которой нет смысла продолжать: неверный ключ, закончились деньги и т. п."""


def ai_settings() -> dict:
    return {
        "key": os.environ.get("AI_API_KEY", "").strip(),
        "url": os.environ.get("AI_BASE_URL", "").strip().rstrip("/"),
        "model": os.environ.get("AI_MODEL", "").strip(),
        "format": os.environ.get("AI_API_FORMAT", "openai").strip().lower(),
        "max_tokens": int(os.environ.get("AI_MAX_TOKENS", "3000")),
        "min_len": int(os.environ.get("AI_MIN_CHARS", "300")),
        "max_len": int(os.environ.get("AI_MAX_CHARS", "600")),
    }


class AIOutOfTokens(RuntimeError):
    """Модель потратила весь лимит на размышления и не успела написать ответ."""


def ai_request(cfg: dict, system: str, user: str, max_tokens: int = 3000) -> str:
    if cfg["format"] == "anthropic":
        url = cfg["url"] + "/messages"
        headers = {"x-api-key": cfg["key"], "Authorization": f"Bearer {cfg['key']}",
                   "anthropic-version": "2023-06-01"}
        body = {"model": cfg["model"], "max_tokens": max_tokens, "system": system,
                "messages": [{"role": "user", "content": user}]}
    else:  # формат OpenAI — его понимают почти все посредники
        url = cfg["url"] + "/chat/completions"
        headers = {"Authorization": f"Bearer {cfg['key']}"}
        body = {"model": cfg["model"], "max_tokens": max_tokens, "temperature": 0.7,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}]}
    headers.update({"Content-Type": "application/json", "User-Agent": USER_AGENT})
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)

    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                data = json.loads(r.read())
            break
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            if e.code in (401, 402, 403):
                raise AIFatalError(f"нейросеть отказала ({e.code}): {detail}. "
                                   "Проверьте AI_API_KEY и баланс у посредника.") from None
            if e.code == 404:
                raise AIFatalError(f"адрес или модель не найдены (404): {detail}. "
                                   "Проверьте AI_BASE_URL и AI_MODEL.") from None
            if e.code in (429, 500, 502, 503, 529) and attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            raise RuntimeError(f"ошибка нейросети ({e.code}): {detail}") from None
        except urllib.error.URLError as e:
            if attempt < 2:
                time.sleep(10)
                continue
            raise RuntimeError(f"нет связи с нейросетью: {e.reason}") from None

    try:
        if cfg["format"] == "anthropic":
            text = "".join(b.get("text", "") for b in data["content"]).strip()
            reason = data.get("stop_reason")
        else:
            choice = data["choices"][0]
            text = (choice["message"].get("content") or "").strip()
            reason = choice.get("finish_reason")
    except (KeyError, IndexError, TypeError):
        raise RuntimeError(f"непонятный ответ нейросети: {str(data)[:300]}") from None
    if not text:
        if reason in ("length", "max_tokens"):
            raise AIOutOfTokens(f"модель потратила весь лимит ({max_tokens} токенов) на размышления "
                                "и не успела написать ответ")
        raise RuntimeError(f"нейросеть вернула пустой ответ (finish_reason={reason}). "
                           f"Ответ сервера: {json.dumps(data, ensure_ascii=False)[:300]}")
    return text


def clean_ai_text(s: str) -> str:
    s = re.sub(r"[*_#`]+", "", s)
    s = re.sub(r"(?im)^\s*(заголовок|текст|новость)\s*:\s*", "", s)
    return s.strip().strip("«»\"").strip()


def ai_rewrite(cfg: dict, e: dict) -> dict:
    """Возвращает копию записи с переписанными заголовком и текстом."""
    source = f"Заголовок: {e['title']}\n\nТекст: {cut(e['summary'], 4000) or '(текста нет, только заголовок)'}"
    system = AI_PROMPT.format(min_len=cfg["min_len"], max_len=cfg["max_len"])
    try:
        answer = ai_request(cfg, system, source, cfg["max_tokens"])
    except AIOutOfTokens:
        # «думающая» модель не уложилась — один повтор с увеличенным лимитом
        bigger = cfg["max_tokens"] * 3
        print(f"  модель не успела ответить, повторяю с лимитом {bigger} токенов…")
        try:
            answer = ai_request(cfg, system, source, bigger)
        except AIOutOfTokens as err:
            raise RuntimeError(f"{err}. Попробуйте AI_API_FORMAT: \"anthropic\" или другую модель") from None
    lines = answer.strip().split("\n", 1)
    title = clean_ai_text(lines[0])[:150]
    body = clean_ai_text(lines[1]) if len(lines) > 1 else ""
    if not title or len(body) < 50:
        raise RuntimeError(f"нейросеть вернула слишком короткий ответ: {answer[:200]!r}")
    return {**e, "title": title, "summary": body}


# ---------------------------------------------------------------- основной проход

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def read_feeds() -> list:
    if not FEEDS_FILE.exists():
        sys.exit(f"Нет файла {FEEDS_FILE.name}. Впишите в него адреса RSS-лент, по одному в строке.")
    lines = [l.strip() for l in FEEDS_FILE.read_text(encoding="utf-8").splitlines()]
    return [l for l in lines if l and not l.startswith("#")]


def run_once() -> int:
    dry = env_flag("DRY_RUN", "0")
    token = os.environ.get("BOT_TOKEN", "").strip()
    chat = os.environ.get("CHANNEL_ID", "").strip()
    if not dry and (not token or not chat):
        sys.exit("Задайте BOT_TOKEN и CHANNEL_ID (см. README).")

    max_posts = int(os.environ.get("MAX_POSTS_PER_RUN", "5"))
    first_post = env_flag("POST_ON_FIRST_RUN", "0")
    with_images = env_flag("WITH_IMAGES", "1")
    interval = float(os.environ.get("POST_INTERVAL_MINUTES", "20"))

    ai_cfg = ai_settings()
    use_ai = bool(ai_cfg["key"])
    if use_ai:
        missing = [n for n, k in (("AI_BASE_URL", "url"), ("AI_MODEL", "model")) if not ai_cfg[k]]
        if missing:
            sys.exit(f"Указан AI_API_KEY, но не заданы: {', '.join(missing)} (см. README).")
        print(f"Пересказ нейросетью включён: модель {ai_cfg['model']}")
    else:
        print("Пересказ нейросетью выключен (нет AI_API_KEY) — публикую текст как есть")

    max_per_day = int(os.environ.get("MAX_POSTS_PER_DAY", "40"))
    max_age = float(os.environ.get("MAX_AGE_HOURS", "6"))
    tz = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS", "3"))))  # 3 = Москва
    hours = os.environ.get("POST_HOURS", "8-23").strip()
    try:
        h_from, h_to = (int(x) for x in hours.split("-"))
    except ValueError:
        sys.exit(f"POST_HOURS должен быть вида 8-23, а сейчас: {hours!r}")

    state = load_state()
    meta = state.setdefault("_meta", {})
    now = time.time()
    today = datetime.fromtimestamp(now, tz).strftime("%Y-%m-%d")
    if meta.get("day") != today:
        meta.update(day=today, count=0)
    print(f"Сегодня опубликовано: {meta['count']} из {max_per_day}")

    def mark_seen(feed: str, entry_id: str):
        ids = state.setdefault(feed, [])
        ids.append(entry_id)
        state[feed] = ids[-KEEP_IDS_PER_FEED:]

    # 1. собираем новые записи со всех лент
    candidates = []
    for feed in read_feeds():
        print(f"Лента: {feed}")
        try:
            entries = parse_feed(fetch(feed))
        except Exception as err:  # одна сломанная лента не должна ронять остальные
            print(f"  ошибка загрузки: {err}")
            continue

        if feed not in state:  # эту ленту видим впервые
            keep_new = max_posts if first_post else 0
            old = entries[:-keep_new] if keep_new else entries
            state[feed] = [e["id"] for e in old][-KEEP_IDS_PER_FEED:]
            if not keep_new:
                print(f"  первый запуск: запомнил {len(entries)} записей, "
                      "публикую только новые со следующего раза")
                continue
        seen_set = set(state[feed])
        new = [e for e in entries if e["id"] not in seen_set]
        print(f"  новых записей: {len(new)}")
        for e in new:
            e["feed"] = e.get("feed") or feed
            if e["date"] is None:
                e["date"] = now  # даты нет — считаем свежей
            candidates.append(e)

    # 2. устаревшие пропускаем навсегда, свежие публикуем начиная с самых новых
    cutoff = now - max_age * 3600
    stale = [e for e in candidates if e["date"] < cutoff]
    for e in stale:
        mark_seen(e["feed"], e["id"])
    if stale:
        print(f"Пропущено устаревших (старше {max_age:g} ч): {len(stale)}")
    fresh = sorted((e for e in candidates if e["date"] >= cutoff), key=lambda e: e["date"], reverse=True)
    print(f"Свежих новостей в очереди: {len(fresh)}")

    # 3. публикация с учётом лимитов, часов работы и интервала
    posted_total = 0
    ai_failures = 0
    for e in fresh:
        if posted_total >= max_posts:
            print("Достигнут лимит постов за запуск — остальное в следующий раз")
            break
        if meta["count"] >= max_per_day:
            print(f"Дневной лимит {max_per_day} постов исчерпан — продолжу завтра")
            break
        hour = datetime.now(tz).hour
        if not (h_from <= hour < h_to):
            print(f"Сейчас {hour}:xx — вне часов работы ({h_from}:00–{h_to}:00), посты не публикую")
            break
        wait = meta.get("next_after", 0) - time.time()
        if wait > 0 and not dry:
            if wait > 15 * 60:  # дольше, чем до следующей проверки, — не ждём впустую
                at = datetime.fromtimestamp(meta["next_after"], tz).strftime("%H:%M")
                print(f"Следующий пост не раньше {at} (интервал {interval:g} мин)")
                break
            print(f"  пауза {wait / 60:.1f} мин перед следующим постом…")
            time.sleep(wait)

        post = e
        if use_ai:
            try:
                post = ai_rewrite(ai_cfg, e)
                print(f"  ✎ переписано нейросетью: {post['title'][:80]}")
            except AIFatalError as err:
                if not dry:
                    save_state(state)
                sys.exit(f"Нейросеть: {err}")
            except RuntimeError as err:
                # не публикуем оригинал — попробуем эту новость снова в следующий запуск
                print(f"  ✗ не удалось переписать «{e['title'][:60]}»: {err}")
                ai_failures += 1
                if ai_failures >= AI_MAX_FAILS_IN_ROW:
                    if not dry:
                        save_state(state)
                    sys.exit(f"Нейросеть {ai_failures} раза подряд не справилась — бот остановлен, "
                             "чтобы не тратить баланс. Причина — в строках выше.")
                continue
            ai_failures = 0

        try:
            publish(token, chat, post, with_images, dry)
            print(f"  ✓ {post['title'][:80]}")
        except RuntimeError as err:
            print(f"  ✗ {post['title'][:80]}: {err}")
            if "chat not found" in str(err).lower() or "not enough rights" in str(err).lower():
                if not dry:
                    save_state(state)
                sys.exit("Проверьте CHANNEL_ID и что бот добавлен в канал администратором.")
            continue
        mark_seen(e["feed"], e["id"])
        posted_total += 1
        meta["count"] += 1
        # случайный разброс ±20 %, чтобы посты не выходили как по таймеру
        meta["next_after"] = time.time() + interval * 60 * random.uniform(0.8, 1.2)
        if not dry:
            save_state(state)  # сохраняем сразу, чтобы при сбое не было повторов

    if not dry:
        save_state(state)
    print(f"Готово, опубликовано: {posted_total}")
    return posted_total


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--loop":
        minutes = float(sys.argv[2]) if len(sys.argv) > 2 else 15
        print(f"Проверка лент каждые {minutes:g} мин. Остановить — Ctrl+C.")
        while True:
            try:
                run_once()
            except SystemExit:
                raise
            except Exception as err:
                print(f"Ошибка: {err}")
            time.sleep(minutes * 60)
    else:
        run_once()


if __name__ == "__main__":
    main()
