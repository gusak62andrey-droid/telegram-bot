import os
import shutil
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

import main
from main import Database, ParsedScheduleEntry


def d(y, m, dd):
    return date(y, m, dd)


# ---------------------------------------------------------------------------
# Свежая база, участники, членство
# ---------------------------------------------------------------------------


def test_fresh_database_seeds_and_schema(tmp_db):
    assert tmp_db.conn.execute("PRAGMA user_version").fetchone()[0] == main.SCHEMA_VERSION
    assert tmp_db.journal_mode == "wal"
    assert tmp_db.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
    assert tmp_db.count_active_members() == len(main.INITIAL_MEMBERS)
    assert len(tmp_db.list_excluded()) == len(main.EXCLUDED_DEFAULT)
    assert tmp_db.get_setting("seed_members_done") == "1"
    assert tmp_db.get_setting("seed_excluded_done") == "1"
    assert tmp_db.get_setting("schema_version") == str(main.SCHEMA_VERSION)
    assert tmp_db.reminder_enabled() is True
    assert "poll_options" in {r["name"] for r in tmp_db.conn.execute("PRAGMA table_info(daily_runs)")}
    assert tmp_db.get_template()["question"] == main.DEFAULT_QUESTION
    assert tmp_db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    # Повторное открытие не дублирует участников и исключения.
    path = tmp_db.path
    tmp_db.close()
    again = Database(path)
    try:
        assert again.count_active_members() == len(main.INITIAL_MEMBERS)
        assert len(again.list_excluded()) == len(main.EXCLUDED_DEFAULT)
        assert again.backup_path is None
    finally:
        again.close()


def test_join_leave_return_preserves_row_and_history(use_db):
    db = use_db
    r1 = db.register_telegram_user(101, "New_User", "Иван", "Петров", source="chat_member")
    assert r1["status"] == "created" and r1["active"] is True
    row1 = db.get_member(101)
    assert row1["active"] == 1
    assert row1["username"] == "new_user"
    assert row1["first_name"] == "Иван" and row1["last_name"] == "Петров"

    # Повторное событие не создаёт дубль и не пишет лишнее событие.
    r2 = db.register_telegram_user(101, "New_User", "Иван", "Петров", source="chat_member")
    assert r2["status"] == "unchanged"
    assert db.conn.execute("SELECT COUNT(*) FROM members WHERE user_id=101").fetchone()[0] == 1
    assert db.conn.execute(
        "SELECT COUNT(*) FROM action_history WHERE user_id=101 AND action='member_join'"
    ).fetchone()[0] == 1

    # Выход: запись не удаляется, active=0.
    left = db.deactivate_member(101, source="chat_member", action="member_leave")
    assert left == {"status": "deactivated", "changed": True}
    row_left = db.get_member(101)
    assert row_left["active"] == 0
    assert row_left["id"] == row1["id"]

    # Повторный выход ничего не меняет и не логируется дважды.
    left_again = db.deactivate_member(101, source="chat_member", action="member_leave")
    assert left_again["changed"] is False
    assert db.conn.execute(
        "SELECT COUNT(*) FROM action_history WHERE user_id=101 AND action='member_leave'"
    ).fetchone()[0] == 1

    # Возврат: та же запись (id сохраняется), статус member_return.
    ret = db.register_telegram_user(101, "New_User", "Иван", "Петров", source="chat_member")
    assert ret["status"] == "returned" and ret["active"] is True
    row_ret = db.get_member(101)
    assert row_ret["id"] == row1["id"] and row_ret["active"] == 1
    assert db.conn.execute("SELECT COUNT(*) FROM members WHERE user_id=101").fetchone()[0] == 1
    actions = [
        r["action"]
        for r in db.get_action_history(limit=10, user_id=101)
    ]
    assert actions.count("member_join") == 1
    assert actions.count("member_leave") == 1
    assert actions.count("member_return") == 1


def test_dm_sync_does_not_activate_and_links_placeholder_inactive(use_db):
    db = use_db
    placeholder = db.get_member_by_username("KarmaTXS")
    assert placeholder is not None and placeholder["user_id"] is None and placeholder["active"] == 1

    # Пользователь открыл ЛС: профиль синхронизирован, но активность не подтверждена.
    res = db.sync_profile(777, "KarmaTXS", "Артём", None)
    assert res["status"] == "linked_inactive"
    row = db.get_member(777)
    assert row["id"] == placeholder["id"]
    assert row["active"] == 0
    assert row["first_name"] == "Артём"

    # Подтверждённое членство (например, проверка перед сохранением графика) активирует ту же запись.
    res2 = db.register_telegram_user(777, "KarmaTXS", "Артём", None, make_active=True, source="schedule_dm")
    assert res2["status"] == "returned"
    assert db.get_member(777)["id"] == placeholder["id"]
    assert db.get_member(777)["active"] == 1
    assert db.conn.execute("SELECT COUNT(*) FROM members WHERE username='karmatxs' COLLATE NOCASE").fetchone()[0] == 1


def test_placeholder_link_active_keeps_row(use_db):
    db = use_db
    placeholder = db.get_member_by_username("lanxiik")
    res = db.register_telegram_user(778, "Lanxiik", "Ланя", None, make_active=True, source="chat_member")
    assert res["status"] == "linked"
    row = db.get_member(778)
    assert row["id"] == placeholder["id"]
    assert row["active"] == 1
    assert row["first_name"] == "Ланя"


def test_sync_profile_of_new_user_creates_inactive(use_db):
    db = use_db
    res = db.sync_profile(999, "stranger", "Гость", None)
    assert res["status"] == "created_inactive"
    row = db.get_member(999)
    assert row["active"] == 0 and row["username"] == "stranger"
    assert 999 not in [m["user_id"] for m in db.list_members()]


def test_username_collision_preserves_old_row_without_duplicate(use_db):
    db = use_db
    db.register_telegram_user(201, "same_name", "Первый", None)
    old = db.get_member(201)
    res = db.register_telegram_user(202, "Same_Name", "Второй", None)
    assert res["status"] == "created"
    old_after = db.get_member(201)
    new_row = db.get_member(202)
    assert old_after["id"] == old["id"]
    # Старая запись не удаляется и не блокируется: у неё просто освобождён username,
    # а активность определяется реальным членством (здесь — остаётся активной).
    assert old_after["username"] is None
    assert old_after["active"] == 1
    assert new_row["username"] == "same_name" and new_row["active"] == 1
    assert db.conn.execute(
        "SELECT COUNT(*) FROM members WHERE username='same_name' COLLATE NOCASE"
    ).fetchone()[0] == 1


def test_username_change_and_username_removed(use_db):
    db = use_db
    db.register_telegram_user(301, "oldnick", "Ник", None)
    db.register_telegram_user(301, "newnick", "Ник", None)
    row = db.get_member(301)
    assert row["username"] == "newnick"
    # Пользователь убрал username в Telegram — запись не должна падать на UNIQUE.
    db.register_telegram_user(301, None, "Ник", None, make_active=False)
    assert db.get_member(301)["username"] is None
    assert db.get_member(301)["active"] == 1


def test_deactivate_unknown_user_on_leave_creates_inactive(use_db):
    db = use_db
    res = db.deactivate_member(4242, "ghost", "Призрак", None, source="chat_member", action="member_leave")
    assert res["status"] == "created_inactive"
    row = db.get_member(4242)
    assert row["active"] == 0 and row["username"] == "ghost"
    # Для других действий неизвестный пользователь не создаётся.
    res2 = db.deactivate_member(4243, "ghost2", None, None, source="cleanup", action="member_forget")
    assert res2["status"] == "not_found"
    assert db.get_member(4243) is None


def test_cache_fields_and_discord_nickname(use_db):
    db = use_db
    uid = 501
    db.register_telegram_user(uid, "player", "Игрок", None)
    assert db.set_discord_nickname(uid, "Player#1234") is True
    row = db.get_member(uid)
    assert row["discord_nickname"] == "Player#1234"
    assert db.set_discord_nickname(uid, "Player#1234") is False
    assert db.set_discord_nickname(uid, "Player#5678") is True
    hist = db.get_action_history(user_id=uid)
    assert [r["action"] for r in hist].count("discord_set") == 2
    # Для неизвестного пользователя создаётся неактивная запись.
    assert db.set_discord_nickname(502, "Solo") is True
    row2 = db.get_member(502)
    assert row2["active"] == 0 and row2["discord_nickname"] == "Solo"


def test_forget_member_soft_and_keeps_schedule(use_db):
    db = use_db
    db.register_telegram_user(601, "forgetme", "Забыть", None)
    db.replace_schedule(601, [ParsedScheduleEntry(d(2026, 12, 26), "22:00", None)])
    assert db.forget_member("@forgetme") is True
    row = db.get_member(601)
    assert row["active"] == 0 and row["username"] == "forgetme"
    assert len(db.get_schedule(601)) == 1
    assert db.forget_member("@forgetme") is False
    # Снова появился в группе — вернулся с тем же графиком.
    res = db.register_telegram_user(601, "forgetme", "Забыть", None, source="group_message")
    assert res["status"] == "returned"
    assert len(db.get_schedule(601)) == 1
    # remove_member — совместимость, тоже мягкая деактивация.
    assert db.remove_member(601, "forgetme") is True
    assert db.get_member(601) is not None and db.get_member(601)["active"] == 0


# ---------------------------------------------------------------------------
# Исключения
# ---------------------------------------------------------------------------


def test_exclude_by_username_then_link_resolves_to_user_id(use_db):
    db = use_db
    db.register_telegram_user(701, "toxic_guy", "Токсик", None)
    added, row = db.exclude_target(username="Toxic_Guy", source="admin_command")
    assert added is True
    assert row["user_id"] == 701 and row["username"] == "toxic_guy"
    assert db.is_excluded(701, "toxic_guy") is True
    # Повторное исключение не дублирует запись.
    added2, _ = db.exclude_target(user_id=701)
    assert added2 is False
    assert db.conn.execute("SELECT COUNT(*) FROM exclusions").fetchone()[0] == len(main.EXCLUDED_DEFAULT) + 1
    assert db.conn.execute("SELECT COUNT(*) FROM excluded WHERE username='toxic_guy'").fetchone()[0] == 1

    # /include по username снимает исключение и из новой, и из старой таблицы.
    assert db.include_target(username="toxic_guy") is True
    assert db.is_excluded(701, "toxic_guy") is False
    assert db.conn.execute("SELECT COUNT(*) FROM excluded WHERE username='toxic_guy'").fetchone()[0] == 0
    assert db.include_target(username="toxic_guy") is False


def test_exclude_unknown_username_lazy_resolution(use_db):
    db = use_db
    added, row = db.exclude_target(username="future_user", source="admin_command")
    assert added is True and row["user_id"] is None
    assert db.is_excluded(username="future_user") is True
    # Пользователь появился в группе — исключение привязывается к Telegram ID,
    # но остаётся в силе.
    db.register_telegram_user(702, "future_user", "Будущий", None)
    row2 = db.conn.execute("SELECT * FROM exclusions WHERE username='future_user'").fetchone()
    assert row2["user_id"] == 702
    assert db.is_excluded(702, "future_user") is True
    assert db.include_target(user_id=702) is True
    assert db.is_excluded(702, "future_user") is False


def test_exclude_by_id_only_and_include(use_db):
    db = use_db
    added, row = db.exclude_target(user_id=88888, source="admin_command")
    assert added and row["user_id"] == 88888 and row["username"] is None
    assert db.is_excluded(88888) is True
    assert db.include_target(user_id=88888) is True
    assert db.is_excluded(88888) is False


def test_exclude_id_and_username_merge_without_duplicates(use_db):
    db = use_db
    db.register_telegram_user(703, "merge_me", "Слияние", None)
    with db.conn:
        db.conn.execute("DELETE FROM exclusions WHERE user_id=703 OR username='merge_me'")
        # Две «половинки» одного исключения: только username и только user_id.
        db.conn.execute(
            "INSERT INTO exclusions(user_id, username, created_at, created_by, source) VALUES (NULL, 'merge_me', ?, NULL, 'test')",
            (main.now_iso(),),
        )
        db.conn.execute(
            "INSERT INTO exclusions(user_id, username, created_at, created_by, source) VALUES (703, NULL, ?, NULL, 'test')",
            (main.now_iso(),),
        )
    assert db.conn.execute(
        "SELECT COUNT(*) FROM exclusions WHERE user_id=703 OR username='merge_me'"
    ).fetchone()[0] == 2
    # Повторное исключение должно объединить строки, а не упасть на UNIQUE.
    added, row = db.exclude_target(user_id=703, username="merge_me")
    assert added is False
    rows = db.conn.execute("SELECT * FROM exclusions WHERE user_id=703 OR username='merge_me'").fetchall()
    assert len(rows) == 1 and rows[0]["user_id"] == 703 and rows[0]["username"] == "merge_me"
    assert db.conn.execute("SELECT COUNT(*) FROM excluded WHERE username='merge_me'").fetchone()[0] == 1


def test_exclusions_legacy_exclude_include_api(use_db):
    db = use_db
    assert db.exclude("@someone") is True
    assert db.is_excluded("someone") is True
    assert db.exclude("@someone") is False
    assert db.include("@someone") is True
    assert db.is_excluded("someone") is False
    # ID API
    assert db.exclude("123456") is True
    assert db.is_excluded(123456) is True
    assert db.include("123456") is True
    assert db.is_excluded(123456) is False


def test_mentions_skip_excluded_and_inactive(use_db, monkeypatch):
    db = use_db
    # Исключаем placeholder по username; другого участника убираем из списка (/forget).
    db.exclude_target(username="karmatxs")
    db.forget_member("@lanxiik")
    assert db.get_member_by_username("lanxiik")["active"] == 0
    assert db.is_excluded(username="karmatxs") is True
    monkeypatch.setattr(main, "db", db)
    chunks = main.render_mentions()
    text = " ".join(chunks)
    assert "@karmatxs" not in text
    assert "@lanxiik" not in text
    assert "@stepchikyoy" in text


# ---------------------------------------------------------------------------
# Путь к БД, очистка placeholder-ов и устаревших исключений, полное удаление
# ---------------------------------------------------------------------------


def test_resolve_db_path_prefers_data_dir_for_relative_path(monkeypatch, tmp_path):
    monkeypatch.delenv("DATA_DIR", raising=False)
    data_dir = tmp_path / "data"
    assert main.resolve_db_path("imperium.sqlite3", str(data_dir)) == str(
        data_dir / "imperium.sqlite3"
    )
    abs_path = tmp_path / "elsewhere" / "custom.sqlite3"
    assert main.resolve_db_path(str(abs_path), str(data_dir)) == str(abs_path)
    assert main.resolve_db_path(":memory:", str(data_dir)) == ":memory:"
    # DATA_DIR из окружения используется для относительного пути.
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "env_data"))
    assert main.resolve_db_path("imperium.sqlite3") == str(
        tmp_path / "env_data" / "imperium.sqlite3"
    )


def test_cleanup_placeholders_and_ghost_exclusions(use_db):
    db = use_db
    assert len(db.list_excluded()) == len(main.EXCLUDED_DEFAULT)
    placeholder = db.get_member_by_username("karmatxs")
    assert placeholder["active"] == 1 and placeholder["user_id"] is None

    # Активный участник с Telegram ID, его график и админское исключение не трогаются.
    db.register_telegram_user(611, "real_user", "Реальный", None)
    db.replace_schedule(611, [ParsedScheduleEntry(d(2026, 12, 26), "22:00", None)])
    db.exclude_target(username="future_excluded", source="admin_command")

    ghosts = db.cleanup_ghost_exclusions()
    assert {g["username"] for g in ghosts} == {u.lower() for u in main.EXCLUDED_DEFAULT}
    remaining = db.list_excluded()
    assert [r["username"] for r in remaining] == ["future_excluded"]
    assert db.is_excluded(username="future_excluded") is True
    assert db.is_excluded(username="karmatxs") is False
    assert db.conn.execute(
        "SELECT COUNT(*) FROM excluded WHERE username='karmatxs'"
    ).fetchone()[0] == 0
    assert db.conn.execute(
        "SELECT COUNT(*) FROM excluded WHERE username='future_excluded'"
    ).fetchone()[0] == 1

    archived = db.cleanup_placeholder_members()
    assert len(archived) == len(main.INITIAL_MEMBERS)
    assert db.get_member_by_username("karmatxs")["active"] == 0
    assert db.get_member(611)["active"] == 1
    assert db.get_member(611)["username"] == "real_user"
    assert len(db.get_schedule(611)) == 1
    assert db.list_members() and all(m["user_id"] is not None for m in db.list_members())

    # Повторный вызов идемпотентен.
    assert db.cleanup_placeholder_members() == []
    assert db.cleanup_ghost_exclusions() == []

    # Placeholder вернулся с тем же username — Telegram ID привязывается, запись снова активна.
    res = db.register_telegram_user(612, "KarmaTXS", "Артём", None, source="group_message")
    assert res["status"] == "returned"
    row = db.get_member(612)
    assert row["active"] == 1 and row["username"] == "karmatxs"


def test_purge_user_removes_all_traces_but_keeps_other_users(use_db):
    db = use_db
    db.register_telegram_user(620, "target_user", "Цель", "Удаляемый")
    db.replace_schedule(620, [ParsedScheduleEntry(d(2026, 12, 26), "22:00", "школа")])
    db.extend_schedule(620, 2)
    with db.conn:
        db.conn.execute(
            "INSERT OR REPLACE INTO schedule_expiry_state"
            "(user_id, last_expires_at, notified_at, status, last_schedule_date) "
            "VALUES (620, '2026-12-30T23:59:59+03:00', ?, 'sent', '2026-12-30')",
            (main.now_iso(),),
        )
    db.record_vote("poll-x", 620, "target_user", "Цель", [0])
    db.exclude_target(user_id=620, username="target_user")
    db.log_action(
        user_id=620,
        username="target_user",
        first_name="Цель",
        action="exclude",
        details="тестовая запись",
    )
    # Запись, где цель — администратор-исполнитель, тоже не должна оставаться.
    db.log_action(
        user_id=621,
        username="other_user",
        first_name="Другой",
        action="exclude",
        details="исполнитель — цель",
        actor_id=620,
        actor_name="Цель",
    )
    # Чужая запись, график, голос и обычная история должны сохраниться.
    db.register_telegram_user(621, "other_user", "Другой", None)
    db.replace_schedule(621, [ParsedScheduleEntry(d(2026, 12, 26), "21:00", None)])
    db.record_vote("poll-x", 621, "other_user", "Другой", [1])
    db.log_action(
        user_id=621,
        username="other_user",
        first_name="Другой",
        action="discord_set",
        details="ok",
    )

    res = db.purge_user(620, "target_user")
    assert res["found"] is True
    assert res["display"]["user_id"] == 620
    assert res["display"]["username"] == "target_user"
    assert res["deleted"]["members"] == 1
    assert res["deleted"]["exclusions"] == 1
    assert res["deleted"]["excluded"] == 1
    assert res["deleted"]["schedules"] == 1
    assert res["deleted"]["schedule_history"] >= 1
    assert res["deleted"]["schedule_expiry_state"] == 1
    assert res["deleted"]["poll_votes"] == 1
    assert res["deleted"]["action_history"] >= 2

    for table in ("members", "schedules", "schedule_history", "schedule_expiry_state", "poll_votes"):
        assert db.conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE user_id=620"
        ).fetchone()[0] == 0, table
    assert db.conn.execute(
        "SELECT COUNT(*) FROM exclusions WHERE user_id=620 OR username='target_user' COLLATE NOCASE"
    ).fetchone()[0] == 0
    assert db.conn.execute(
        "SELECT COUNT(*) FROM excluded WHERE username='target_user' COLLATE NOCASE"
    ).fetchone()[0] == 0
    assert db.conn.execute(
        "SELECT COUNT(*) FROM action_history "
        "WHERE user_id=620 OR username='target_user' OR actor_id=620"
    ).fetchone()[0] == 0

    assert db.get_member(621)["username"] == "other_user"
    assert len(db.get_schedule(621)) == 1
    assert db.conn.execute("SELECT COUNT(*) FROM poll_votes WHERE user_id=621").fetchone()[0] == 1
    other_actions = [
        r["action"] for r in db.get_action_history(limit=20, user_id=621)
    ]
    assert "discord_set" in other_actions
    assert "exclude" not in other_actions  # запись с actor_id=цели удалена

    # Повторное удаление уже ничего не находит.
    res2 = db.purge_user(620, "target_user")
    assert res2["found"] is False

    # Удаление по username-only старой записи без участника (seed/legacy).
    assert db.is_excluded(username="grecha0228") is True
    res3 = db.purge_user(username="grecha0228")
    assert res3["found"] is True
    assert db.is_excluded(username="grecha0228") is False
    assert db.conn.execute(
        "SELECT COUNT(*) FROM excluded WHERE username='grecha0228' COLLATE NOCASE"
    ).fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Резервные копии и массовое удаление неактивных
# ---------------------------------------------------------------------------


def test_create_db_backup_copies_data_and_rotates(use_db, tmp_path, monkeypatch):
    db = use_db
    db.register_telegram_user(7001, "backup_user", "Копия", None)
    info = main.create_db_backup(
        db,
        reason="Manual Test",
        keep=2,
        now=datetime(2026, 12, 30, 4, 0, 0, tzinfo=main.TIMEZONE),
    )
    path = Path(info["path"])
    assert path.exists()
    assert path.parent == tmp_path / "backups"
    assert info["filename"] == "test-20261230-040000-manual-test.sqlite3"
    assert info["dir"] == str(tmp_path / "backups")
    assert info["size"] == path.stat().st_size > 0
    assert info["kept"] == 1 and info["removed"] == 0

    con = sqlite3.connect(path)
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT COUNT(*) FROM members").fetchone()[0] == db.conn.execute(
            "SELECT COUNT(*) FROM members"
        ).fetchone()[0]
        assert con.execute(
            "SELECT username FROM members WHERE user_id=7001"
        ).fetchone()[0] == "backup_user"
    finally:
        con.close()

    # Посторонний файл в папке бэкапов не трогается.
    foreign = tmp_path / "backups" / "keep-me.sqlite3"
    foreign.write_bytes(b"not a backup")

    # Ротация оставляет только keep последних копий.
    for minute in (1, 2, 3):
        main.create_db_backup(
            db,
            reason="auto",
            keep=2,
            now=datetime(2026, 12, 30, 4, minute, 0, tzinfo=main.TIMEZONE),
        )
    backups = main.list_db_backups(db)
    assert [p.name for p in backups] == [
        "test-20261230-040300-auto.sqlite3",
        "test-20261230-040200-auto.sqlite3",
    ]
    assert foreign.exists()
    # Слишком старое имя с тем же timestamp получает суффикс, а не перезаписывает файл.
    again = main.create_db_backup(
        db,
        reason="auto",
        keep=2,
        now=datetime(2026, 12, 30, 4, 3, 0, tzinfo=main.TIMEZONE),
    )
    assert again["filename"] == "test-20261230-040300-auto-2.sqlite3"
    assert len(main.list_db_backups(db)) == 2


def test_purge_inactive_members_only_removes_inactive_and_selected(use_db):
    db = use_db
    now = datetime(2026, 12, 27, 10, 0, 0, tzinfo=main.TIMEZONE)
    db.register_telegram_user(7101, "active_user", "Активный", None)
    db.register_telegram_user(7102, "gone_one", "Ушедший1", None)
    db.replace_schedule(7102, [ParsedScheduleEntry(date(2026, 12, 28), "22:00", None)], now=now)
    db.record_vote("poll-purge", 7102, "gone_one", "Ушедший1", [0])
    db.log_action(user_id=7102, username="gone_one", first_name="Ушедший1", action="exclude")
    db.deactivate_member(7102, "gone_one", "Ушедший1", None, source="cleanup", action="member_leave")
    db.register_telegram_user(7103, "gone_two", "Ушедший2", None)
    db.deactivate_member(7103, "gone_two", "Ушедший2", None, source="cleanup", action="member_leave")
    db.register_telegram_user(7104, "stay_inactive", "Остаётся неактивным", None)
    db.deactivate_member(7104, "stay_inactive", "Остаётся неактивным", None, source="cleanup", action="member_leave")
    db.replace_schedule(7101, [ParsedScheduleEntry(date(2026, 12, 28), "21:00", "работа")], now=now)

    # Удаляем только выбранные неактивные ключи (как при подтверждении /cleanup purge).
    partial = db.purge_inactive_members(only_keys={(7102, "gone_one")})
    assert partial["count"] == 1
    assert partial["deleted"]["members"] == 1
    assert partial["deleted"]["schedules"] == 1
    assert partial["deleted"]["poll_votes"] == 1
    assert db.get_member(7102) is None
    assert db.get_member(7103) is not None
    assert db.get_member(7101) is not None and len(db.get_schedule(7101)) == 1

    # Без ограничений удаляются все оставшиеся неактивные, активные не трогаются.
    result = db.purge_inactive_members()
    assert result["count"] == 2
    assert {u["user_id"] for u in result["users"]} == {7103, 7104}
    assert db.get_member(7103) is None and db.get_member(7104) is None
    assert db.get_member(7101) is not None
    assert len(db.get_schedule(7101)) == 1
    assert db.list_inactive_members() == []


# ---------------------------------------------------------------------------
# Миграция старых баз
# ---------------------------------------------------------------------------

SNAPSHOTS = [
    (r"C:\Users\Admin\Downloads\imperium (2).sqlite3", {"members": 38, "excluded": 8, "daily_runs": 16}),
    (r"C:\Users\Admin\Downloads\imperium.sqlite3", {"members": 35, "excluded": 8, "daily_runs": 13}),
    (r"C:\Users\Admin\Desktop\tgBot\imperium_poll_bot\imperium.sqlite3", {"members": 27, "excluded": 8, "daily_runs": 0}),
]


@pytest.mark.parametrize("src, expected_counts", SNAPSHOTS)
def test_legacy_snapshot_migration_preserves_data_and_backup(tmp_path, src, expected_counts):
    if not os.path.exists(src):
        pytest.skip(f"Нет локального снимка {src}")
    dst = tmp_path / "legacy.sqlite3"
    shutil.copy2(src, dst)

    con = sqlite3.connect(dst)
    con.row_factory = sqlite3.Row
    before_counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("members", "excluded", "settings", "daily_runs")}
    before_excluded = sorted(r["username"] for r in con.execute("SELECT username FROM excluded"))
    before_members = [tuple(r) for r in con.execute("SELECT id, user_id, username, first_name, active FROM members ORDER BY id")]
    before_settings = sorted(tuple(r) for r in con.execute("SELECT key, value FROM settings"))
    has_votes = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='poll_votes'").fetchone() is not None
    before_votes = con.execute("SELECT COUNT(*) FROM poll_votes").fetchone()[0] if has_votes else 0
    con.close()

    for k in ("members", "excluded", "daily_runs"):
        assert before_counts[k] == expected_counts[k]
    assert before_counts["excluded"] == len(main.EXCLUDED_DEFAULT)

    db = Database(str(dst))
    try:
        # Бэкап создан рядом и содержит исходную старую базу (user_version=0, без новых таблиц).
        assert db.backup_path is not None and os.path.exists(db.backup_path)
        assert ".backup-" in os.path.basename(db.backup_path)
        bcon = sqlite3.connect(db.backup_path)
        try:
            assert bcon.execute("PRAGMA user_version").fetchone()[0] == 0
            assert bcon.execute("SELECT COUNT(*) FROM members").fetchone()[0] == before_counts["members"]
            assert bcon.execute("SELECT COUNT(*) FROM excluded").fetchone()[0] == before_counts["excluded"]
            assert bcon.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='exclusions'").fetchone() is None
        finally:
            bcon.close()

        # Старые данные не изменились.
        after_members = [tuple(r) for r in db.conn.execute("SELECT id, user_id, username, first_name, active FROM members ORDER BY id")]
        assert after_members == before_members
        after_settings_map = {
            r["key"]: r["value"] for r in db.conn.execute("SELECT key, value FROM settings")
        }
        # Все старые настройки сохранены без изменений; новые ключи only добавляются.
        for key, value in before_settings:
            assert after_settings_map[key] == value
        assert {"seed_members_done", "seed_excluded_done", "schema_version"} <= set(after_settings_map)
        assert db.conn.execute("SELECT COUNT(*) FROM daily_runs").fetchone()[0] == before_counts["daily_runs"]
        assert "poll_options" in {r["name"] for r in db.conn.execute("PRAGMA table_info(daily_runs)")}
        if has_votes:
            assert db.conn.execute("SELECT COUNT(*) FROM poll_votes").fetchone()[0] == before_votes
        # Старая таблица excluded сохранена без изменений, новая exclusions заполнена.
        after_excluded = sorted(r["username"] for r in db.conn.execute("SELECT username FROM excluded"))
        assert after_excluded == before_excluded
        exclusions = db.list_excluded()
        assert len(exclusions) == len(before_excluded)
        assert all(r["source"] == "legacy" for r in exclusions if r["source"] is not None)
        assert sorted(r["username"] for r in exclusions) == sorted(u.lower() for u in before_excluded)
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == main.SCHEMA_VERSION
        assert db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.get_setting("schema_version") == str(main.SCHEMA_VERSION)
        assert db.get_setting("seed_members_done") == "1"
        assert db.get_setting("seed_excluded_done") == "1"
        # Шаблон опроса сохранён (или создан по умолчанию, если его не было).
        assert db.get_template()["options"]
        # Старые участники не дублируются.
        assert db.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == before_counts["members"]
    finally:
        db.close()

    # Повторное открытие: миграция идемпотентна, новой резервной копии нет.
    backups_before = sorted(p.name for p in tmp_path.glob("legacy.sqlite3.backup-*.sqlite3"))
    assert len(backups_before) == 1
    db2 = Database(str(dst))
    try:
        assert db2.backup_path is None
        assert len(db2.list_excluded()) == len(before_excluded)
        assert db2.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == before_counts["members"]
    finally:
        db2.close()
    backups_after = sorted(p.name for p in tmp_path.glob("legacy.sqlite3.backup-*.sqlite3"))
    assert backups_after == backups_before


def test_legacy_snapshot_username_resolves_when_member_registers(tmp_path):
    src = r"C:\Users\Admin\Downloads\imperium (2).sqlite3"
    if not os.path.exists(src):
        pytest.skip("Нет локального снимка")
    dst = tmp_path / "legacy.sqlite3"
    shutil.copy2(src, dst)
    db = Database(str(dst))
    try:
        excluded_before = len(db.list_excluded())
        # Grecha0228 есть в исключениях и (возможно) в members; регистрируем по username.
        res = db.register_telegram_user(9001, "grecha0228", "Греча", None, source="chat_member")
        row = db.get_member(9001)
        assert result_active(res, row)
        assert db.is_excluded(9001, "grecha0228") is True
        ex = db.conn.execute("SELECT * FROM exclusions WHERE username='grecha0228' COLLATE NOCASE").fetchone()
        assert ex is not None and ex["user_id"] == 9001
        assert len(db.list_excluded()) == excluded_before
    finally:
        db.close()


def result_active(res, row):
    """После привязки placeholder к Telegram ID пользователь остаётся в исключениях,
    но членство активное (исключение не влияет на active)."""
    return bool(res["active"]) and bool(row["active"])
