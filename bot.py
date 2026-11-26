import asyncio
import os
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from dotenv import load_dotenv
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import httpx

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or 0)
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openai/gpt-4o-mini")
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/Moscow"))

DB_PATH = "clinic.db"

SERVICES = {
    "consult": "Консультация",
    "hygiene": "Профессиональная гигиена",
    "treatment": "Лечение кариеса",
    "prosthetics": "Протезирование",
}

DOCTORS = {
    "ivanova": "Др. Иванова — терапевт",
    "petrov": "Др. Петров — ортопед",
    "smirnova": "Др. Смирнова — гигиенист",
}

WORK_HOURS = ["10:00", "11:00", "12:00", "14:00", "15:00", "16:00", "17:00"]


class Booking(StatesGroup):
    service = State()
    doctor = State()
    date = State()
    time = State()
    name = State()
    phone = State()
    complaint = State()
    confirm = State()


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS appointments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL,
            username TEXT,
            service TEXT NOT NULL,
            doctor TEXT NOT NULL,
            appointment_at TEXT NOT NULL,
            name TEXT NOT NULL,
            phone TEXT NOT NULL,
            complaint TEXT,
            ai_summary TEXT,
            status TEXT DEFAULT 'booked',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS reminders_sent (
            appointment_id INTEGER PRIMARY KEY,
            sent_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)


def kb(rows):
    buttons = [[KeyboardButton(text=x) for x in row] for row in rows]
    return ReplyKeyboardMarkup(
        keyboard=buttons,
        resize_keyboard=True,
        one_time_keyboard=True
    )


def next_dates(days=7):
    today = datetime.now(TZ).date()
    return [
        (today + timedelta(days=i)).strftime("%d.%m.%Y")
        for i in range(days)
    ]


def parse_date(value):
    return datetime.strptime(value, "%d.%m.%Y").date()


def slot_datetime(date_text, time_text):
    return datetime.strptime(
        f"{date_text} {time_text}",
        "%d.%m.%Y %H:%M"
    ).replace(tzinfo=TZ)


def is_free(doctor_key, date_text, time_text):
    dt = slot_datetime(date_text, time_text)

    if dt < datetime.now(TZ):
        return False

    with db() as conn:
        row = conn.execute(
            """
            SELECT 1
            FROM appointments
            WHERE doctor = ?
              AND appointment_at = ?
              AND status = 'booked'
            """,
            (doctor_key, dt.isoformat())
        ).fetchone()

    return row is None


async def ai_qualify(text: str) -> str:
    if not OPENROUTER_API_KEY or not text:
        return "Без AI-анализа"

    prompt = (
        "Ты администратор стоматологии. "
        "Кратко классифицируй обращение пациента. "
        "Верни не более 25 слов: вероятная срочность, возможная услуга, "
        "важные детали. Не ставь диагноз."
    )

    try:
        async with httpx.AsyncClient(timeout=25) as client:
            response = await client.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {OPENROUTER_API_KEY}"
                },
                json={
                    "model": OPENROUTER_MODEL,
                    "messages": [
                        {
                            "role": "system",
                            "content": prompt
                        },
                        {
                            "role": "user",
                            "content": text
                        }
                    ],
                    "temperature": 0.2
                }
            )

            response.raise_for_status()
            data = response.json()
            return data["choices"][0]["message"]["content"].strip()

    except Exception:
        return "AI-анализ временно недоступен"


async def notify_admin(bot: Bot, appointment_id: int):
    with db() as conn:
        appointment = conn.execute(
            "SELECT * FROM appointments WHERE id = ?",
            (appointment_id,)
        ).fetchone()

    if not appointment or not ADMIN_ID:
        return

    text = (
        f"🦷 Новая запись #{appointment['id']}\n\n"
        f"Услуга: {SERVICES[appointment['service']]}\n"
        f"Врач: {DOCTORS[appointment['doctor']]}\n"
        f"Дата: {appointment['appointment_at'][:16].replace('T', ' ')}\n"
        f"Пациент: {appointment['name']}\n"
        f"Телефон: {appointment['phone']}\n"
        f"Telegram: @{appointment['username'] or 'нет'}\n\n"
        f"Обращение: {appointment['complaint'] or '—'}\n"
        f"AI-резюме: {appointment['ai_summary'] or '—'}"
    )

    try:
        await bot.send_message(ADMIN_ID, text)
    except Exception:
        pass


async def send_reminders(bot: Bot):
    now = datetime.now(TZ)
    target = now + timedelta(hours=24)

    with db() as conn:
        appointments = conn.execute(
            """
            SELECT id, telegram_id, appointment_at, name, service
            FROM appointments
            WHERE status = 'booked'
            """
        ).fetchall()

    for appointment in appointments:
        appointment_time = datetime.fromisoformat(
            appointment["appointment_at"]
        )

        if abs((appointment_time - target).total_seconds()) > 1800:
            continue

        with db() as conn:
            already_sent = conn.execute(
                """
                SELECT 1
                FROM reminders_sent
                WHERE appointment_id = ?
                """,
                (appointment["id"],)
            ).fetchone()

        if already_sent:
            continue

        try:
            await bot.send_message(
                appointment["telegram_id"],
                (
                    f"⏰ Напоминание: завтра приём — "
                    f"{SERVICES[appointment['service']]}, "
                    f"{appointment_time.strftime('%d.%m.%Y в %H:%M')}.\n\n"
                    "Если планы изменились, отправьте /my"
                )
            )

            with db() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO reminders_sent(appointment_id)
                    VALUES (?)
                    """,
                    (appointment["id"],)
                )

        except Exception:
            pass


async def start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Booking.service)

    await message.answer(
        "Здравствуйте! Это демонстрационный бот записи в стоматологию.\n\n"
        "Выберите услугу:",
        reply_markup=kb([[value for value in SERVICES.values()]])
    )


async def choose_service(message: Message, state: FSMContext):
    service_by_name = {
        value: key
        for key, value in SERVICES.items()
    }

    if message.text not in service_by_name:
        await message.answer(
            "Выберите услугу кнопкой ниже.",
            reply_markup=kb([[value for value in SERVICES.values()]])
        )
        return

    await state.update_data(service=service_by_name[message.text])
    await state.set_state(Booking.doctor)

    await message.answer(
        "Выберите врача:",
        reply_markup=kb([[value for value in DOCTORS.values()]])
    )


async def choose_doctor(message: Message, state: FSMContext):
    doctor_by_name = {
        value: key
        for key, value in DOCTORS.items()
    }

    if message.text not in doctor_by_name:
        await message.answer(
            "Выберите врача кнопкой ниже.",
            reply_markup=kb([[value for value in DOCTORS.values()]])
        )
        return

    await state.update_data(doctor=doctor_by_name[message.text])
    await state.set_state(Booking.date)

    await message.answer(
        "Выберите удобную дату:",
        reply_markup=kb([next_dates()])
    )


async def choose_date(message: Message, state: FSMContext):
    try:
        parse_date(message.text)
    except ValueError:
        await message.answer(
            "Выберите дату кнопкой.",
            reply_markup=kb([next_dates()])
        )
        return

    await state.update_data(date=message.text)
    await state.set_state(Booking.time)

    await message.answer(
        "Выберите время:",
        reply_markup=kb([WORK_HOURS])
    )


async def choose_time(message: Message, state: FSMContext):
    data = await state.get_data()

    if message.text not in WORK_HOURS:
        await message.answer(
            "Выберите время кнопкой.",
            reply_markup=kb([WORK_HOURS])
        )
        return

    if not is_free(data["doctor"], data["date"], message.text):
        await message.answer(
            "Это время уже занято. Выберите другое:",
            reply_markup=kb([WORK_HOURS])
        )
        return

    await state.update_data(time=message.text)
    await state.set_state(Booking.name)

    await message.answer(
        "Как вас зовут?",
        reply_markup=ReplyKeyboardRemove()
    )


async def get_name(message: Message, state: FSMContext):
    if len(message.text.strip()) < 2:
        await message.answer("Введите имя ещё раз.")
        return

    await state.update_data(name=message.text.strip())
    await state.set_state(Booking.phone)

    await message.answer(
        "Отправьте номер телефона для подтверждения записи."
    )


async def get_phone(message: Message, state: FSMContext):
    digits = "".join(
        symbol for symbol in message.text if symbol.isdigit()
    )

    if len(digits) < 10:
        await message.answer(
            "Похоже, номер неполный. Отправьте телефон ещё раз."
        )
        return

    await state.update_data(phone=message.text.strip())
    await state.set_state(Booking.complaint)

    await message.answer(
        "Кратко опишите, что беспокоит.\n\n"
        "Например: «болит зуб снизу справа два дня, нужна консультация»."
    )


async def get_complaint(message: Message, state: FSMContext):
    complaint = message.text.strip()

    await state.update_data(complaint=complaint)
    await message.answer("Анализирую обращение…")

    ai_summary = await ai_qualify(complaint)
    await state.update_data(ai_summary=ai_summary)
    await state.set_state(Booking.confirm)

    data = await state.get_data()

    text = (
        "Проверьте заявку:\n\n"
        f"Услуга: {SERVICES[data['service']]}\n"
        f"Врач: {DOCTORS[data['doctor']]}\n"
        f"Дата и время: {data['date']} {data['time']}\n"
        f"Имя: {data['name']}\n"
        f"Телефон: {data['phone']}\n"
        f"Обращение: {complaint}\n\n"
        f"AI-резюме: {ai_summary}\n\n"
        "Всё верно?"
    )

    await message.answer(
        text,
        reply_markup=kb([
            ["Подтвердить запись", "Отменить"]
        ])
    )


async def confirm(message: Message, state: FSMContext, bot: Bot):
    if message.text != "Подтвердить запись":
        await state.clear()
        await message.answer(
            "Заявка отменена. Напишите /start, чтобы начать заново.",
            reply_markup=ReplyKeyboardRemove()
        )
        return

    data = await state.get_data()
    appointment_time = slot_datetime(data["date"], data["time"])

    if not is_free(data["doctor"], data["date"], data["time"]):
        await state.clear()
        await message.answer(
            "К сожалению, слот уже занят. Начните запись заново: /start"
        )
        return

    with db() as conn:
        cursor = conn.execute(
            """
            INSERT INTO appointments
            (
                telegram_id,
                username,
                service,
                doctor,
                appointment_at,
                name,
                phone,
                complaint,
                ai_summary
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message.from_user.id,
                message.from_user.username,
                data["service"],
                data["doctor"],
                appointment_time.isoformat(),
                data["name"],
                data["phone"],
                data["complaint"],
                data["ai_summary"]
            )
        )

        appointment_id = cursor.lastrowid

    await state.clear()

    await message.answer(
        (
            "✅ Запись создана.\n\n"
            f"{SERVICES[data['service']]}\n"
            f"{DOCTORS[data['doctor']]}\n"
            f"{appointment_time.strftime('%d.%m.%Y в %H:%M')}\n\n"
            "Мы отправим напоминание за 24 часа.\n"
            "Посмотреть или отменить запись: /my"
        ),
        reply_markup=ReplyKeyboardRemove()
    )

    await notify_admin(bot, appointment_id)


async def my_appointments(message: Message, state: FSMContext):
    await state.clear()

    with db() as conn:
        appointments = conn.execute(
            """
            SELECT *
            FROM appointments
            WHERE telegram_id = ?
              AND status = 'booked'
            ORDER BY appointment_at
            """,
            (message.from_user.id,)
        ).fetchall()

    if not appointments:
        await message.answer(
            "У вас нет активных записей. Начать: /start"
        )
        return

    lines = ["Ваши записи:"]

    for appointment in appointments:
        appointment_time = datetime.fromisoformat(
            appointment["appointment_at"]
        )

        lines.append(
            f"\n#{appointment['id']} — {SERVICES[appointment['service']]}\n"
            f"{DOCTORS[appointment['doctor']]}\n"
            f"{appointment_time.strftime('%d.%m.%Y в %H:%M')}"
        )

    await message.answer(
        "\n".join(lines),
        reply_markup=kb([["Отменить запись"]])
    )


async def cancel_flow(message: Message, state: FSMContext):
    with db() as conn:
        appointments = conn.execute(
            """
            SELECT id, service, appointment_at
            FROM appointments
            WHERE telegram_id = ?
              AND status = 'booked'
            ORDER BY appointment_at
            """,
            (message.from_user.id,)
        ).fetchall()

    if not appointments:
        await message.answer("Нет активных записей.")
        return

    await state.update_data(
        cancel_ids=[appointment["id"] for appointment in appointments]
    )
    await state.set_state(Booking.confirm)

    lines = ["Какую запись отменить?"]

    for appointment in appointments:
        appointment_time = datetime.fromisoformat(
            appointment["appointment_at"]
        )

        lines.append(
            f"#{appointment['id']} — {SERVICES[appointment['service']]}, "
            f"{appointment_time.strftime('%d.%m.%Y в %H:%M')}"
        )

    await message.answer("\n".join(lines))


async def cancel_by_id(message: Message, state: FSMContext):
    data = await state.get_data()
    ids = data.get("cancel_ids", [])

    raw_id = message.text.strip().lstrip("#")

    if not raw_id.isdigit() or int(raw_id) not in ids:
        await message.answer(
            "Отправьте номер записи из списка, например: 1"
        )
        return

    with db() as conn:
        conn.execute(
            """
            UPDATE appointments
            SET status = 'cancelled'
            WHERE id = ?
              AND telegram_id = ?
            """,
            (int(raw_id), message.from_user.id)
        )

    await state.clear()
    await message.answer("Запись отменена.")


async def admin(message: Message):
    if message.from_user.id != ADMIN_ID:
        return

    with db() as conn:
        stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(
                    CASE
                        WHEN status = 'booked' THEN 1
                        ELSE 0
                    END
                ) AS active
            FROM appointments
            """
        ).fetchone()

    await message.answer(
        f"Всего записей: {stats['total'] or 0}\n"
        f"Активных: {stats['active'] or 0}"
    )


async def unknown(message: Message):
    await message.answer(
        "Используйте /start, /my или /admin."
    )


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Добавьте BOT_TOKEN в файл .env")

    init_db()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML
        )
    )

    dispatcher = Dispatcher()

    dispatcher.message.register(start, CommandStart())
    dispatcher.message.register(admin, Command("admin"))
    dispatcher.message.register(my_appointments, Command("my"))

    dispatcher.message.register(choose_service, Booking.service)
    dispatcher.message.register(choose_doctor, Booking.doctor)
    dispatcher.message.register(choose_date, Booking.date)
    dispatcher.message.register(choose_time, Booking.time)
    dispatcher.message.register(get_name, Booking.name)
    dispatcher.message.register(get_phone, Booking.phone)
    dispatcher.message.register(get_complaint, Booking.complaint)

    dispatcher.message.register(
        confirm,
        Booking.confirm,
        F.text == "Подтвердить запись"
    )

    dispatcher.message.register(
        cancel_flow,
        Booking.confirm,
        F.text == "Отменить"
    )

    dispatcher.message.register(cancel_by_id, Booking.confirm)
    dispatcher.message.register(unknown)

    scheduler = AsyncIOScheduler(timezone=TZ)
    scheduler.add_job(
        send_reminders,
        "interval",
        minutes=15,
        args=[bot]
    )
    scheduler.start()

    await dispatcher.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
