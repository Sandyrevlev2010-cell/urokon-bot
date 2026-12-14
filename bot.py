"""UrokON Telegram bot. Single-class timetable with admin review and OCR."""
from __future__ import annotations

import asyncio
import html
import hmac
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytesseract
from PIL import Image, ImageOps
from dotenv import load_dotenv

load_dotenv()
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
import uvicorn

from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)

from database import Database
from schedule import (
    DAY_NAMES,
    Lesson,
    ScheduleParseError,
    format_day,
    parse_lesson_key,
    parse_schedule,
    parse_single_lesson,
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("urokon")

TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().isdigit()
}
CLASS_NAME = os.getenv("CLASS_NAME", "10А").strip() or "10А"
DB_PATH = os.getenv("DB_PATH", "./data/urokon.db")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
TIMEZONE_NAME = os.getenv("TIMEZONE", "Asia/Yekaterinburg")
MAX_PHOTO_BYTES = 10 * 1024 * 1024

try:
    LOCAL_TZ = ZoneInfo(TIMEZONE_NAME)
except ZoneInfoNotFoundError:
    log.warning("Unknown TIMEZONE=%s; using UTC", TIMEZONE_NAME)
    LOCAL_TZ = ZoneInfo("UTC")

if not TOKEN:
    log.warning("BOT_TOKEN is missing. Web service will start in setup mode; Telegram updates are disabled.")
if not DATABASE_URL and os.getenv("RENDER_EXTERNAL_URL"):
    log.warning("DATABASE_URL is missing. Hosted bot will remain in setup mode until PostgreSQL is configured.")
if not ADMIN_IDS:
    log.warning("ADMIN_IDS is empty: no user can access admin commands until it is configured.")

db = Database(DB_PATH, database_url=DATABASE_URL)
# A syntactically valid placeholder lets FastAPI expose /health before the owner
# adds the real token in Render. No Telegram API calls are made in setup mode.
bot = Bot(TOKEN or "123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def is_private(message: Message) -> bool:
    return bool(message.chat and message.chat.type == "private")


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Сегодня", callback_data="schedule:today"),
            InlineKeyboardButton(text="Завтра", callback_data="schedule:tomorrow"),
        ],
        [InlineKeyboardButton(text="Вся неделя", callback_data="schedule:week")],
    ])


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Загрузить фото расписания", callback_data="admin:photo")],
        [InlineKeyboardButton(text="Ввести расписание текстом", callback_data="admin:text")],
        [InlineKeyboardButton(text="Добавить / изменить урок", callback_data="admin:add")],
        [InlineKeyboardButton(text="Удалить урок", callback_data="admin:delete")],
        [InlineKeyboardButton(text="Посмотреть текущее расписание", callback_data="admin:show")],
    ])


def draft_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Опубликовать расписание", callback_data="draft:publish")],
        [InlineKeyboardButton(text="Отменить", callback_data="draft:cancel")],
    ])


def delete_confirm_keyboard(user_id: int, weekday: int, number: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Подтвердить удаление",
            callback_data=f"delete:yes:{weekday}:{number}:{user_id}",
        ),
        InlineKeyboardButton(text="Отмена", callback_data="delete:no"),
    ]])


def local_now() -> datetime:
    return datetime.now(LOCAL_TZ)


def timetable_day_for_offset(offset: int) -> int:
    return (local_now().weekday() + offset) % 7


def timetable_text_for_day(weekday: int) -> str:
    return f"<b>УрокON · {html.escape(CLASS_NAME)}</b>\n" + format_day(weekday, db.get_day(weekday))


def preview_text(lessons: list[Lesson]) -> str:
    sections: list[str] = [f"<b>Предпросмотр расписания · {html.escape(CLASS_NAME)}</b>"]
    for weekday in range(7):
        rows = [lesson for lesson in lessons if lesson.weekday == weekday]
        if rows:
            sections.append(format_day(weekday, rows))
    result = "\n\n".join(sections)
    if len(result) > 3800:
        result = result[:3750] + "\n\n<i>Предпросмотр сокращён. Будут опубликованы все распознанные строки.</i>"
    return result


async def broadcast(text: str) -> tuple[int, int]:
    """Notify active subscribers without allowing one failed chat to stop the broadcast."""
    users = db.subscriber_ids()
    semaphore = asyncio.Semaphore(15)
    sent = 0
    failed = 0

    async def send_one(user_id: int) -> None:
        nonlocal sent, failed
        async with semaphore:
            try:
                await bot.send_message(user_id, text)
                sent += 1
            except TelegramRetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after))
                try:
                    await bot.send_message(user_id, text)
                    sent += 1
                except (TelegramForbiddenError, TelegramBadRequest):
                    db.unsubscribe(user_id)
                    failed += 1
                except Exception:
                    log.exception("Notification retry failed for user_id=%s", user_id)
                    failed += 1
            except (TelegramForbiddenError, TelegramBadRequest):
                db.unsubscribe(user_id)
                failed += 1
            except Exception:
                log.exception("Notification failed for user_id=%s", user_id)
                failed += 1

    await asyncio.gather(*(send_one(user_id) for user_id in users))
    return sent, failed


async def show_week(message: Message) -> None:
    lessons = db.get_all()
    if not lessons:
        await message.answer("Расписание ещё не опубликовано.")
        return
    for weekday in range(7):
        await message.answer(timetable_text_for_day(weekday))


@dp.message(CommandStart())
async def start(message: Message) -> None:
    if not is_private(message):
        await message.answer("Открой бота в личных сообщениях, чтобы подписаться на расписание.")
        return
    db.subscribe(message.from_user.id)
    text = (
        f"Привет! Это <b>УрокON</b> — расписание класса {html.escape(CLASS_NAME)}.\n\n"
        "Выбери расписание кнопками или используй команды:\n"
        "/today — сегодня\n/tomorrow — завтра\n/week — вся неделя\n/stop — отключить уведомления\n"
        "/myid — узнать свой Telegram ID"
    )
    if is_admin(message.from_user.id):
        text += "\n/admin — панель администратора"
    await message.answer(text, reply_markup=main_keyboard())


@dp.message(Command("help"))
async def help_command(message: Message) -> None:
    await message.answer(
        "<b>Команды УрокON</b>\n"
        "/start — подписаться на расписание\n"
        "/today — расписание на сегодня\n"
        "/tomorrow — расписание на завтра\n"
        "/week — расписание на неделю\n"
        "/stop — отключить уведомления\n"
        "/myid — показать Telegram ID\n"
        "/cancel — отменить текущее действие администратора"
        + ("\n/admin — панель администратора" if is_admin(message.from_user.id) else "")
    )


@dp.message(Command("myid"))
async def my_id(message: Message) -> None:
    if not is_private(message):
        await message.answer("Для приватности отправь /myid боту в личных сообщениях.")
        return
    await message.answer(f"Твой Telegram ID: <code>{message.from_user.id}</code>")


@dp.message(Command("stop"))
async def stop_notifications(message: Message) -> None:
    if not is_private(message):
        await message.answer("Отправь /stop боту в личных сообщениях.")
        return
    db.unsubscribe(message.from_user.id)
    await message.answer("Уведомления отключены. Чтобы снова подписаться, отправь /start.")


@dp.message(Command("today"))
async def today(message: Message) -> None:
    await message.answer(timetable_text_for_day(local_now().weekday()))


@dp.message(Command("tomorrow"))
async def tomorrow(message: Message) -> None:
    await message.answer(timetable_text_for_day(timetable_day_for_offset(1)))


@dp.message(Command("week"))
async def week(message: Message) -> None:
    await show_week(message)


@dp.callback_query(F.data.in_({"schedule:today", "schedule:tomorrow", "schedule:week"}))
async def schedule_menu_callback(callback: CallbackQuery) -> None:
    if callback.message is None:
        await callback.answer()
        return
    if callback.data == "schedule:today":
        await callback.message.answer(timetable_text_for_day(local_now().weekday()))
    elif callback.data == "schedule:tomorrow":
        await callback.message.answer(timetable_text_for_day(timetable_day_for_offset(1)))
    else:
        await show_week(callback.message)
    await callback.answer()


@dp.message(Command("admin"))
async def admin_command(message: Message) -> None:
    if not is_private(message) or not is_admin(message.from_user.id):
        await message.answer("Нет доступа.")
        return
    db.set_state(message.from_user.id, None)
    await message.answer("<b>Панель администратора УрокON</b>\nВыбери действие:", reply_markup=admin_keyboard())


@dp.callback_query(F.data.startswith("admin:"))
async def admin_menu_callback(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    if callback.message is None:
        await callback.answer()
        return
    action = callback.data.split(":", 1)[1]
    prompts = {
        "photo": ("await_photo", "Отправь фотографию расписания одним сообщением. Я распознаю текст, но перед публикацией ты обязательно проверишь его."),
        "text": ("await_schedule", "Пришли полное расписание текстом. Формат смотри в примере ниже."),
        "add": ("await_add", "Пришли один урок в формате: <code>Пн | 1 | Алгебра | 204 | Иванова</code>. Если урок с таким номером уже есть, он будет изменён."),
        "delete": ("await_delete", "Укажи день и номер урока для удаления, например: <code>Пн 2</code>. Перед удалением будет подтверждение."),
    }
    if action == "show":
        lessons = db.get_all()
        if not lessons:
            await callback.message.answer("Расписание ещё не опубликовано.")
        else:
            for weekday in range(7):
                rows = [x for x in lessons if x.weekday == weekday]
                if rows:
                    await callback.message.answer(timetable_text_for_day(weekday))
        await callback.answer()
        return
    if action not in prompts:
        await callback.answer("Неизвестное действие", show_alert=True)
        return
    state, prompt = prompts[action]
    db.set_state(callback.from_user.id, state)
    if action == "text":
        prompt += (
            "\n\n<code>Пн: 1) Алгебра | 204 | Иванова; 2) История | 215 | Петров\n"
            "Вт: 1) Физика | 305</code>"
        )
    await callback.message.answer(prompt + "\n\nОтмена: /cancel")
    await callback.answer()


@dp.message(Command("cancel"))
async def cancel_action(message: Message) -> None:
    if is_admin(message.from_user.id):
        db.set_state(message.from_user.id, None)
        db.delete_draft(message.from_user.id)
        await message.answer("Текущее действие отменено.", reply_markup=admin_keyboard())
    else:
        await message.answer("Нет активного действия.")


@dp.message(F.photo)
async def photo_upload(message: Message) -> None:
    user_id = message.from_user.id
    if not is_private(message) or not is_admin(user_id) or db.get_state(user_id) != "await_photo":
        return
    photo = message.photo[-1]
    if photo.file_size and photo.file_size > MAX_PHOTO_BYTES:
        await message.answer("Фото слишком большое. Отправь изображение размером до 10 МБ.")
        return

    db.set_state(user_id, "processing_photo")
    temp_path: str | None = None
    try:
        telegram_file = await bot.get_file(photo.file_id)
        with tempfile.NamedTemporaryFile(prefix="urokon-", suffix=".jpg", delete=False) as temp:
            temp_path = temp.name
        await bot.download_file(telegram_file.file_path, destination=temp_path)
        with Image.open(temp_path) as source:
            image = ImageOps.grayscale(source)
            image = ImageOps.autocontrast(image)
            image = image.point(lambda pixel: 255 if pixel > 170 else 0)
            recognized = pytesseract.image_to_string(image, lang="rus+eng", config="--psm 6")
        recognized = recognized.strip()
        if not recognized:
            recognized = "Не удалось распознать текст на изображении. Введи расписание вручную."
        safe_text = html.escape(recognized[:2800])
        db.set_state(user_id, "await_schedule")
        await message.answer(
            "<b>Что удалось распознать (OCR может ошибаться):</b>\n"
            f"<pre>{safe_text}</pre>\n\n"
            "Теперь пришли исправленный полный вариант расписания по дням. Публикации пока не было.\n"
            "Отмена: /cancel"
        )
    except Exception:
        log.exception("OCR failed for admin_id=%s", user_id)
        db.set_state(user_id, "await_schedule")
        await message.answer(
            "Не получилось распознать фотографию. Пришли расписание текстом в формате из панели администратора.\n"
            "Отмена: /cancel"
        )
    finally:
        if temp_path:
            try:
                Path(temp_path).unlink(missing_ok=True)
            except OSError:
                log.warning("Could not remove temporary OCR file")


@dp.message(F.text)
async def admin_text_input(message: Message) -> None:
    user_id = message.from_user.id
    if not is_private(message) or not is_admin(user_id):
        return
    state = db.get_state(user_id)
    if state is None:
        return
    text = message.text.strip()

    if state == "await_schedule":
        try:
            lessons = parse_schedule(text)
        except ScheduleParseError as exc:
            await message.answer(
                "Не удалось разобрать расписание:\n<pre>" + html.escape(str(exc)) + "</pre>\n"
                "Исправь текст и отправь ещё раз. Публикации не было.\nОтмена: /cancel"
            )
            return
        db.save_draft(user_id, lessons)
        db.set_state(user_id, "await_publish")
        await message.answer(preview_text(lessons), reply_markup=draft_keyboard())
        await message.answer("Проверь предметы, дни, кабинеты и учителей. Только кнопка публикации заменит текущее расписание.")
        return

    if state == "await_add":
        try:
            lesson = parse_single_lesson(text)
        except ScheduleParseError as exc:
            await message.answer(html.escape(str(exc)))
            return
        db.upsert_lesson(lesson)
        db.set_state(user_id, None)
        sent, failed = await broadcast(
            f"<b>Изменение расписания · {html.escape(CLASS_NAME)}</b>\n"
            f"Добавлен или изменён урок: {DAY_NAMES[lesson.weekday]}, №{lesson.number}, "
            f"{html.escape(lesson.subject)}.\nИспользуй /today или /week."
        )
        await message.answer(
            f"Урок сохранён: {DAY_NAMES[lesson.weekday]}, №{lesson.number}.\n"
            f"Уведомления отправлены: {sent}; не доставлено: {failed}.",
            reply_markup=admin_keyboard(),
        )
        return

    if state == "await_delete":
        try:
            weekday, number = parse_lesson_key(text)
        except ScheduleParseError as exc:
            await message.answer(html.escape(str(exc)))
            return
        lesson = next((x for x in db.get_day(weekday) if x.number == number), None)
        if lesson is None:
            await message.answer("Такого урока нет в расписании. Проверь день и номер.")
            return
        db.set_state(user_id, f"await_delete_confirm:{weekday}:{number}")
        await message.answer(
            f"Подтвердить удаление: <b>{DAY_NAMES[weekday]}, №{number}, {html.escape(lesson.subject)}</b>?",
            reply_markup=delete_confirm_keyboard(user_id, weekday, number),
        )
        return


@dp.callback_query(F.data == "draft:publish")
async def publish_draft_callback(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    if not is_admin(user_id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    if db.get_state(user_id) != "await_publish":
        await callback.answer("Черновик уже отменён или опубликован", show_alert=True)
        return
    lessons = db.get_draft(user_id)
    if not lessons:
        await callback.answer("Черновик не найден", show_alert=True)
        return
    db.replace_schedule(lessons)
    db.delete_draft(user_id)
    db.set_state(user_id, None)
    local_stamp = local_now().strftime("%d.%m.%Y %H:%M")
    sent, failed = await broadcast(
        f"<b>Расписание класса {html.escape(CLASS_NAME)} обновлено.</b>\n"
        f"Версия от {local_stamp}.\nИспользуй /today, /tomorrow или /week."
    )
    if callback.message:
        await callback.message.answer(
            f"<b>Расписание опубликовано.</b> Уроков: {len(lessons)}.\n"
            f"Уведомления отправлены: {sent}; не доставлено: {failed}.",
            reply_markup=admin_keyboard(),
        )
    await callback.answer("Опубликовано")


@dp.callback_query(F.data == "draft:cancel")
async def cancel_draft_callback(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    if not is_admin(user_id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    db.delete_draft(user_id)
    db.set_state(user_id, None)
    if callback.message:
        await callback.message.answer("Черновик отменён. Текущее расписание не изменено.", reply_markup=admin_keyboard())
    await callback.answer("Отменено")


@dp.callback_query(F.data.startswith("delete:yes:"))
async def confirm_delete_callback(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        _, _, weekday_text, number_text, owner_text = callback.data.split(":")
        weekday, number, owner_id = int(weekday_text), int(number_text), int(owner_text)
    except (ValueError, AttributeError):
        await callback.answer("Некорректный запрос", show_alert=True)
        return
    expected_state = f"await_delete_confirm:{weekday}:{number}"
    if owner_id != callback.from_user.id or db.get_state(owner_id) != expected_state:
        await callback.answer("Подтверждение устарело", show_alert=True)
        return
    deleted = db.delete_lesson(weekday, number)
    db.set_state(owner_id, None)
    if deleted:
        sent, failed = await broadcast(
            f"<b>Изменение расписания · {html.escape(CLASS_NAME)}</b>\n"
            f"Удалён урок: {DAY_NAMES[weekday]}, №{number}.\nИспользуй /today или /week."
        )
        answer = f"Урок удалён. Уведомления отправлены: {sent}; не доставлено: {failed}."
    else:
        answer = "Урок уже отсутствует в расписании."
    if callback.message:
        await callback.message.answer(answer, reply_markup=admin_keyboard())
    await callback.answer("Готово")


@dp.callback_query(F.data == "delete:no")
async def cancel_delete_callback(callback: CallbackQuery) -> None:
    if is_admin(callback.from_user.id):
        db.set_state(callback.from_user.id, None)
        if callback.message:
            await callback.message.answer("Удаление отменено.", reply_markup=admin_keyboard())
    await callback.answer()


async def configure_commands() -> None:
    await bot.set_my_commands([
        BotCommand(command="today", description="Расписание на сегодня"),
        BotCommand(command="tomorrow", description="Расписание на завтра"),
        BotCommand(command="week", description="Расписание на неделю"),
        BotCommand(command="help", description="Справка"),
        BotCommand(command="stop", description="Отключить уведомления"),
        BotCommand(command="myid", description="Показать Telegram ID"),
    ])


@asynccontextmanager
async def lifespan(application: FastAPI):
    polling_task = None
    if RENDER_EXTERNAL_URL:
        ready = bool(TOKEN and DATABASE_URL and WEBHOOK_SECRET and len(WEBHOOK_SECRET) >= 32)
        if not ready:
            log.warning(
                "Setup mode: add BOT_TOKEN, DATABASE_URL and a WEBHOOK_SECRET of at least 32 characters in Render Environment."
            )
            yield
            return
        await configure_commands()
        webhook_url = f"{RENDER_EXTERNAL_URL}/telegram/webhook"
        await bot.set_webhook(
            url=webhook_url,
            secret_token=WEBHOOK_SECRET,
            max_connections=5,
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=False,
        )
        log.info("Webhook configured: %s", webhook_url)
    else:
        if TOKEN:
            await configure_commands()
            await bot.delete_webhook(drop_pending_updates=False)
            polling_task = asyncio.create_task(
                dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
            )
            log.info("Local polling mode started")
        else:
            log.warning("Local setup mode: set BOT_TOKEN to enable polling.")
    log.info(
        "UrokON started: class=%s timezone=%s admins=%d postgres=%s",
        CLASS_NAME, TIMEZONE_NAME, len(ADMIN_IDS), bool(DATABASE_URL),
    )
    try:
        yield
    finally:
        if polling_task:
            await dp.stop_polling()
            await polling_task
        else:
            await bot.delete_webhook(drop_pending_updates=False)
        await bot.session.close()


app = FastAPI(title="UrokON", version="1.0.0", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "ok": True,
        "service": "urokon-bot",
        "configured": bool(TOKEN and DATABASE_URL and WEBHOOK_SECRET and len(WEBHOOK_SECRET) >= 32),
    }


@app.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if not (TOKEN and DATABASE_URL and WEBHOOK_SECRET):
        raise HTTPException(status_code=503, detail="Bot setup is incomplete")
    if not WEBHOOK_SECRET or not x_telegram_bot_api_secret_token:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not hmac.compare_digest(x_telegram_bot_api_secret_token, WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        payload = await request.json()
        update = Update.model_validate(payload, context={"bot": bot})
        await dp.feed_update(bot, update)
    except Exception:
        log.exception("Failed to process Telegram webhook update")
        raise HTTPException(status_code=500, detail="Update processing failed")
    return JSONResponse({"ok": True})


if __name__ == "__main__":
    uvicorn.run("bot:app", host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
