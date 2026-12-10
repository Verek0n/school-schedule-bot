import copy
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

import pymupdf
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ============================================================
# CONFIG
# ============================================================

# Страница школы, где опубликована кнопка «Скачать» для файла расписания замен.
# Прямую ссылку на PDF и дату расписания вытаскиваем парсингом HTML.
SOURCE_PAGE_URL = "https://shkola9kirov-r43.gosweb.gosuslugi.ru/svedeniya-ob-obrazovatelnoy-organizatsii/dokumenty/dokumenty-all_982.html"

BOT_TOKEN = os.environ["BOT_TOKEN"]

# Адрес Cloudflare Worker (например https://school-schedule-bot.xxx.workers.dev)
# и общий секрет для доступа к его /api/*
WORKER_URL = os.environ["WORKER_URL"].rstrip("/")
API_SECRET = os.environ["API_SECRET"]
API_HEADERS = {"Authorization": f"Bearer {API_SECRET}"}

# В чат админа отправляем фото для получения file_id, затем удаляем
ADMIN_CHAT_ID = 1334717692

# Интервал проверки сайта с расписанием: 2000 секунд ≈ 33 минуты
SOURCE_CHECK_INTERVAL = 2000

# Часовой пояс Москвы (UTC+3)
MSK_TZ = timezone(timedelta(hours=3))

# Сайт школы проверяем только в этом диапазоне часов по МСК: [START, END)
ACTIVE_HOURS_START = 12
ACTIVE_HOURS_END = 22

SLIDES_COUNT = 5

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

DATE_RE = re.compile(r'\d{1,2}\.\d{1,2}\.\d{4}')
ZAMEN_RE = re.compile(r'замен', re.IGNORECASE)
PDF_LINK_RE = re.compile(r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', re.IGNORECASE)

WORK = Path("work")
WORK.mkdir(exist_ok=True)

session = requests.Session()
retries = Retry(total=3, backoff_factor=0.5, status_forcelist=[500, 502, 503, 504])
session.mount("https://", HTTPAdapter(max_retries=retries, pool_connections=10, pool_maxsize=10))

# ============================================================
# CLASS -> SLIDE
# ============================================================

CLASS_TO_SLIDE = {
    "5А": 1, "5Б": 1, "5В": 1, "5Г": 1, "5Д": 1,
    "5Е": 1, "5Ж": 1, "5З": 1, "6А": 1, "6Б": 1,

    "6В": 2, "6Г": 2, "6Д": 2, "6Е": 2, "6Ж": 2,
    "6З": 2, "7А": 2, "7Б": 2, "7В": 2, "7Г": 2,

    "7Д": 3, "7Е": 3, "7Ж": 3, "7И": 3, "8А": 3,
    "8Б": 3, "8В": 3, "8Г": 3, "8Д": 3, "8Ж": 3,

    "8З": 4, "9А": 4, "9Б": 4, "9В": 4, "9Г": 4,
    "9Д": 4, "9Е": 4, "10А": 4, "10Б": 4, "11А": 4,

    "11Б": 5,
}

# ============================================================
# TELEGRAM
# ============================================================

TG_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"


def telegram(method, data=None, upload=None):
    url = f"{TG_URL}/{method}"

    for attempt in range(5):
        try:
            if upload is not None:
                upload_path = Path(upload)
                with upload_path.open("rb") as fh:
                    response = session.post(
                        url,
                        data=data or {},
                        files={"photo": (upload_path.name, fh, "image/jpeg")},
                        timeout=(10, 30),
                    )
            else:
                response = session.post(url, data=data or {}, timeout=(10, 30))

            if response.status_code == 429:
                try:
                    retry_after = (
                        response.json()
                        .get("parameters", {})
                        .get("retry_after", 5)
                    )
                except Exception:
                    retry_after = 5

                print(f"Telegram rate limit, ждём {retry_after} сек.")
                time.sleep(retry_after)
                continue

            response.raise_for_status()
            result = response.json()

            if not result.get("ok"):
                raise RuntimeError(f"Telegram API error: {result}")

            return result["result"]

        except requests.HTTPError as e:
            # 4xx (бот заблокирован, чат не найден и т.п.) повтором не лечится —
            # сразу отдаём ошибку наверх, не тратя 5 попыток и 4 секунды.
            status = getattr(e.response, "status_code", None)
            if attempt == 4 or (status is not None and 400 <= status < 500):
                raise
            time.sleep(1)
        except Exception:
            if attempt == 4:
                raise
            time.sleep(1)

    raise RuntimeError("Telegram API failed")


def send_message(chat_id, text, keyboard=None):
    data = {"chat_id": chat_id, "text": text}
    if keyboard is not None:
        data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
    return telegram("sendMessage", data)


def send_photo(chat_id, photo_path=None, file_id=None, caption=None, keyboard=None):
    data = {"chat_id": chat_id}
    if caption:
        data["caption"] = caption
    if keyboard is not None:
        data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
    if file_id:
        data["photo"] = file_id
        return telegram("sendPhoto", data)
    if photo_path:
        return telegram("sendPhoto", data, upload=photo_path)
    raise ValueError("Нужно передать photo_path или file_id")


def delete_message(chat_id, message_id):
    return telegram("deleteMessage", {
        "chat_id": chat_id,
        "message_id": message_id,
    })


REMOVE_KEYBOARD = {"remove_keyboard": True}


# ============================================================
# STATE (хранится в Cloudflare D1, доступ через Worker /api/state)
# ============================================================
#
# В памяти состояние имеет ту же форму, что и раньше в state.json,
# поэтому остальной код не изменился. При сохранении в Worker
# отправляются только изменения.

def empty_slide():
    return {"hash": None, "file_id": None}


def load_state():
    response = session.get(f"{WORKER_URL}/api/state", headers=API_HEADERS, timeout=(10, 30))
    response.raise_for_status()
    data = response.json()

    slides = [empty_slide() for _ in range(SLIDES_COUNT)]
    for row in data.get("slides", []):
        num = int(row["num"])
        if 1 <= num <= SLIDES_COUNT:
            slides[num - 1] = {"hash": row.get("hash"), "file_id": row.get("file_id")}

    meta = data.get("meta", {})
    try:
        last_check = float(meta.get("last_source_check") or 0)
    except ValueError:
        last_check = 0

    state = {
        "last_source_check": last_check,
        "users": {
            str(u["id"]): {
                "class": u.get("class"),
                "sent": u.get("sent"),
                "want_schedule": bool(u.get("want_schedule")),
            }
            for u in data.get("users", [])
        },
        "latest": {
            "source_date": meta.get("source_date"),
            "slides": slides,
        },
    }
    return state, copy.deepcopy(state), data.get("broadcasts", [])


def post_state(payload):
    response = session.post(
        f"{WORKER_URL}/api/state", headers=API_HEADERS, json=payload, timeout=(10, 30)
    )
    response.raise_for_status()
    return response.json()


def save_state(state, original):
    payload = {
        "meta": {
            "last_source_check": state["last_source_check"],
            "source_date": state["latest"]["source_date"],
        },
        "slides": [
            {"num": i + 1, "hash": s.get("hash"), "file_id": s.get("file_id")}
            for i, s in enumerate(state["latest"]["slides"])
        ],
        "user_updates": [],
        "delete_users": [],
    }

    for user_key, old in original["users"].items():
        new = state["users"].get(user_key)
        if new is None:
            payload["delete_users"].append(user_key)
        elif new.get("sent") != old.get("sent") or bool(new.get("want_schedule")) != old.get("want_schedule"):
            payload["user_updates"].append({
                "id": user_key,
                # условие: класс не поменялся, пока работал скрипт
                "class": old.get("class"),
                "sent": new.get("sent"),
                "want_schedule": bool(new.get("want_schedule")),
            })

    result = post_state(payload)
    print(f"Состояние сохранено в Cloudflare ({result.get('statements')} операций).")


# ============================================================
# ADMIN BROADCASTS (/broadcast ставит текст в очередь в Worker)
# ============================================================

def process_broadcasts(state, broadcasts):
    if not broadcasts:
        return False

    # Сначала помечаем рассылки выполненными: лучше не отправить,
    # чем отправить всем дважды, если запуск упадёт посередине.
    post_state({"done_broadcasts": [b["id"] for b in broadcasts]})

    changed = False
    for item in broadcasts:
        broadcast_text = item["text"]
        subscribers = list(state.get("users", {}).keys())
        success_count = 0
        fail_count = 0

        for sub_id in subscribers:
            try:
                send_message(int(sub_id), broadcast_text)
                success_count += 1
                time.sleep(0.05)  # небольшая задержка от лимитов спама
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code in (403, 400):
                    print(f"Удаляем пользователя {sub_id} (заблокировал бота во время рассылки).")
                    if sub_id in state["users"]:
                        del state["users"][sub_id]
                        changed = True
                    fail_count += 1
                else:
                    print(f"Не удалось отправить пользователю {sub_id}: {e}")
                    fail_count += 1
            except Exception as e:
                print(f"Ошибка отправки пользователю {sub_id}: {e}")
                fail_count += 1

        try:
            send_message(
                int(item["chat_id"]),
                f"Рассылка завершена.\nУспешно: {success_count}\nОшибок/Удалено: {fail_count}",
            )
        except Exception as e:
            print(f"Не удалось отправить отчёт о рассылке: {e}")

    return changed


# ============================================================
# ============================================================
# PARSE SOURCE PAGE (один запрос → PDF-ссылка + дата расписания)
# ============================================================

def _zamen_contexts(html, radius=200):
    """
    Те же фрагменты, что дал бы re.finditer(r'.{0,200}замен.{0,200}', DOTALL),
    но без посимвольного перебора всей страницы (в разы быстрее на больших HTML).
    """
    occ = [m.start() for m in ZAMEN_RE.finditer(html)]
    n = len(html)
    pos = 0
    i = 0
    while True:
        while i < len(occ) and occ[i] < pos:
            i += 1
        if i >= len(occ):
            return
        start = max(pos, occ[i] - radius)
        # greedy .{0,200}: последнее вхождение «замен», начинающееся в [start, start+radius]
        j = i
        while j + 1 < len(occ) and occ[j + 1] <= start + radius:
            j += 1
        end = min(n, occ[j] + 5 + radius)
        yield html[start:end]
        pos = end
        i = j + 1


def parse_source_page():
    """
    Загружает HTML-страницу школы и одним запросом извлекает:
      • прямую ссылку на PDF расписания замен (кнопка «Скачать»);
      • дату расписания, указанную на странице (DD.MM.YYYY).

    Возвращает кортеж (pdf_url, schedule_date).
    Если что-то не найдено — соответствующее значение None.
    """
    print("Загрузка страницы школы для поиска PDF-ссылки и даты...")

    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    response = session.get(SOURCE_PAGE_URL, headers=headers, timeout=(10, 30))
    response.raise_for_status()
    html = response.text

    # --- 1. Прямая ссылка на PDF ---
    pdf_links = PDF_LINK_RE.findall(html)

    preferred = None
    for link in pdf_links:
        low = link.lower()
        if "zameny" in low or "замен" in low:
            preferred = link
            break

    chosen = preferred or (pdf_links[0] if pdf_links else None)
    pdf_url = urljoin(SOURCE_PAGE_URL, chosen) if chosen else None

    # --- 2. Дата расписания (DD.MM.YYYY) ---
    schedule_date = None

    # Сначала ищем дату в контексте слова «замен» (±200 символов)
    for ctx in _zamen_contexts(html):
        ctx_dates = DATE_RE.findall(ctx)
        if ctx_dates:
            schedule_date = ctx_dates[-1]
            break

    # Если не нашли рядом с «замен» — берём последнюю дату на странице
    if not schedule_date:
        all_dates = DATE_RE.findall(html)
        if all_dates:
            schedule_date = all_dates[-1]

    print(f"  PDF-ссылка : {pdf_url}")
    print(f"  Дата на стр.: {schedule_date}")
    return pdf_url, schedule_date


# ============================================================
# PDF DOWNLOAD (ПРЯМАЯ ССЫЛКА, БЕЗ БРАУЗЕРА)
# ============================================================

def download_pdf(pdf_url):
    target = WORK / "source.pdf"
    if target.exists():
        target.unlink()

    print("Скачивание расписания в PDF напрямую с сайта школы...")

    # Метка времени в конце ссылки обходит кэш
    sep = "&" if "?" in pdf_url else "?"
    url = f"{pdf_url}{sep}{int(time.time())}"

    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/pdf,*/*",
        "Referer": SOURCE_PAGE_URL,
    }

    last_error = None

    for attempt in range(5):
        try:
            with session.get(url, headers=headers, timeout=(10, 60), stream=True) as response:
                response.raise_for_status()
                with target.open("wb") as f:
                    for chunk in response.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)

            data = target.read_bytes()
            if len(data) < 1000:
                raise RuntimeError("Скачанный PDF слишком мал.")
            if not data.startswith(b"%PDF"):
                raise RuntimeError("Скачанный файл не является PDF.")

            print(f"PDF скачан: {target} ({len(data)} байт)")
            print("PDF успешно проверен.")
            return target

        except Exception as e:
            last_error = e
            print(f"Попытка скачивания {attempt + 1}/5 не удалась: {e}")
            if target.exists():
                target.unlink()
            time.sleep(2)

    raise RuntimeError(f"Не удалось скачать PDF: {last_error}")


# ============================================================
# PDF -> 5 JPG (ВЫСОКОЕ КАЧЕСТВО)
# ============================================================

def make_schedule(pdf_path):
    print("Рендер PDF в высококачественный JPG (300 DPI)...")
    doc = pymupdf.open(pdf_path)
    slides = []

    try:
        page_count = len(doc)
        print(f"В PDF найдено страниц: {page_count}")

        if page_count < SLIDES_COUNT:
            raise RuntimeError(f"Ожидалось минимум {SLIDES_COUNT} страниц, получено {page_count}.")

        # 300 DPI обеспечивает отличную читаемость шрифтов
        matrix = pymupdf.Matrix(300 / 72, 300 / 72)

        for slide_number in range(1, SLIDES_COUNT + 1):
            page = doc[slide_number - 1]
            pix = page.get_pixmap(
                matrix=matrix,
                alpha=False,
                colorspace=pymupdf.csRGB,
            )

            jpg_path = WORK / f"slide_{slide_number}.jpg"
            # Сохранение в JPG с качеством 95%
            pix.save(str(jpg_path), output="jpg", jpg_quality=95)

            image_hash = hashlib.sha256(jpg_path.read_bytes()).hexdigest()
            slides.append({
                "number": slide_number,
                "path": jpg_path,
                "hash": image_hash,
            })

            print(f"Слайд {slide_number}: {jpg_path.name}, hash={image_hash[:12]}")

        return slides

    finally:
        doc.close()


# ============================================================
# WARMUP CACHE — загружаем все 5 слайдов в Telegram сразу
# ============================================================

def warmup_cache(state, slides):
    """
    Для каждого слайда, у которого hash изменился (или file_id пуст),
    отправляет JPG в чат админа, получает file_id, удаляет сообщение.
    """
    changed = False

    for slide in slides:
        idx = slide["number"] - 1
        old = state["latest"]["slides"][idx]

        if old.get("hash") == slide["hash"] and old.get("file_id"):
            continue

        try:
            result = send_photo(
                ADMIN_CHAT_ID,
                photo_path=slide["path"],
            )

            message_id = result.get("message_id")
            photos = result.get("photo", [])

            if photos:
                new_file_id = photos[-1]["file_id"]
                state["latest"]["slides"][idx]["file_id"] = new_file_id
                state["latest"]["slides"][idx]["hash"] = slide["hash"]
                changed = True
                print(f"Кэш: слайд {slide['number']} file_id сохранён.")
            else:
                print(f"Кэш: слайд {slide['number']} — не удалось получить file_id.")

            if message_id:
                delete_message(ADMIN_CHAT_ID, message_id)

        except Exception as e:
            print(f"Кэш: ошибка загрузки слайда {slide['number']}: {e}")

    return changed


# ============================================================
# SEND ONE SLIDE
# ============================================================

def send_slide(chat_id, slide_number, slide_path, file_id=None, caption=None, keyboard=None):
    if file_id:
        return send_photo(chat_id, file_id=file_id, caption=caption, keyboard=keyboard)
    else:
        return send_photo(chat_id, photo_path=slide_path, caption=caption, keyboard=keyboard)


# ============================================================
# ============================================================
# BROADCAST
# ============================================================

def broadcast(state, slides, schedule_changed):
    users = state["users"]

    for user_key, user in list(users.items()):
        try:
            chat_id = int(user_key)
            selected_class = user.get("class")
            if not selected_class or selected_class not in CLASS_TO_SLIDE:
                user["want_schedule"] = False
                continue

            slide_number = CLASS_TO_SLIDE[selected_class]
            index = slide_number - 1
            current_slide = slides[index]
            current_hash = current_slide["hash"]
            old_user_hash = user.get("sent")
            want_schedule = bool(user.get("want_schedule"))

            should_send = False
            is_new_alert = False

            if want_schedule:
                should_send = True
            elif schedule_changed and old_user_hash != current_hash:
                should_send = True
                is_new_alert = True

            if not should_send:
                continue

            cached_file_id = state["latest"]["slides"][index].get("file_id")

            if is_new_alert:
                caption = f"Доступно новое расписание «{selected_class}»!"
            else:
                caption = f"Расписание «{selected_class}»"

            # При любой отправке расписания прячем кнопки
            result = send_slide(
                chat_id,
                slide_number,
                current_slide["path"],
                file_id=cached_file_id,
                caption=caption,
                keyboard=REMOVE_KEYBOARD,
            )

            # Если кэша не было (warmup не удался) — запоминаем file_id
            # из этой отправки, чтобы не загружать файл заново каждому пользователю
            if not cached_file_id and result and result.get("photo"):
                cache = state["latest"]["slides"][index]
                cache["file_id"] = result["photo"][-1]["file_id"]
                cache["hash"] = current_hash

            user["sent"] = current_hash
            user["want_schedule"] = False

            print(
                f"Расписание слайда {slide_number} "
                f"отправлено пользователю {chat_id} "
                f"(класс {selected_class})."
            )

        except requests.HTTPError as e:
            print(f"Ошибка Telegram для {user_key}: {e}")
            response = getattr(e, "response", None)
            if response is not None and response.status_code in (403, 400):
                print(f"Удаляем пользователя {user_key}: бот заблокирован.")
                users.pop(user_key, None)

        except Exception as e:
            print(f"Ошибка отправки пользователю {user_key}: {e}")


# ============================================================
# MAIN
# ============================================================

def main():
    print("=" * 60)
    print("School Schedule Bot (GitHub Actions: сайт школы + рассылки)")
    print("=" * 60)

    # Сообщения пользователей обрабатывает Cloudflare Worker (webhook).
    # Здесь: очередь /broadcast, проверка сайта, рассылка нового расписания.
    state, original, broadcasts = load_state()
    state_changed = False

    # 1. Рассылки админа из очереди
    if process_broadcasts(state, broadcasts):
        state_changed = True

    # 2. Решаем, идти ли на сайт за новым расписанием
    now = time.time()
    time_since_last_check = now - state.get("last_source_check", 0)

    # Проверяем, есть ли запросы на слайды, которых вообще нет в кэше
    needs_source = False
    for user in state["users"].values():
        if user.get("want_schedule"):
            cls = user.get("class")
            if cls and cls in CLASS_TO_SLIDE:
                idx = CLASS_TO_SLIDE[cls] - 1
                if not state["latest"]["slides"][idx].get("file_id"):
                    needs_source = True
                    break
            else:
                user["want_schedule"] = False
                state_changed = True

    # Вычисляем текущее московское время (UTC+3)
    msk_now = datetime.now(MSK_TZ)
    # Проверяем диапазон активных часов (по умолчанию 12:00–22:00 МСК)
    is_active_hours = (ACTIVE_HOURS_START <= msk_now.hour < ACTIVE_HOURS_END)

    # Скачивание происходит ТОЛЬКО в активные часы И:
    # либо прошло SOURCE_CHECK_INTERVAL секунд, либо слайда вообще нет в кэше.
    should_fetch_source = is_active_hours and (
        time_since_last_check >= SOURCE_CHECK_INTERVAL or needs_source
    )

    if should_fetch_source:
        print(f"Идем проверять источник расписания (МСК: {msk_now.strftime('%H:%M:%S')}, прошло {int(time_since_last_check)}с)...")
        schedule_changed = False

        try:
            pdf_url, page_date = parse_source_page()

            if not pdf_url:
                raise RuntimeError("На странице школы не найдена ссылка на PDF.")

            # Быстрая проверка: если дата на странице не изменилась
            # и нет срочных запросов — пропускаем тяжёлое скачивание PDF
            saved_date = state["latest"].get("source_date")
            if page_date and page_date == saved_date and not needs_source:
                print(f"Дата расписания не изменилась ({page_date}), пропуск скачивания PDF.")
                state["last_source_check"] = now
                state_changed = True
            else:
                if page_date:
                    print(f"Дата расписания: {page_date} (сохранённая: {saved_date})")

                pdf_path = download_pdf(pdf_url)
                slides = make_schedule(pdf_path)

                for slide in slides:
                    idx = slide["number"] - 1
                    if state["latest"]["slides"][idx].get("hash") != slide["hash"]:
                        schedule_changed = True

                print("Расписание изменилось." if schedule_changed else "Расписание не изменилось.")

                # Загружаем все 5 слайдов в кэш Telegram
                if warmup_cache(state, slides):
                    state_changed = True

                # Рассылаем тем, кому нужно новое расписание
                broadcast(state, slides, schedule_changed)

                if page_date:
                    state["latest"]["source_date"] = page_date

                state["last_source_check"] = now
                state_changed = True

        except Exception as e:
            print(f"Ошибка расписания: {e}")
            print("Старое расписание сохранено.")
    else:
        if not is_active_hours:
            reason = (
                f"не входит в диапазон {ACTIVE_HOURS_START}:00-{ACTIVE_HOURS_END}:00 МСК "
                f"({msk_now.strftime('%H:%M')})"
            )
        else:
            reason = f"прошло всего {int(time_since_last_check)}с из требуемых {SOURCE_CHECK_INTERVAL}с"
        print(f"Пропуск скачивания расписания ({reason})")

    # 3. Сохраняем состояние
    if state_changed:
        save_state(state, original)
    else:
        print("Изменений состояния нет.")

    print("=" * 60)
    print("Готово.")
    print("=" * 60)


if __name__ == "__main__":
    main()
