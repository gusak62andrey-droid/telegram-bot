from datetime import date, timedelta

import pytest

import main
from main import (
    MAX_AHEAD_DAYS,
    MAX_DURATION_DAYS,
    ParsedScheduleEntry,
    ScheduleParseError,
    looks_like_schedule,
    parse_report_date,
    parse_schedule_text,
)

TODAY = date(2026, 12, 26)


def entries(text, today=TODAY):
    return parse_schedule_text(text, today=today)


def test_relative_dates_and_reason():
    result = entries(
        "Сегодня до 22:00\n"
        "Причина: школа\n\n"
        "Завтра до 23:30\n"
        "Причина: работа\n\n"
        "Послезавтра до 20:15"
    )
    assert result == [
        ParsedScheduleEntry(date(2026, 12, 26), "22:00", "школа"),
        ParsedScheduleEntry(date(2026, 12, 27), "23:30", "работа"),
        ParsedScheduleEntry(date(2026, 12, 28), "20:15", None),
    ]


def test_default_date_is_today_and_short_time_format():
    assert entries("До 23:00") == [ParsedScheduleEntry(TODAY, "23:00", None)]
    assert entries("до 9:05") == [ParsedScheduleEntry(TODAY, "09:05", None)]
    assert entries("До 23.00") == [ParsedScheduleEntry(TODAY, "23:00", None)]
    assert entries("На послезавтра до 22:00") == [
        ParsedScheduleEntry(date(2026, 12, 28), "22:00", None)
    ]


def test_absolute_date_and_leading_na():
    assert entries("28.12.2026 до 21:45\nПричина: учёба") == [
        ParsedScheduleEntry(date(2026, 12, 28), "21:45", "учёба")
    ]
    assert entries("на 28.12.2026 до 21:45") == [
        ParsedScheduleEntry(date(2026, 12, 28), "21:45", None)
    ]
    assert entries("1.1.2027 до 00:00") == [
        ParsedScheduleEntry(date(2027, 1, 1), "00:00", None)
    ]


def test_duration_applies_to_anchor_and_following_days():
    result = entries("До 23:00\nПричина: школа\nСрок: 3 дня")
    assert result == [
        ParsedScheduleEntry(date(2026, 12, 26), "23:00", "школа"),
        ParsedScheduleEntry(date(2026, 12, 27), "23:00", "школа"),
        ParsedScheduleEntry(date(2026, 12, 28), "23:00", "школа"),
    ]


def test_duration_after_explicit_date():
    result = entries("28.12.2026 до 22:00\nСрок: 2 дня\nПричина: гости")
    assert result == [
        ParsedScheduleEntry(date(2026, 12, 28), "22:00", "гости"),
        ParsedScheduleEntry(date(2026, 12, 29), "22:00", "гости"),
    ]


def test_inline_attributes_with_comma():
    result = entries("Сегодня до 22:00, причина: школа, срок: 2 дня")
    assert result == [
        ParsedScheduleEntry(date(2026, 12, 26), "22:00", "школа"),
        ParsedScheduleEntry(date(2026, 12, 27), "22:00", "школа"),
    ]
    result2 = entries("Завтра до 23:00, срок: 2 дня, причина: работа")
    assert result2 == [
        ParsedScheduleEntry(date(2026, 12, 27), "23:00", "работа"),
        ParsedScheduleEntry(date(2026, 12, 28), "23:00", "работа"),
    ]


def test_duration_one_day():
    assert entries("Сегодня до 22:00\nСрок: 1 день") == [
        ParsedScheduleEntry(TODAY, "22:00", None)
    ]


def test_time_without_do_is_accepted():
    assert entries("Сегодня 22:00") == [ParsedScheduleEntry(TODAY, "22:00", None)]
    assert entries("Завтра 9:05") == [ParsedScheduleEntry(date(2026, 12, 27), "09:05", None)]


def test_different_dates_and_reasons_in_blocks():
    result = entries(
        "Сегодня до 21:00\nПричина: семья\n\n"
        "Завтра до 23:00\n"
        "Послезавтра до 23:00\nПричина: выходной\n\n"
        "29.12.2026 до 20:00\nСрок: 2 дня"
    )
    assert result == [
        ParsedScheduleEntry(date(2026, 12, 26), "21:00", "семья"),
        ParsedScheduleEntry(date(2026, 12, 27), "23:00", None),
        ParsedScheduleEntry(date(2026, 12, 28), "23:00", "выходной"),
        ParsedScheduleEntry(date(2026, 12, 29), "20:00", None),
        ParsedScheduleEntry(date(2026, 12, 30), "20:00", None),
    ]


def test_multiline_attributes_apply_to_nearest_preceding_date():
    result = entries("Сегодня до 21:00\nЗавтра до 23:00\nПричина: работа")
    assert result == [
        ParsedScheduleEntry(date(2026, 12, 26), "21:00", None),
        ParsedScheduleEntry(date(2026, 12, 27), "23:00", "работа"),
    ]


def test_overlap_detected_as_conflict_even_across_blocks():
    with pytest.raises(ScheduleParseError) as exc_info:
        entries(
            "Сегодня до 21:00\n\n"
            "Завтра до 23:00\nСрок: 2 дня\n\n"
            "28.12.2026 до 20:00"
        )
    assert "28.12.2026" in str(exc_info.value)
    assert "Противоречие" in str(exc_info.value)


def test_same_date_and_time_with_reason_merges():
    result = entries("Сегодня до 22:00\nСрок: 2 дня\n\nЗавтра до 22:00\nПричина: школа")
    assert result == [
        ParsedScheduleEntry(date(2026, 12, 26), "22:00", None),
        ParsedScheduleEntry(date(2026, 12, 27), "22:00", "школа"),
    ]


def test_attribute_applies_only_to_nearest_entry():
    # Причина после второй строки относится только к «Завтра», а не к «Сегодня».
    result = entries("Сегодня до 21:00\n\nЗавтра до 23:00\nПричина: работа")
    assert result == [
        ParsedScheduleEntry(date(2026, 12, 26), "21:00", None),
        ParsedScheduleEntry(date(2026, 12, 27), "23:00", "работа"),
    ]


def test_identical_duplicate_dates_merge_safely():
    result = entries("Сегодня до 22:00\n\nСегодня до 22:00\nПричина: школа")
    assert result == [ParsedScheduleEntry(TODAY, "22:00", "школа")]


@pytest.mark.parametrize(
    "text, fragment",
    [
        ("Сегодня до 22:00\nСрок: 2 дня\nЗавтра до 23:00", "Противоречие"),
        ("Завтра до 22:00\nСрок: 2 дня\n\n28.12.2026 до 23:00", "Противоречие"),
        ("Сегодня до 22:00\nПричина: школа\n\nСегодня до 22:00\nПричина: работа", "Противоречие"),
        ("Сегодня до 22:00\nПричина: школа\nПричина: работа", "Противоречие"),
        ("Сегодня до 22:00\nСрок: 2 дня\nСрок: 3 дня", "Противоречие"),
    ],
)
def test_conflicts_are_rejected_without_guessing(text, fragment):
    with pytest.raises(ScheduleParseError) as exc_info:
        entries(text)
    assert fragment in str(exc_info.value)


@pytest.mark.parametrize(
    "text, fragment",
    [
        ("", "пустое"),
        ("   \n\n  ", "пустое"),
        ("Привет", "Не удалось распознать строку"),
        ("Сегодня", "Не указано время"),
        ("25.12.2026 до 22:00", "уже прошла"),
        ("32.13.2026 до 22:00", "не существует"),
        ("29.02.2026 до 22:00", "не существует"),
        ("2026-12-28 до 22:00", "Не удалось распознать дату"),
        ("28.12 до 22:00", "Не удалось распознать дату"),
        ("Сегодня до 25:00", "Неправильное время"),
        ("Сегодня до 22:60", "Неправильное время"),
        ("Сегодня до 22", "Не удалось распознать время"),
        ("Сегодня 22", "Не удалось распознать время"),
        ("Сегодня до 22:00 до 23:00", "Не удалось распознать время"),
        ("Причина: школа\nСегодня до 22:00", "должна идти сразу после"),
        ("Сегодня до 22:00\nПричина:", "После «Причина» укажи"),
        ("Сегодня до 22:00\nСрок:", "Не удалось понять срок"),
        ("Сегодня до 22:00\nСрок: 0 дней", "от 1 до"),
        (f"Сегодня до 22:00\nСрок: {MAX_DURATION_DAYS + 1} дней", "от 1 до"),
        ("Сегодня до 22:00\nСрок: 3 недели", "Не удалось понять срок"),
        ("Сегодня до 22:00\nПричина: " + "а" * (main.MAX_REASON_LEN + 1), "Слишком длинная причина"),
        ("x" * (main.MAX_SCHEDULE_TEXT_LEN + 1), "слишком длинное"),
        ("27.12.2027 до 22:00\nСрок: 2 дня", "выходит за допустимый предел"),
    ],
)
def test_bad_input_errors_are_clear(text, fragment):
    with pytest.raises(ScheduleParseError) as exc_info:
        entries(text)
    assert fragment.lower() in str(exc_info.value).lower()


def test_exact_max_ahead_date_allowed_and_next_day_rejected():
    last_allowed = TODAY + timedelta(days=MAX_AHEAD_DAYS)
    result = entries(f"{last_allowed.strftime('%d.%m.%Y')} до 22:00")
    assert result[0].schedule_date == last_allowed
    with pytest.raises(ScheduleParseError):
        entries(f"{(last_allowed + timedelta(days=1)).strftime('%d.%m.%Y')} до 22:00")


def test_reason_keeps_words_and_escaped_later():
    result = entries("Сегодня до 22:00\nПричина: без причины, просто устал <b>")
    assert result[0].reason == "без причины, просто устал <b>"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("", TODAY),
        ("сегодня", TODAY),
        ("Сегодня", TODAY),
        ("на сегодня", TODAY),
        ("завтра", date(2026, 12, 27)),
        ("  ЗАВТРА  ", date(2026, 12, 27)),
        ("послезавтра", date(2026, 12, 28)),
        ("28.12.2026", date(2026, 12, 28)),
        ("на 28.12.2026", date(2026, 12, 28)),
        ("1.1.2027", date(2027, 1, 1)),
    ],
)
def test_parse_report_date_valid(raw, expected):
    parsed, error = parse_report_date(raw, today=TODAY)
    assert error is None
    assert parsed == expected


@pytest.mark.parametrize("raw", ["31.02.2026", "32.12.2026", "2026-12-28", "вчера", "завтрак", "28.12.26"])
def test_parse_report_date_invalid(raw):
    parsed, error = parse_report_date(raw, today=TODAY)
    assert parsed is None
    assert error
    assert "/schedule_report" in error


def test_looks_like_schedule():
    assert looks_like_schedule("Сегодня до 22:00")
    assert looks_like_schedule("До 23:00")
    assert looks_like_schedule("28.12.2026 21:00")
    assert not looks_like_schedule("Привет, как дела?")
    assert not looks_like_schedule("")
