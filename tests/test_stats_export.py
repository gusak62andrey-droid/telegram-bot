import csv
import io
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramForbiddenError

import main
from fakes import FakeBot, FakeChat, FakeMessage, FakeUser
from main import CHAT_ID, REPORT_CHAT_ID, TIMEZONE, ParsedScheduleEntry


def msk(year, month, day, hour=0, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=TIMEZONE)


def make_msg(text, user_id=900, chat_id=CHAT_ID, username="admin"):
    return FakeMessage(
        text=text,
        user=FakeUser(user_id, username, "Админ"),
        chat=FakeChat(chat_id, ChatType.SUPERGROUP),
    )


def install_admin(monkeypatch, allowed=None):
    if allowed is None:
        allowed = {(900, CHAT_ID), (950, REPORT_CHAT_ID)}

    async def fake_is_admin(uid, chat_id):
        return (uid, chat_id) in allowed

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)


def make_stats_db(db):
    base_now = msk(2026, 12, 28, 9, 0)
    db.register_telegram_user(5001, "alice", "Алиса", None, now=base_now)
    db.register_telegram_user(5002, "bob", "Боб", None, now=base_now)
    db.register_telegram_user(5003, "excluded", "Исключённый", None, now=base_now)
    db.exclude_target(user_id=5003, username="excluded")
    db.register_telegram_user(5004, "inactive", "Неактивный", None, now=base_now)
    db.deactivate_member(5004, source="chat_member", action="member_leave")
    db.register_telegram_user(5005, None, "Без <ника>", None, now=base_now)

    db.replace_schedule(
        5001,
        [
            ParsedScheduleEntry(date(2026, 12, 28), "22:00", "работа"),
            ParsedScheduleEntry(date(2026, 12, 29), "21:00", None),
        ],
        now=base_now,
    )
    db.replace_schedule(
        5002,
        [ParsedScheduleEntry(date(2026, 12, 28), "23:00", None)],
        now=base_now,
    )

    db.record_run("2026-12-26", "scheduled", 600, "poll-27", ["Буду", "Не смогу"])
    db.record_run("2026-12-27", "skipped", None, None)
    db.record_run("2026-12-28", "scheduled", 601, "poll-29", ["Буду", "Не смогу"])
    db.record_vote("poll-27", 5001, "alice", "Алиса", [0])
    db.record_vote("poll-27", 5002, "bob", "Боб", [1])
    db.record_vote("poll-27", 5003, "excluded", "Исключённый", [0])
    db.record_vote("poll-27", 5004, "inactive", "Неактивный", [0])
    db.record_vote("poll-29", 5001, "alice", "Алиса", [0])


# ---------------------------------------------------------------------------
# Настройки и новые запросы БД
# ---------------------------------------------------------------------------


def test_report_settings_defaults_and_db_queries(use_db):
    db = use_db
    assert db.report_enabled() is False
    assert db.get_report_time() == (16, 30)
    db.set_setting("report_enabled", "1")
    db.set_setting("report_time", "18:05")
    assert db.report_enabled() is True
    assert db.get_report_time() == (18, 5)

    # Некорректное время в БД безопасно откатывается к значению по умолчанию.
    db.set_setting("report_time", "не время")
    assert db.get_report_time() == (16, 30)

    make_stats_db(db)
    runs = db.list_poll_runs()
    assert [r["date"] for r in runs] == ["2026-12-26", "2026-12-28"]
    assert len(db.get_all_poll_votes()) == 5

    counts = db.get_schedule_day_counts()
    assert counts[5001] == 2 and counts[5002] == 1 and 5005 not in counts

    activity = db.get_member_activity_map()
    assert 5001 in activity and 5002 in activity and isinstance(activity[5001], str)

    all_members = {m["user_id"]: m for m in db.list_all_members() if m["user_id"] is not None}
    assert all_members[5004]["active"] == 0
    # list_members возвращает всех активных, включая исключённых;
    # статистика и отчёты исключённых отфильтровывают.
    assert {m["user_id"] for m in db.list_members() if m["user_id"] is not None} == {
        5001,
        5002,
        5003,
        5005,
    }


def test_schema_v1_migrates_adds_schedule_reminders_and_backup(tmp_path):
    path = tmp_path / "legacy_v1.sqlite3"
    db = main.Database(str(path))
    db.set_setting("reminder_time", "17:10")
    db.register_telegram_user(5401, "old", "Старый", None)
    db.close()

    con = sqlite3.connect(str(path))
    con.execute("DROP TABLE schedule_reminders")
    con.execute("PRAGMA user_version = 1")
    con.execute("UPDATE settings SET value='1' WHERE key='schema_version'")
    con.commit()
    con.close()

    migrated = main.Database(str(path))
    try:
        assert migrated.conn.execute("PRAGMA user_version").fetchone()[0] == main.SCHEMA_VERSION
        assert migrated.get_setting("schema_version") == str(main.SCHEMA_VERSION)
        table = migrated.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schedule_reminders'"
        ).fetchone()
        assert table is not None
        assert migrated.get_setting("reminder_time") == "17:10"
        assert migrated.get_member(5401)["first_name"] == "Старый"
        assert migrated.claim_schedule_reminder(5401, "2027-01-01") is True
        assert migrated.backup_path and path.exists()
        assert list(tmp_path.glob("legacy_v1.sqlite3.backup-*.sqlite3"))
    finally:
        migrated.close()


# ---------------------------------------------------------------------------
# Статистика
# ---------------------------------------------------------------------------


def test_collect_poll_statistics_and_text(use_db):
    db = use_db
    make_stats_db(db)

    stats = main.collect_poll_statistics(db)
    assert stats["poll_count"] == 2
    assert stats["eligible_count"] == 3
    assert stats["total_votes"] == 3
    assert stats["total_possible"] == 6
    assert stats["option_counts"] == [("Буду", 2), ("Не смогу", 1)]
    by_id = {m["user_id"]: m for m in stats["members"]}
    assert set(by_id) == {5001, 5002, 5005}
    assert by_id[5001]["votes"] == 2 and by_id[5001]["misses"] == 0
    assert by_id[5001]["favorite"] == "Буду" and by_id[5001]["favorite_count"] == 2
    assert by_id[5001]["schedule_days"] == 2
    assert by_id[5002]["votes"] == 1 and by_id[5002]["misses"] == 1
    assert by_id[5002]["favorite"] == "Не смогу"
    assert by_id[5005]["votes"] == 0 and by_id[5005]["misses"] == 2
    assert by_id[5005]["favorite"] is None

    limited = main.collect_poll_statistics(db, 1)
    assert limited["poll_count"] == 1
    assert limited["total_possible"] == 3
    assert limited["total_votes"] == 1
    limited_by_id = {m["user_id"]: m for m in limited["members"]}
    assert limited_by_id[5001]["votes"] == 1 and limited_by_id[5002]["misses"] == 1

    messages = main.build_statistics_text(db)
    text = "\n".join(messages)
    assert "Опросов учтено: <b>2</b>" in text
    assert "Голосов: <b>3</b> из 6 (50%)" in text
    assert "• Буду — <b>2</b> (67%)" in text
    assert "• Не смогу — <b>1</b> (33%)" in text
    assert "Алиса (@alice) — голосов <b>2/2</b> (100%), пропусков 0; чаще: «Буду» (2); дней графика: 2" in text
    assert "Боб (@bob) — голосов <b>1/2</b> (50%), пропусков 1; чаще: «Не смогу» (1); дней графика: 1" in text
    assert "Без &lt;ника&gt; (ID 5005) — голосов <b>0/2</b> (0%), пропусков 2" in text
    assert "Исключённый" not in text and "Неактивный" not in text

    # Без опросов статистика не падает.
    empty_db = db.__class__(":memory:")
    try:
        empty_text = "\n".join(main.build_statistics_text(empty_db))
        assert "Опубликованных опросов пока нет." in empty_text
    finally:
        empty_db.close()


async def test_stats_command_permissions_limit_and_db_error(use_db, monkeypatch):
    db = use_db
    make_stats_db(db)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    install_admin(monkeypatch)

    msg = make_msg("/stats")
    await main.cmd_stats(msg, SimpleNamespace(args=""))
    assert len(msg.sent) >= 1
    combined = "\n".join(item["text"] for item in msg.sent)
    assert "Статистика опросов" in combined and "Алиса (@alice)" in combined

    msg_limit = make_msg("/stats 1")
    await main.cmd_stats(msg_limit, SimpleNamespace(args="1"))
    combined_limit = "\n".join(item["text"] for item in msg_limit.sent)
    assert "Период: последние 1 опрос" in combined_limit
    assert "Опросов учтено: <b>1</b>" in combined_limit
    # Админ из основной группы сам учитывается как активный участник.
    assert "Активных участников (не исключено): <b>4</b>" in combined_limit
    assert "Голосов: <b>1</b> из 4 (25%)" in combined_limit

    for bad in ("0", "1001", "abc"):
        msg_bad = make_msg("/stats " + bad)
        await main.cmd_stats(msg_bad, SimpleNamespace(args=bad))
        assert "Использование:" in msg_bad.last_text and "/stats 10" in msg_bad.last_text

    # Не-админ и личный чат не получают статистику.
    non_admin = make_msg("/stats", user_id=901, username="user")
    await main.cmd_stats(non_admin, SimpleNamespace(args=""))
    assert "только администраторам" in non_admin.last_text
    private_msg = FakeMessage(
        text="/stats",
        user=FakeUser(900, "admin", "Админ"),
        chat=FakeChat(900, ChatType.PRIVATE),
    )
    await main.cmd_stats(private_msg, SimpleNamespace(args=""))
    assert "только в основной или отчётной группе" in private_msg.last_text

    # Ошибка БД — понятное сообщение без падения.
    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "list_poll_runs", boom)
    msg_db = make_msg("/stats")
    await main.cmd_stats(msg_db, SimpleNamespace(args=""))
    assert "ошибки базы данных" in msg_db.last_text
    assert fake.calls == []


# ---------------------------------------------------------------------------
# CSV-выгрузки
# ---------------------------------------------------------------------------


def _parse_csv(data: bytes):
    assert data.startswith(b"\xef\xbb\xbf")
    text = data.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    return reader.fieldnames, list(reader)


def test_votes_csv_contains_all_votes_misses_and_flags(use_db):
    db = use_db
    make_stats_db(db)
    data = main.build_votes_csv(db)
    header, rows = _parse_csv(data)
    assert header == [
        "Дата опроса",
        "Дата сбора",
        "Poll ID",
        "Статус",
        "User ID",
        "Имя",
        "Username",
        "Вариант №",
        "Вариант",
        "Время голоса",
        "Активен",
        "Исключён",
    ]
    assert len(rows) == 10
    by_key = {(row["Poll ID"], row["User ID"]): row for row in rows}
    assert set(by_key) == {
        ("poll-27", "5001"),
        ("poll-27", "5002"),
        ("poll-27", "5003"),
        ("poll-27", "5004"),
        ("poll-27", "5005"),
        ("poll-29", "5001"),
        ("poll-29", "5002"),
        ("poll-29", "5003"),
        ("poll-29", "5004"),
        ("poll-29", "5005"),
    }

    voted = by_key[("poll-27", "5002")]
    assert voted["Дата опроса"] == "26.12.2026"
    assert voted["Дата сбора"] == "27.12.2026"
    assert voted["Статус"] == "Проголосовал"
    assert voted["Имя"] == "Боб" and voted["Username"] == "bob"
    assert voted["Вариант №"] == "2" and voted["Вариант"] == "Не смогу"
    assert voted["Время голоса"] != ""
    assert voted["Активен"] == "да" and voted["Исключён"] == "нет"

    missed = by_key[("poll-27", "5005")]
    assert missed["Статус"] == "Не проголосовал"
    assert missed["Имя"] == "Без <ника>" and missed["Username"] == ""
    assert missed["Вариант №"] == "" and missed["Вариант"] == ""
    assert missed["Активен"] == "да" and missed["Исключён"] == "нет"

    excluded = by_key[("poll-27", "5003")]
    assert excluded["Статус"] == "Проголосовал"
    assert excluded["Активен"] == "да" and excluded["Исключён"] == "да"
    inactive = by_key[("poll-27", "5004")]
    assert inactive["Активен"] == "нет" and inactive["Исключён"] == "нет"

    # Во втором опросе 5002 и 5005 не голосовали.
    assert by_key[("poll-29", "5002")]["Статус"] == "Не проголосовал"
    assert by_key[("poll-29", "5002")]["Дата сбора"] == "29.12.2026"
    assert by_key[("poll-29", "5005")]["Статус"] == "Не проголосовал"


def test_report_csv_blocks_names_options_and_missing_poll(use_db):
    db = use_db
    target = date(2026, 12, 27)
    base_now = msk(2026, 12, 26, 9, 0)
    db.register_telegram_user(5101, "sched", "С Графиком", None, now=base_now)
    db.replace_schedule(
        5101,
        [ParsedScheduleEntry(target, "22:00", "работа")],
        now=base_now,
    )
    db.set_discord_nickname(5101, "discord_nick", now=base_now)
    db.register_telegram_user(5102, "nosched", "Без Графика", None, now=base_now)
    db.register_telegram_user(5103, "voter", "Голосующий", None, now=base_now)
    db.register_telegram_user(5104, "excluded", "Исключённый", None, now=base_now)
    db.exclude_target(user_id=5104, username="excluded")
    db.register_telegram_user(5105, "inactive", "Неактивный", None, now=base_now)
    db.deactivate_member(5105, source="chat_member", action="member_leave")

    db.record_run("2026-12-26", "scheduled", 700, "poll-27", ["Буду ровно", "Не смогу"])
    db.record_vote("poll-27", 5103, "voter", "Голосующий", [0])
    db.record_vote("poll-27", 5104, "excluded", "Исключённый", [1])
    db.record_vote("poll-27", 5105, "inactive", "Неактивный", [1])

    header, rows = _parse_csv(main.build_report_csv(db, target))
    assert header == [
        "Дата отчёта",
        "Блок",
        "Имя",
        "Username",
        "User ID",
        "Время",
        "Причина",
        "Вариант",
        "Время голоса",
        "Discord",
    ]
    blocks = [(row["Блок"], row["User ID"], row["Имя"]) for row in rows]
    assert blocks == [
        ("График", "5101", "С Графиком"),
        ("Без графика", "5102", "Без Графика"),
        ("Без графика", "5103", "Голосующий"),
        ("Опрос", "5103", "Голосующий"),
        ("Не проголосовали", "5102", "Без Графика"),
        ("Не проголосовали", "5101", "С Графиком"),
    ]
    schedule_row = rows[0]
    assert schedule_row["Дата отчёта"] == "27.12.2026"
    assert schedule_row["Время"] == "до 22:00"
    assert schedule_row["Причина"] == "работа"
    assert schedule_row["Discord"] == "discord_nick"
    vote_row = next(row for row in rows if row["Блок"] == "Опрос")
    assert vote_row["Вариант"] == "Буду ровно"
    assert vote_row["Username"] == "voter"
    assert vote_row["Время голоса"] != ""
    assert "Исключённый" not in [r["Имя"] for r in rows]
    assert "Неактивный" not in [r["Имя"] for r in rows]

    # Пропущенный опрос отражается отдельной строкой-пояснением.
    db.record_run("2026-12-27", "skipped", None, None)
    _, rows_missing = _parse_csv(main.build_report_csv(db, date(2026, 12, 28)))
    poll_rows = [r for r in rows_missing if r["Блок"] == "Опрос"]
    assert len(poll_rows) == 1
    assert "опрос на эту дату не найден" in poll_rows[0]["Вариант"]


def test_csv_protects_against_excel_formulas(use_db):
    db = use_db
    db.register_telegram_user(5201, "formula", "=SUM(A1:A2)", None)
    db.record_run("2026-12-26", "scheduled", 800, "poll-27", ["+Буду", "@Не смогу"])
    db.record_vote("poll-27", 5201, "formula", "=SUM(A1:A2)", [1])

    _, vote_rows = _parse_csv(main.build_votes_csv(db))
    vote = next(r for r in vote_rows if r["User ID"] == "5201")
    assert vote["Имя"] == "'=SUM(A1:A2)"
    assert vote["Вариант"] == "'@Не смогу"

    # Имя из опроса без участника в members тоже экранируется.
    db.record_run("2026-12-27", "scheduled", 801, "poll-28", ["-Вариант", "Обычный"])
    db.record_vote("poll-28", 5299, "ghost", "=1+1", [0])
    _, vote_rows2 = _parse_csv(main.build_votes_csv(db))
    ghost = next(
        r for r in vote_rows2 if r["Poll ID"] == "poll-28" and r["User ID"] == "5299"
    )
    assert ghost["Имя"] == "'=1+1"
    assert ghost["Вариант"] == "'-Вариант"
    assert ghost["Активен"] == "нет"

    assert main._csv_cell("обычный") == "обычный"
    assert main._csv_cell(None) == ""
    assert main._csv_cell("\tтекст") == "'\tтекст"


async def test_export_command_sends_documents_and_checks_args(use_db, monkeypatch):
    db = use_db
    make_stats_db(db)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    install_admin(monkeypatch)

    msg = make_msg("/export votes")
    await main.cmd_export(msg, SimpleNamespace(args="votes"))
    docs = fake.sent_documents(CHAT_ID)
    assert len(docs) == 1
    assert docs[0]["filename"].startswith("imperium_votes_")
    assert docs[0]["filename"].endswith(".csv")
    assert docs[0]["data"].startswith(b"\xef\xbb\xbf")
    assert "CSV: голоса и пропуски" in docs[0]["caption"]
    assert "Опросов: <b>2</b>" in docs[0]["caption"]
    assert fake.sent_messages(CHAT_ID) == []

    # /export report завтра — CSV на завтрашнюю дату.
    tomorrow = main.today_msk() + timedelta(days=1)
    msg_rep = make_msg("/export report завтра")
    await main.cmd_export(msg_rep, SimpleNamespace(args="report завтра"))
    docs = fake.sent_documents(CHAT_ID)
    assert len(docs) == 2
    assert docs[-1]["filename"] == f"imperium_report_{tomorrow.isoformat()}.csv"
    assert f"CSV отчёта на {main.format_date_ru(tomorrow)}" in docs[-1]["caption"]
    header, _ = _parse_csv(docs[-1]["data"])
    assert header[0] == "Дата отчёта" and "Блок" in header

    # Некорректные аргументы не отправляют файл.
    for args in ("", "foo", "votes extra", "report вчера"):
        bad = make_msg("/export " + args)
        await main.cmd_export(bad, SimpleNamespace(args=args))
        assert "Использование:" in bad.last_text
    assert len(fake.sent_documents()) == 2

    # Админ отчётной группы получает файл в чат, где вызвал команду.
    msg_rep_group = make_msg("/export votes", user_id=950, chat_id=REPORT_CHAT_ID)
    await main.cmd_export(msg_rep_group, SimpleNamespace(args="votes"))
    assert len(fake.sent_documents(REPORT_CHAT_ID)) == 1
    assert len(fake.sent_documents(CHAT_ID)) == 2

    # Не-админ и личный чат файл не получают.
    non_admin = make_msg("/export votes", user_id=901, username="user")
    await main.cmd_export(non_admin, SimpleNamespace(args="votes"))
    assert "только администраторам" in non_admin.last_text
    private_msg = FakeMessage(
        text="/export votes",
        user=FakeUser(900, "admin", "Админ"),
        chat=FakeChat(900, ChatType.PRIVATE),
    )
    await main.cmd_export(private_msg, SimpleNamespace(args="votes"))
    assert "только в основной или отчётной группе" in private_msg.last_text
    assert len(fake.sent_documents()) == 3

    # Ошибка Telegram при отправке — понятное сообщение.
    fake.plan(CHAT_ID, TelegramForbiddenError(method=None, message="Forbidden: bot was kicked"))
    msg_tg_err = make_msg("/export votes")
    await main.cmd_export(msg_tg_err, SimpleNamespace(args="votes"))
    assert "Не удалось отправить CSV-файл" in msg_tg_err.last_text

    # Ошибка БД при сборке CSV — понятное сообщение, файл не отправляется.
    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(main, "build_votes_csv", boom)
    before_docs = len(fake.sent_documents())
    msg_db = make_msg("/export votes")
    await main.cmd_export(msg_db, SimpleNamespace(args="votes"))
    assert "ошибки базы данных" in msg_db.last_text
    assert len(fake.sent_documents()) == before_docs


# ---------------------------------------------------------------------------
# Обработка ошибок БД в новых командах
# ---------------------------------------------------------------------------


async def test_new_report_and_remind_commands_db_errors(use_db, monkeypatch):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    install_admin(monkeypatch)

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "set_setting", boom)
    for handler, msg, args in (
        (main.cmd_report_on, make_msg("/report_on"), None),
        (main.cmd_report_off, make_msg("/report_off"), None),
        (
            main.cmd_report_time,
            make_msg("/report_time 16:30"),
            SimpleNamespace(args="16:30"),
        ),
    ):
        await handler(msg) if args is None else await handler(msg, args)
        assert "ошибки базы данных" in msg.last_text, msg.last_text

    for attr in ("report_enabled", "get_report_time", "get_setting"):
        monkeypatch.setattr(db, attr, boom)
    status_msg = make_msg("/report_status")
    await main.cmd_report_status(status_msg)
    assert "ошибки базы данных" in status_msg.last_text

    monkeypatch.setattr(main, "_no_schedule_members", boom)
    remind_msg = make_msg("/schedule_remind")
    await main.cmd_schedule_remind(remind_msg, SimpleNamespace(args=""))
    assert "ошибки базы данных" in remind_msg.last_text
    assert fake.sent_messages() == []

    assert await main.scheduled_report() is False


async def test_scheduled_report_handles_db_error_when_building(use_db, monkeypatch):
    db = use_db
    db.set_setting("report_enabled", "1")
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(main, "build_schedule_report", boom)
    assert await main.scheduled_report() is False
    assert fake.sent_messages(REPORT_CHAT_ID) == []
    assert db.get_setting("last_auto_report_date") is None
