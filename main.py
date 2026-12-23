import base64
import hashlib
import logging
import os
import random
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

import requests
import telebot
from dotenv import load_dotenv, set_key
from telebot.apihelper import ApiTelegramException
from telebot.types import (
    ReplyKeyboardMarkup,
    InlineKeyboardMarkup,
    InlineKeyboardButton
)


# ================= SETTINGS =================

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"

load_dotenv(ENV_FILE)


def ask(name, title, check=None):
    """Спрашивает значение в консоли, пока check его не примет, и сохраняет в .env."""

    while True:
        value = input(f"\n{title}\n> ").strip()

        if not check:
            break

        try:
            if value and check(value).ok:
                break
            print("Не подошёл. Скопируйте токен целиком и вставьте ещё раз.")

        except (requests.RequestException, ValueError):
            print("Не удалось проверить. Проверьте интернет и вставьте токен ещё раз.")

    if value:
        set_key(ENV_FILE, name, value)
        os.environ[name] = value


def first_run():
    print("Первый запуск. Вставьте токены, они сохранятся в файл .env на этом компьютере.")

    ask(
        "BOT_TOKEN",
        "Токен бота от @BotFather:",
        lambda token: requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15)
    )
    ask(
        "CRYPTO_TOKEN",
        "Токен оплаты: @CryptoBot -> Crypto Pay -> My Apps:",
        lambda token: requests.get(
            "https://pay.crypt.bot/api/getMe",
            headers={"Crypto-Pay-API-Token": token},
            timeout=15
        )
    )
    ask("CF_ACCOUNT_ID", "Cloudflare Account ID (если нет, просто нажмите Enter):")

    if os.getenv("CF_ACCOUNT_ID"):
        ask("CF_API_TOKEN", "Cloudflare API Token:")


if not (os.getenv("BOT_TOKEN") and os.getenv("CRYPTO_TOKEN")):
    if not (sys.stdin and sys.stdin.isatty()):
        raise SystemExit(
            "Нужны BOT_TOKEN и CRYPTO_TOKEN. "
            "Задайте их в настройках хостинга или в файле .env (образец в .env.example)."
        )
    first_run()

BOT_TOKEN = os.getenv("BOT_TOKEN")
CRYPTO_TOKEN = os.getenv("CRYPTO_TOKEN")
CF_ACCOUNT_ID = os.getenv("CF_ACCOUNT_ID")
CF_API_TOKEN = os.getenv("CF_API_TOKEN")
FAL_KEY = os.getenv("FAL_KEY")

USE_CLOUDFLARE = bool(CF_ACCOUNT_ID and CF_API_TOKEN)

DB_PATH = os.getenv("DB_PATH") or str(BASE_DIR / "bot.db")

PREMIUM_ID = "5442702885"

PRODUCT = "ELITE AI"

# Кнопка: (цена в USDT, сколько картинок)
TARIFFS = {
    "0.5$": ("0.5", 20),
    "2.49$": ("2.49", 110),
    "4.99$": ("4.99", 240)
}

# Кто первым откроет ссылку с этим кодом, получит картинки для проверки бота
OWNER_CODE = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:16]
OWNER_CREDITS = 100

# Бесплатная нейросеть: около 95 картинок 1024x1024 в сутки на весь бот
CF_MODEL = "@cf/black-forest-labs/flux-2-klein-4b"

# Платная нейросеть. Одна картинка 1024x1024: medium ~0.013$, low ~0.006$, high ~0.053$.
# Меняя качество, пересчитайте TARIFFS, чтобы пакет не стоил вам дороже его цены.
FAL_MODEL = "openai/gpt-image-2.5/flare/text-to-image"
IMAGE_QUALITY = "medium"

DRAW_WORKERS = 2  # лимит одновременных запросов у нового аккаунта fal.ai

INVOICE_TTL = 24 * 60 * 60  # сколько секунд счёт можно оплатить
CHECK_INTERVAL = 5


# ================= BANNERS =================

START_BANNER = BASE_DIR / "banner_start.jpg"
BUY_BANNER = BASE_DIR / "banner_buy.jpg"
FAQ_BANNER = BASE_DIR / "banner_faq.jpg"
PROFILE_BANNER = BASE_DIR / "banner_profile.jpg"


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("bot")

bot = telebot.TeleBot(BOT_TOKEN)


# ================= DATABASE =================

# Статусы счёта:
#   active    - ждём оплату
#   paid      - оплачен, клиенту ещё не сообщили
#   delivered - оплачен, клиенту сообщили
#   expired   - срок оплаты вышел

def db(sql, params=()):
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        return conn.execute(sql, params).fetchall()


db("""
    CREATE TABLE IF NOT EXISTS invoices (
        invoice_id INTEGER PRIMARY KEY,
        user_id    INTEGER NOT NULL,
        status     TEXT    NOT NULL,
        pay_url    TEXT,
        created_at INTEGER NOT NULL DEFAULT 0,
        credits    INTEGER NOT NULL DEFAULT 20
    )
""")

# База, созданная до появления генерации
if "credits" not in [column[1] for column in db("PRAGMA table_info(invoices)")]:
    db("ALTER TABLE invoices ADD COLUMN credits INTEGER NOT NULL DEFAULT 20")

# Списанные картинки: pending - рисуется сейчас, done - отправлена клиенту
db("""
    CREATE TABLE IF NOT EXISTS generations (
        id         INTEGER PRIMARY KEY,
        user_id    INTEGER NOT NULL,
        status     TEXT    NOT NULL,
        created_at INTEGER NOT NULL
    )
""")


def set_status(invoice_id, status):
    db("UPDATE invoices SET status = ? WHERE invoice_id = ?", (status, invoice_id))


def balance(user_id):
    return db(
        "SELECT"
        " (SELECT COALESCE(SUM(credits), 0) FROM invoices"
        "  WHERE user_id = ? AND status IN ('paid', 'delivered'))"
        " - (SELECT COUNT(*) FROM generations WHERE user_id = ?)",
        (user_id, user_id)
    )[0][0]


def owner_claimed():
    return bool(db("SELECT 1 FROM invoices WHERE invoice_id < 0"))


credit_lock = threading.Lock()


def take_credit(user_id):
    """Списывает картинку: "ok", "busy" (предыдущая ещё рисуется) или "empty"."""

    with credit_lock:
        if db(
            "SELECT 1 FROM generations WHERE user_id = ? AND status = 'pending'",
            (user_id,)
        ):
            return "busy"

        if balance(user_id) <= 0:
            return "empty"

        db(
            "INSERT INTO generations (user_id, status, created_at) VALUES (?, 'pending', ?)",
            (user_id, int(time.time()))
        )
        return "ok"


def confirm_credit(user_id):
    db("UPDATE generations SET status = 'done' WHERE user_id = ? AND status = 'pending'", (user_id,))


def refund_credit(user_id):
    db("DELETE FROM generations WHERE user_id = ? AND status = 'pending'", (user_id,))


# ================= CRYPTO PAY =================

def crypto_pay(http_method, api_method, **kwargs):
    r = requests.request(
        http_method,
        f"https://pay.crypt.bot/api/{api_method}",
        headers={"Crypto-Pay-API-Token": CRYPTO_TOKEN},
        timeout=15,
        **kwargs
    )
    res = r.json()

    if not res.get("ok"):
        raise RuntimeError(f"Crypto Pay {api_method}: {res}")

    return res["result"]


def get_pay_url(amount, credits, user_id):
    """Ссылка на оплату. Если по этому тарифу уже есть открытый счёт, вернёт его."""

    rows = db(
        "SELECT pay_url FROM invoices"
        " WHERE user_id = ? AND credits = ? AND status = 'active' AND created_at > ?"
        " ORDER BY created_at DESC LIMIT 1",
        (user_id, credits, int(time.time()) - INVOICE_TTL)
    )
    if rows:
        return rows[0][0]

    invoice = crypto_pay("POST", "createInvoice", json={
        "asset": "USDT",
        "amount": float(amount),
        "description": PRODUCT,
        "payload": str(user_id),
        "expires_in": INVOICE_TTL
    })

    db(
        "INSERT OR REPLACE INTO invoices"
        " (invoice_id, user_id, status, pay_url, created_at, credits)"
        " VALUES (?, ?, 'active', ?, ?, ?)",
        (
            invoice["invoice_id"],
            user_id,
            invoice["bot_invoice_url"],
            int(time.time()),
            credits
        )
    )
    log.info("Счёт %s создан для %s", invoice["invoice_id"], user_id)

    return invoice["bot_invoice_url"]


def credits_for(amount):
    """Сколько картинок положено за оплаченную сумму."""

    return max(
        (credits for price, credits in TARIFFS.values() if float(price) <= float(amount)),
        default=20
    )


def import_invoices():
    """Подтягивает из Crypto Pay счета, которых нет в базе.

    Так покупки не теряют те, кто платил до появления базы или если файл базы пропал.
    """

    for status, local_status in (("paid", "delivered"), ("active", "active")):
        offset = 0

        while True:
            items = crypto_pay("GET", "getInvoices", params={
                "status": status,
                "offset": offset,
                "count": 1000
            })["items"]

            for item in items:
                payload = item.get("payload") or ""

                if item.get("description") == PRODUCT and payload.isdigit():
                    db(
                        "INSERT OR IGNORE INTO invoices (invoice_id, user_id, status, credits)"
                        " VALUES (?, ?, ?, ?)",
                        (
                            item["invoice_id"],
                            int(payload),
                            local_status,
                            credits_for(item["amount"])
                        )
                    )

            if len(items) < 1000:
                break

            offset += 1000


# ================= CHECKER =================

def update_statuses():
    ids = [row[0] for row in db("SELECT invoice_id FROM invoices WHERE status = 'active'")]

    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]

        items = crypto_pay("GET", "getInvoices", params={
            "invoice_ids": ",".join(map(str, chunk)),
            "count": len(chunk)
        })["items"]

        for item in items:
            if item["status"] in ("paid", "expired"):
                set_status(item["invoice_id"], item["status"])
                log.info("Счёт %s: %s", item["invoice_id"], item["status"])


def deliver_paid():
    for invoice_id, user_id, credits in db(
        "SELECT invoice_id, user_id, credits FROM invoices WHERE status = 'paid'"
    ):
        try:
            bot.send_message(
                user_id,
                f"Оплата подтверждена ✅\nНачислено картинок: {credits}\n\n"
                "Нажмите «СОЗДАТЬ КАРТИНКУ» и опишите, что нарисовать.",
                reply_markup=panel()
            )

        except Exception as e:
            log.warning("Не удалось сообщить об оплате %s: %s", user_id, e)

            # 400/403: чат недоступен или бот заблокирован, повторять бесполезно.
            # Картинки уже на балансе, человек увидит их, когда вернётся.
            # При любой другой ошибке попробуем снова через CHECK_INTERVAL.
            if not (isinstance(e, ApiTelegramException) and e.error_code in (400, 403)):
                continue

        set_status(invoice_id, "delivered")


def checker():
    imported = False

    while True:
        try:
            if not imported:
                import_invoices()
                imported = True

            update_statuses()
            deliver_paid()

        except Exception:
            log.exception("Ошибка проверки оплат")

        time.sleep(CHECK_INTERVAL)


# ================= MENU =================

def panel():
    kb = ReplyKeyboardMarkup(resize_keyboard=True)

    kb.add("СОЗДАТЬ КАРТИНКУ")
    kb.add("ПРИОБРЕСТИ ELITE AI")
    kb.add("ПРОФИЛЬ", "F.A.Q")

    return kb


def tariffs():
    kb = ReplyKeyboardMarkup(resize_keyboard=True)

    kb.add("0.5$", "2.49$")
    kb.add("4.99$")
    kb.add("⬅️ Назад")

    return kb


def tariffs_text(title):
    lines = [f"{button} — картинок: {credits}" for button, (_, credits) in TARIFFS.items()]

    return title + "\n\n" + "\n".join(lines)


def send_banner(chat_id, banner, caption, kb):
    with open(banner, "rb") as photo:
        bot.send_photo(chat_id, photo, caption=caption, reply_markup=kb)


# ================= START =================

@bot.message_handler(commands=["start"])
def start(message):
    user_id = message.from_user.id
    drawing.discard(user_id)

    if message.text == f"/start {OWNER_CODE}" and not owner_claimed():
        # Отрицательный номер не пересечётся со счетами Crypto Pay
        db(
            "INSERT INTO invoices (invoice_id, user_id, status, credits)"
            " VALUES (?, ?, 'delivered', ?)",
            (-user_id, user_id, OWNER_CREDITS)
        )
        bot.send_message(
            message.chat.id,
            f"Вы владелец ✅ Начислено картинок для проверки: {OWNER_CREDITS}"
        )

    send_banner(
        message.chat.id,
        START_BANNER,
        "🏆 Добро пожаловать! в Главное меню 🏆",
        panel()
    )


# ================= BUY =================

def buy(message):
    user_id = message.from_user.id
    price, credits = TARIFFS[message.text]

    try:
        pay_url = get_pay_url(price, credits, user_id)

    except Exception:
        log.exception("Не удалось создать счёт для %s", user_id)
        bot.send_message(
            message.chat.id,
            "Не удалось создать счёт ⚠️ Попробуйте ещё раз через минуту."
        )
        return

    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("💳 ОПЛАТИТЬ СЧЁТ", url=pay_url))

    send_banner(
        message.chat.id,
        BUY_BANNER,
        f"Счёт {price}$ создан\n\nПосле оплаты вы получите картинок: {credits}",
        kb
    )


# ================= DRAW =================

# Кто нажал «СОЗДАТЬ КАРТИНКУ»: их сообщения считаем описаниями
drawing = set()

# Картинка рисуется долго, поэтому отдельно от обработки сообщений
draw_pool = ThreadPoolExecutor(max_workers=DRAW_WORKERS)


class PromptRejected(Exception):
    pass


class DailyLimit(Exception):
    pass


def generate_image(prompt):
    """Рисует в Cloudflare, при исчерпанном лимите в fal.ai, а без ключей в Pollinations."""

    if USE_CLOUDFLARE:
        try:
            return cloudflare_image(prompt)

        except DailyLimit:
            if not FAL_KEY:
                raise

    if FAL_KEY:
        return fal_image(prompt)

    return pollinations_image(prompt)


def cloudflare_image(prompt):
    r = requests.post(
        f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/{CF_MODEL}",
        headers={"Authorization": f"Bearer {CF_API_TOKEN}"},
        # Модель принимает только multipart/form-data
        files={
            "prompt": (None, prompt),
            "width": (None, "1024"),
            "height": (None, "1024")
        },
        timeout=120
    )

    if r.ok:
        return base64.b64decode(r.json()["result"]["image"])

    try:
        codes = {error["code"] for error in r.json()["errors"]}
    except (ValueError, KeyError, TypeError):
        codes = set()

    if 3030 in codes:
        raise PromptRejected

    # В документации код 3036, на деле приходит 4006
    if codes & {3036, 4006}:
        raise DailyLimit

    raise RuntimeError(f"Cloudflare {r.status_code}: {r.text[:500]}")


def fal_image(prompt):
    r = requests.post(
        f"https://fal.run/{FAL_MODEL}",
        headers={"Authorization": f"Key {FAL_KEY}"},
        json={
            "prompt": prompt,
            "image_size": {"width": 1024, "height": 1024},
            "quality": IMAGE_QUALITY,
            "output_format": "jpeg"
        },
        timeout=180
    )

    if r.status_code == 422 and (
        "content_policy_violation" in r.text or "no_media_generated" in r.text
    ):
        raise PromptRejected

    if not r.ok:
        raise RuntimeError(f"fal.ai {r.status_code}: {r.text[:500]}")

    image = requests.get(r.json()["images"][0]["url"], timeout=60)
    image.raise_for_status()

    return image.content


pollinations_lock = threading.Lock()


def pollinations(http_method, url, **kwargs):
    """Запрос без ключа. Сервис пускает раз в 45 секунд, поэтому ждём свою очередь."""

    for _ in range(4):
        r = requests.request(http_method, url, timeout=120, **kwargs)

        if r.ok:
            return r

        wait = int(r.headers.get("Retry-After", 45))

        if r.status_code not in (402, 429, 503) or wait > 90:
            break

        time.sleep(wait + 1)

    raise RuntimeError(f"Pollinations {r.status_code}: {r.text[:300]}")


def pollinations_image(prompt):
    with pollinations_lock:
        # Модель знает только английский
        if not prompt.isascii():
            try:
                prompt = pollinations("POST", "https://text.pollinations.ai/", json={
                    "messages": [
                        {
                            "role": "system",
                            "content": "Translate the image description into English. "
                                       "Reply with the translation only."
                        },
                        {"role": "user", "content": prompt}
                    ]
                }).text.strip() or prompt

            except (RuntimeError, requests.RequestException) as e:
                log.warning("Не удалось перевести описание, рисую как есть: %s", e)

        # Описание передаётся в адресе, слишком длинный адрес сервер не примет
        r = pollinations(
            "GET",
            "https://image.pollinations.ai/prompt/" + quote(prompt[:1000], safe=""),
            params={
                "width": 768,
                "height": 768,
                "seed": random.randrange(10 ** 9),
                "safe": "true"
            }
        )

    if not r.headers.get("Content-Type", "").startswith("image/"):
        raise RuntimeError(f"Pollinations вернул не картинку: {r.text[:300]}")

    return r.content


def draw(chat_id, user_id, prompt):
    try:
        image = generate_image(prompt)

        bot.send_photo(
            chat_id,
            image,
            caption=f"Готово ✅ Осталось картинок: {balance(user_id)}\n\n"
                    "Чтобы создать ещё одну, пришлите новое описание."
        )

    except PromptRejected:
        refund_credit(user_id)
        bot.send_message(
            chat_id,
            "Нейросеть отклонила это описание ⚠️ Картинка не списана, попробуйте описать иначе."
        )

    except DailyLimit:
        refund_credit(user_id)
        log.warning("Бесплатный лимит Cloudflare на сегодня исчерпан")
        bot.send_message(
            chat_id,
            "Нейросеть исчерпала дневной лимит ⏳ Картинка не списана, попробуйте завтра."
        )

    except Exception:
        refund_credit(user_id)
        log.exception("Не удалось создать картинку для %s", user_id)
        bot.send_message(
            chat_id,
            "Не получилось создать картинку ⚠️ Она не списана, попробуйте ещё раз чуть позже."
        )

    else:
        confirm_credit(user_id)


def offer_tariffs(chat_id):
    bot.send_message(
        chat_id,
        tariffs_text("У вас нет доступных картинок. Выберите тариф 👇"),
        reply_markup=tariffs()
    )


def ask_prompt(message):
    left = balance(message.from_user.id)

    if left <= 0:
        offer_tariffs(message.chat.id)
        return

    drawing.add(message.from_user.id)

    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add("⬅️ Назад")

    bot.send_message(
        message.chat.id,
        f"Опишите, что нарисовать 🎨\nОсталось картинок: {left}\n\n"
        "Например: рыжий кот в скафандре на Луне, реалистичное фото",
        reply_markup=kb
    )


def start_drawing(message):
    user_id = message.from_user.id
    result = take_credit(user_id)

    if result == "busy":
        bot.send_message(message.chat.id, "Ещё рисую предыдущую картинку, подождите немного ⏳")

    elif result == "empty":
        drawing.discard(user_id)
        offer_tariffs(message.chat.id)

    else:
        draw_pool.submit(draw, message.chat.id, user_id, message.text)
        bot.send_message(message.chat.id, "Рисую 🎨 Пришлю картинку, как только будет готова.")


# ================= TEXT =================

BUTTONS = {
    "СОЗДАТЬ КАРТИНКУ", "ПРИОБРЕСТИ ELITE AI", "ПРОФИЛЬ", "F.A.Q", "⬅️ Назад",
    *TARIFFS
}


@bot.message_handler(content_types=["text"])
def handler(message):
    text = message.text

    if text in BUTTONS:
        drawing.discard(message.from_user.id)

    # DRAW
    if text == "СОЗДАТЬ КАРТИНКУ":
        ask_prompt(message)

    # BUY
    elif text == "ПРИОБРЕСТИ ELITE AI":
        bot.send_message(
            message.chat.id,
            tariffs_text("Выберите тариф"),
            reply_markup=tariffs()
        )

    elif text in TARIFFS:
        buy(message)

    # FAQ
    elif text == "F.A.Q":
        send_banner(
            message.chat.id,
            FAQ_BANNER,
            "⚜️ 1. Что мы предлагаем? Создание картинок по вашему описанию прямо в боте, пакеты от 0.5$."
            "\n\n ⚜️ 2. Почему выбрать нас? Мы собираем лучшие нейросети и удобный доступ без лишних сложностей. "
            "\n\n ⚜️️3. Какие нейросети доступны? Сейчас это создание изображений."
            "\n\n ⚜️4. Это обычные нейросети? Нет. Мы отбираем решения, которые реально дают результат."
            "\n\n ⚜️5. Для кого этот доступ? Для дизайнеров, создателей контента, предпринимателей и всех, кто работает с AI."
            "\n\n ⚜️6. Зачем покупать доступ? Чтобы экономить время и использовать мощные инструменты в одном месте."
            "\n\n ⚜️7. Будут ли обновления? Да. База развивается и пополняется новыми возможностями."
            "\n\n ⚜️8. Это сложно использовать? Нет. Всё сделано максимально просто и понятно."
            "\n\n ⚜️9. Можно ли использовать для работы? Да. AI помогает ускорять задачи и создавать больше."
            "\n\n ⚜️10. Почему именно сейчас? AI развивается каждый день. Ранний доступ даёт преимущество.",
            panel()
        )

    # PROFILE
    elif text == "ПРОФИЛЬ":
        u = message.from_user
        username = f"@{u.username}" if u.username else "не указан"

        send_banner(
            message.chat.id,
            PROFILE_BANNER,
            f" 👤ВАШ ПРОФИЛЬ!\n\n📟ID: {u.id}\n\n🎫User: {username}"
            f"\n\n🎨Осталось картинок: {balance(u.id)}",
            panel()
        )

    elif text == "⬅️ Назад":
        bot.send_message(message.chat.id, "Главное меню", reply_markup=panel())

    elif message.from_user.id in drawing:
        start_drawing(message)

    elif message.chat.type == "private":
        bot.send_message(
            message.chat.id,
            "Чтобы нарисовать картинку, нажмите «СОЗДАТЬ КАРТИНКУ» 👇",
            reply_markup=panel()
        )


if __name__ == "__main__":
    while True:
        try:
            username = bot.get_me().username
            break

        except requests.RequestException:
            log.warning("Нет связи с Telegram, пробую ещё раз через 10 секунд")
            time.sleep(10)

        except ApiTelegramException as e:
            if e.error_code not in (401, 404):
                raise

            raise SystemExit(
                "Telegram не принял токен бота. Возьмите новый у @BotFather "
                "и замените им старый: на своём компьютере удалите файл .env и запустите "
                "бота снова, на хостинге поменяйте BOT_TOKEN в настройках."
            )

    # Бот остановился посреди рисования: возвращаем списанные картинки
    db("DELETE FROM generations WHERE status = 'pending'")

    threading.Thread(target=checker, daemon=True).start()

    if not (USE_CLOUDFLARE or FAL_KEY):
        log.warning(
            "Ключей нейросети нет, рисую через Pollinations: одна картинка в 45 секунд, "
            "с логотипом. Перед продажами добавьте ключи Cloudflare."
        )

    log.info("Бот работает: https://t.me/%s", username)

    if not owner_claimed():
        log.info(
            "Картинки для проверки без оплаты (никому не давайте эту ссылку): "
            "https://t.me/%s?start=%s", username, OWNER_CODE
        )

    bot.infinity_polling()
