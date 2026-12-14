"""Parsing and formatting for the UrokON school timetable."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Iterable

DAY_NAMES = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)

DAY_ALIASES = {
    "пн": 0, "понедельник": 0,
    "вт": 1, "вторник": 1,
    "ср": 2, "среда": 2,
    "чт": 3, "четверг": 3,
    "пт": 4, "пятница": 4,
    "сб": 5, "суббота": 5,
    "вс": 6, "воскресенье": 6,
}


class ScheduleParseError(ValueError):
    """Raised when schedule text is malformed or incomplete."""


@dataclass(frozen=True, slots=True)
class Lesson:
    weekday: int
    number: int
    subject: str
    room: str = ""
    teacher: str = ""

    def as_tuple(self) -> tuple[int, int, str, str, str]:
        return self.weekday, self.number, self.subject, self.room, self.teacher


def parse_schedule(text: str) -> list[Lesson]:
    """Parse a full timetable. Example: Пн: 1) Алгебра | 204 | Иванова."""
    if not text or not text.strip():
        raise ScheduleParseError("Текст расписания пустой.")

    result: list[Lesson] = []
    current_day: int | None = None
    seen: set[tuple[int, int]] = set()
    errors: list[str] = []

    day_header = re.compile(
        r"^(Пн|Вт|Ср|Чт|Пт|Сб|Вс|Понедельник|Вторник|Среда|Четверг|Пятница|Суббота|Воскресенье)\s*[:\-]\s*(.*)$",
        re.IGNORECASE,
    )
    lesson_pattern = re.compile(r"^(\d{1,2})\s*(?:[).]|\|)\s*(.+)$")

    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        header = day_header.match(line)
        if header:
            current_day = DAY_ALIASES[header.group(1).casefold()]
            line = header.group(2).strip()
            if not line:
                continue
        elif current_day is None:
            errors.append(f"Строка {line_no}: сначала укажи день, например «Пн:».")
            continue

        chunks = [chunk.strip() for chunk in re.split(r"\s*;\s*", line) if chunk.strip()]
        for chunk in chunks:
            match = lesson_pattern.match(chunk)
            if not match:
                errors.append(f"Строка {line_no}: не понял запись «{chunk[:70]}».")
                continue
            number = int(match.group(1))
            if not 1 <= number <= 15:
                errors.append(f"Строка {line_no}: номер урока должен быть от 1 до 15.")
                continue
            parts = [part.strip() for part in match.group(2).split("|")]
            subject = parts[0] if parts else ""
            room = parts[1] if len(parts) > 1 else ""
            teacher = parts[2] if len(parts) > 2 else ""
            if not subject:
                errors.append(f"Строка {line_no}: не указано название предмета.")
                continue
            if len(subject) > 100 or len(room) > 40 or len(teacher) > 80:
                errors.append(f"Строка {line_no}: слишком длинное название предмета, кабинета или учителя.")
                continue
            key = (current_day, number)
            if key in seen:
                errors.append(f"Строка {line_no}: урок №{number} в день «{DAY_NAMES[current_day]}» указан дважды.")
                continue
            seen.add(key)
            result.append(Lesson(current_day, number, subject, room, teacher))

    if errors:
        raise ScheduleParseError("\n".join(errors[:8]))
    if not result:
        raise ScheduleParseError("Не нашёл ни одного урока. Проверь формат записи.")
    if len(result) > 105:
        raise ScheduleParseError("Слишком много уроков: максимум 15 в день.")
    return sorted(result, key=lambda x: (x.weekday, x.number))


def parse_single_lesson(text: str) -> Lesson:
    """Parse one lesson: Пн | 1 | Алгебра | 204 | Иванова."""
    parts = [part.strip() for part in text.split("|")]
    if len(parts) < 3 or len(parts) > 5:
        raise ScheduleParseError(
            "Формат: День | номер | предмет | кабинет | учитель\n"
            "Пример: Пн | 1 | Алгебра | 204 | Иванова"
        )
    day = DAY_ALIASES.get(parts[0].casefold())
    if day is None:
        raise ScheduleParseError("Не понял день. Используй Пн, Вт, Ср, Чт, Пт, Сб или Вс.")
    try:
        number = int(parts[1])
    except ValueError as exc:
        raise ScheduleParseError("Номер урока должен быть числом.") from exc
    if not 1 <= number <= 15:
        raise ScheduleParseError("Номер урока должен быть от 1 до 15.")
    subject = parts[2]
    room = parts[3] if len(parts) >= 4 else ""
    teacher = parts[4] if len(parts) == 5 else ""
    if not subject:
        raise ScheduleParseError("Название предмета не может быть пустым.")
    if len(subject) > 100 or len(room) > 40 or len(teacher) > 80:
        raise ScheduleParseError("Слишком длинное название предмета, кабинета или учителя.")
    return Lesson(day, number, subject, room, teacher)


def parse_lesson_key(text: str) -> tuple[int, int]:
    """Parse deletion key: Пн 2 or Понедельник 2."""
    match = re.fullmatch(r"\s*([А-Яа-яЁё]+)\s+(\d{1,2})\s*", text)
    if not match:
        raise ScheduleParseError("Формат удаления: Пн 2 (день и номер урока).")
    day = DAY_ALIASES.get(match.group(1).casefold())
    if day is None:
        raise ScheduleParseError("Не понял день недели.")
    number = int(match.group(2))
    if not 1 <= number <= 15:
        raise ScheduleParseError("Номер урока должен быть от 1 до 15.")
    return day, number


def format_day(day: int, rows: Iterable[Lesson | tuple]) -> str:
    items = list(rows)
    title = DAY_NAMES[day]
    if not items:
        return f"<b>{title}</b>\nРасписание пока не добавлено."
    output = [f"<b>{title}</b>"]
    for row in sorted(items, key=lambda item: item.number if isinstance(item, Lesson) else item[0]):
        if isinstance(row, Lesson):
            number, subject, room, teacher = row.number, row.subject, row.room, row.teacher
        else:
            number, subject, room, teacher = row
        details = []
        if room:
            details.append(f"каб. {html.escape(str(room))}")
        if teacher:
            details.append(html.escape(str(teacher)))
        suffix = f" <i>({' · '.join(details)})</i>" if details else ""
        output.append(f"<b>{number}.</b> {html.escape(str(subject))}{suffix}")
    return "\n".join(output)
