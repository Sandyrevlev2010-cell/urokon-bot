import sqlite3
import tempfile
import unittest
from pathlib import Path

from database import Database
from schedule import (
    ScheduleParseError,
    format_day,
    parse_lesson_key,
    parse_schedule,
    parse_single_lesson,
)


class ScheduleParserTests(unittest.TestCase):
    def test_parse_multiday_semicolon_format(self):
        rows = parse_schedule(
            "Пн: 1) Алгебра | 204 | Иванова; 2) История | 215 | Петров\n"
            "Вт: 1) Физика | 305"
        )
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0].weekday, 0)
        self.assertEqual(rows[0].subject, "Алгебра")
        self.assertEqual(rows[2].weekday, 1)

    def test_parse_full_day_header_and_pipe_separators(self):
        rows = parse_schedule("Понедельник:\n1 | Русский язык | 210 | Сидорова")
        self.assertEqual(rows[0].number, 1)
        self.assertEqual(rows[0].room, "210")

    def test_duplicate_lesson_is_rejected(self):
        with self.assertRaises(ScheduleParseError):
            parse_schedule("Пн: 1) Алгебра; 1) История")

    def test_missing_day_is_rejected(self):
        with self.assertRaises(ScheduleParseError):
            parse_schedule("1) Алгебра | 204")

    def test_single_lesson_parser(self):
        lesson = parse_single_lesson("Ср | 3 | Геометрия | 18 | Орлова")
        self.assertEqual((lesson.weekday, lesson.number), (2, 3))
        self.assertEqual(lesson.teacher, "Орлова")

    def test_delete_key_parser(self):
        self.assertEqual(parse_lesson_key("Пт 4"), (4, 4))

    def test_format_escapes_html(self):
        lesson = parse_single_lesson("Пн | 1 | <Предмет>")
        self.assertIn("&lt;Предмет&gt;", format_day(0, [lesson]))


class DatabaseTests(unittest.TestCase):
    def test_publish_update_delete_and_subscribe(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database = Database(str(Path(temp_dir) / "test.db"))
            lesson = parse_single_lesson("Пн | 1 | Алгебра | 204 | Иванова")
            database.replace_schedule([lesson])
            self.assertEqual(database.get_day(0)[0].subject, "Алгебра")
            changed = parse_single_lesson("Пн | 1 | Геометрия | 205 | Иванова")
            database.upsert_lesson(changed)
            self.assertEqual(database.get_day(0)[0].subject, "Геометрия")
            self.assertTrue(database.delete_lesson(0, 1))
            self.assertEqual(database.get_day(0), [])
            database.subscribe(123456)
            self.assertIn(123456, database.subscriber_ids())
            database.unsubscribe(123456)
            self.assertNotIn(123456, database.subscriber_ids())
            database.save_draft(123456, [changed])
            restored = database.get_draft(123456)
            self.assertEqual(restored, [changed])
            database.delete_draft(123456)
            self.assertIsNone(database.get_draft(123456))

    def test_schedule_replacement_rolls_back_on_invalid_batch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database = Database(str(Path(temp_dir) / "test.db"))
            original = parse_single_lesson("Пн | 1 | Алгебра")
            database.replace_schedule([original])
            with self.assertRaises(sqlite3.IntegrityError):
                database.replace_schedule([original, original])
            self.assertEqual(database.get_day(0), [original])


if __name__ == "__main__":
    unittest.main()
