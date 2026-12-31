import asyncio
from datetime import date, datetime, timedelta

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

import main
from main import (
    EXPIRY_TEXT,
    MAX_AHEAD_DAYS,
    MAX_DURATION_DAYS,
    Database,
    ParsedScheduleEntry,
    TIMEZONE,
)

D = date


def msk(y, m, dd, hh=10, mm=0, ss=0):
    return datetime(y, m, dd, hh, mm, ss, tzinfo=TIMEZONE)


def entries(*items):
    return [ParsedScheduleEntry(D(*d), t, r) for d, t, r in items]


# ---------------------------------------------------------------------------
# Сохранение, замена, дубликаты
# ---------------------------------------------------------------------------


def test_replace_schedule_add_update_and_duplicate(use_db):
    db = use_db
    now1 = msk(2026, 12, 26, 10, 0)
    res = db.replace_schedule(
        1001,
        entries(((2026, 12, 26), "22:00", "школа"), ((2026, 12, 27), "23:00", None)),
        now=now1,
    )
    assert res["status"] == "added"
    assert res["count"] == 2
    assert res["first_date"] == "2026-12-26" and res["last_date"] == "2026-12-27"
    assert res["expires_at"] == "2026-12-27T23:59:59+03:00"
    rows = db.get_schedule(1001)
    assert [(r["schedule_date"], r["until_time"], r["reason"]) for r in rows] == [
        ("2026-12-26", "22:00", "школа"),
        ("2026-12-27", "23:00", None),
    ]
    assert all(r["expires_at"].endswith("23:59:59+03:00") for r in rows)
    hist = db.get_schedule_history(user_id=1001)
    assert [(h["schedule_date"], h["change_type"], h["archived_at"]) for h in hist] == [
        ("2026-12-27", "added", None),
        ("2026-12-26", "added", None),
    ]
    acts = db.get_action_history(user_id=1001)
    assert [a["action"] for a in acts] == ["schedule_add"]
    assert "Добавлен график" in acts[0]["details"]
    assert "22:00" in acts[0]["details"] and "школа" in acts[0]["details"]

    # Повторная отправка того же графика — дружелюбный отказ без дублей.
    dup = db.replace_schedule(
        1001,
        entries(((2026, 12, 26), "22:00", "школа"), ((2026, 12, 27), "23:00", None)),
        now=msk(2026, 12, 26, 11, 0),
    )
    assert dup["status"] == "unchanged"
    assert len(db.get_schedule(1001)) == 2
    assert len(db.get_schedule_history(user_id=1001)) == 2
    assert [a["action"] for a in db.get_action_history(user_id=1001)] == ["schedule_add"]

    # Новый график полностью заменяет старый, старая версия остаётся в истории.
    now2 = msk(2026, 12, 26, 12, 0)
    upd = db.replace_schedule(
        1001,
        entries(((2026, 12, 28), "20:30", "гости")),
        now=now2,
    )
    assert upd["status"] == "updated"
    assert upd["old_count"] == 2 and upd["count"] == 1
    rows2 = db.get_schedule(1001)
    assert [(r["schedule_date"], r["until_time"], r["reason"]) for r in rows2] == [
        ("2026-12-28", "20:30", "гости")
    ]
    hist2 = db.get_schedule_history(user_id=1001)
    # Журнал версий: 2 исходных 'added' + 2 архивных 'replaced' + 1 новый 'updated'.
    assert len(hist2) == 5
    assert len([h for h in hist2 if h["change_type"] == "added"]) == 2
    assert len([h for h in hist2 if h["change_type"] == "updated"]) == 1
    replaced = [h for h in hist2 if h["change_type"] == "replaced"]
    assert len(replaced) == 2
    assert all(h["archived_at"] for h in replaced)
    assert {h["schedule_date"] for h in replaced} == {"2026-12-26", "2026-12-27"}
    # Старые записи не потеряны: их время и причины сохранились в истории.
    assert {(h["schedule_date"], h["until_time"], h["reason"]) for h in replaced} == {
        ("2026-12-26", "22:00", "школа"),
        ("2026-12-27", "23:00", None),
    }
    acts2 = db.get_action_history(user_id=1001)
    assert [a["action"] for a in acts2] == ["schedule_update", "schedule_add"]
    assert "Было дней: 2" in acts2[0]["details"]

    # Замена на такой же набор, как сейчас, тоже отклоняется как дубликат.
    dup2 = db.replace_schedule(1001, entries(((2026, 12, 28), "20:30", "гости")), now=now2)
    assert dup2["status"] == "unchanged"


def test_replace_schedule_validates_input(use_db):
    db = use_db
    with pytest.raises(ValueError):
        db.replace_schedule(1001, [])
    with pytest.raises(ValueError):
        db.replace_schedule(1001, [(D(2026, 12, 26), "99:99", None)])


def test_schedule_summary_no_schedule_active_expired(use_db):
    db = use_db
    assert db.get_schedule_summary(2001, now=msk(2026, 12, 26)) is None
    db.replace_schedule(2001, entries(((2026, 12, 26), "22:00", None), ((2026, 12, 27), "23:30", "работа")), now=msk(2026, 12, 26, 9, 0))
    s = db.get_schedule_summary(2001, now=msk(2026, 12, 27, 23, 59))
    assert s is not None
    assert s["expired"] is False
    assert s["count"] == 2 and s["span_days"] == 2
    assert s["last_date"] == "2026-12-27"
    assert s["last_until_time"] == "23:30" and s["last_reason"] == "работа"
    assert s["expires_at"] == "2026-12-27T23:59:59+03:00"
    # На следующий день после последнего дня — истёк.
    s2 = db.get_schedule_summary(2001, now=msk(2026, 12, 28, 0, 0, 1))
    assert s2["expired"] is True
    # 23:59:59 последнего дня — ещё действует.
    s3 = db.get_schedule_summary(2001, now=msk(2026, 12, 27, 23, 59))
    assert s3["expired"] is False


# ---------------------------------------------------------------------------
# Продление
# ---------------------------------------------------------------------------


def test_extend_schedule_reuses_last_day_time_and_reason(use_db):
    db = use_db
    assert db.extend_schedule(3001, 3, now=msk(2026, 12, 26)) == {"status": "no_schedule"}

    db.replace_schedule(
        3001,
        entries(((2026, 12, 26), "22:00", "школа"), ((2026, 12, 27), "23:00", "работа")),
        now=msk(2026, 12, 26, 9, 0),
    )
    res = db.extend_schedule(3001, 2, now=msk(2026, 12, 27, 12, 0))
    assert res["status"] == "extended"
    assert res["days"] == 2
    assert res["start_date"] == "2026-12-28" and res["end_date"] == "2026-12-29"
    assert res["until_time"] == "23:00" and res["reason"] == "работа"
    assert res["expires_at"] == "2026-12-29T23:59:59+03:00"
    assert res["previous_last_date"] == "2026-12-27"
    rows = db.get_schedule(3001)
    assert [(r["schedule_date"], r["until_time"], r["reason"]) for r in rows] == [
        ("2026-12-26", "22:00", "школа"),
        ("2026-12-27", "23:00", "работа"),
        ("2026-12-28", "23:00", "работа"),
        ("2026-12-29", "23:00", "работа"),
    ]
    hist = [h for h in db.get_schedule_history(user_id=3001) if h["change_type"] == "extended"]
    assert [(h["schedule_date"], h["until_time"], h["reason"]) for h in hist] == [
        ("2026-12-29", "23:00", "работа"),
        ("2026-12-28", "23:00", "работа"),
    ]
    acts = db.get_action_history(user_id=3001)
    assert [a["action"] for a in acts] == ["schedule_extend", "schedule_add"]
    assert "Продлён на 2 дня" in acts[0]["details"]
    assert "28.12.2026–29.12.2026" in acts[0]["details"]

    # Повторное продление добавляет дни после нового последнего дня, без дублей.
    res2 = db.extend_schedule(3001, 1, now=msk(2026, 12, 27, 13, 0))
    assert res2["start_date"] == "2026-12-30" and res2["end_date"] == "2026-12-30"
    dates = [r["schedule_date"] for r in db.get_schedule(3001)]
    assert dates == ["2026-12-26", "2026-12-27", "2026-12-28", "2026-12-29", "2026-12-30"]
    assert len(set(dates)) == len(dates)


def test_extend_expired_schedule_rejected_without_changes(use_db):
    db = use_db
    db.replace_schedule(3002, entries(((2026, 12, 26), "22:00", "школа")), now=msk(2026, 12, 25, 9, 0))
    before = [dict(r) for r in db.get_schedule(3002)]
    res = db.extend_schedule(3002, 3, now=msk(2026, 12, 27, 0, 0, 1))
    assert res == {"status": "expired", "last_date": "2026-12-26"}
    assert [dict(r) for r in db.get_schedule(3002)] == before
    assert [a["action"] for a in db.get_action_history(user_id=3002)] == ["schedule_add"]


def test_extend_schedule_validation_and_limit(use_db):
    db = use_db
    db.replace_schedule(3003, entries(((2026, 12, 26), "22:00", None)), now=msk(2026, 12, 26, 9, 0))
    for bad in (0, -1, MAX_DURATION_DAYS + 1, True, "3", 1.5):
        with pytest.raises(ValueError):
            db.extend_schedule(3003, bad, now=msk(2026, 12, 26, 12, 0))
    # Последний допустимый день — today + MAX_AHEAD_DAYS.
    last_allowed = D(2026, 12, 26) + timedelta(days=MAX_AHEAD_DAYS)
    db.replace_schedule(
        3004,
        entries(((last_allowed.year, last_allowed.month, last_allowed.day), "22:00", None)),
        now=msk(2026, 12, 26, 9, 0),
    )
    with pytest.raises(ValueError) as exc_info:
        db.extend_schedule(3004, 1, now=msk(2026, 12, 26, 12, 0))
    assert "дальше" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Отчёт
# ---------------------------------------------------------------------------


def _setup_report_db(db):
    base_now = msk(2026, 12, 26, 9, 0)
    # 1101 Анна, 23:00, причина с HTML
    db.register_telegram_user(1101, "anna", "Анна", None)
    db.replace_schedule(1101, entries(((2026, 12, 27), "23:00", "работа <b>")), now=base_now)
    # 1102 Борис, 21:00, с Discord-ником
    db.register_telegram_user(1102, "boris", "Борис", None)
    db.set_discord_nickname(1102, "Boris#777")
    db.replace_schedule(1102, entries(((2026, 12, 27), "21:00", None)), now=base_now)
    # 1103 исключён, 20:00
    db.register_telegram_user(1103, "vor", "Вор", None)
    db.replace_schedule(1103, entries(((2026, 12, 27), "20:00", None)), now=base_now)
    db.exclude_target(user_id=1103, username="vor", actor={"id": 1, "first_name": "Админ"})
    # 1104 неактивен (вышел), 19:00
    db.register_telegram_user(1104, "left", "Ушедший", None)
    db.replace_schedule(1104, entries(((2026, 12, 27), "19:00", None)), now=base_now)
    db.deactivate_member(1104, source="chat_member", action="member_leave")
    # 1105 активен, без графика
    db.register_telegram_user(1105, "noschedule", "Безграфиковый", None)
    # 1106 Анна (тёзка), 23:00 — сортировка по user_id
    db.register_telegram_user(1106, "anna2", "Анна", None)
    db.replace_schedule(1106, entries(((2026, 12, 27), "23:00", "учёба")), now=base_now)
    # 1107 активен, график на другую дату
    db.register_telegram_user(1107, "otherday", "Другой", None)
    db.replace_schedule(1107, entries(((2026, 12, 28), "18:00", None)), now=base_now)


def test_build_schedule_report_rule_filter_sort_and_format(use_db):
    db = use_db
    _setup_report_db(db)
    chunks = main.build_schedule_report(db, D(2026, 12, 27))
    assert len(chunks) == 1
    text = chunks[0]
    assert "График участников" in text and "27.12.2026" in text
    assert "МСК" in text
    # В блоке участников только активные, неисключённые, с графиком на дату.
    participants_part = text.split("Без графика", 1)[0]
    no_schedule_part = text.split("Без графика", 1)[1].split("Опрос на", 1)[0]
    assert "Вор" not in text and "Ушедший" not in text
    assert "Безграфиковый" not in participants_part and "Другой" not in participants_part
    # Активные участники без графика на дату — в отдельном блоке.
    assert "Безграфиковый (@noschedule)" in no_schedule_part
    assert "Другой (@otherday)" in no_schedule_part
    # Сортировка: 21:00 Борис, затем 23:00 Анна (1101), затем 23:00 Анна (1106).
    pos_boris = participants_part.index("Борис")
    pos_anna1 = participants_part.index("работа")
    pos_anna2 = participants_part.index("учёба")
    assert pos_boris < pos_anna1 < pos_anna2
    # Discord-ник отображается.
    assert "Discord: Boris#777" in text
    # Имя показывается вместе с @username.
    assert "Борис (@boris)" in text and "Анна (@anna2)" in text
    # Без причины — пометка про полный график и пояснение в скобках.
    assert (
        "Борис (@boris) (Discord: Boris#777) — будет сидеть полный график до 21:00 "
        "(т.к. не написал причину)"
    ) in text
    # HTML экранирован, причина показана.
    assert "работа &lt;b&gt;" in text and "работа <b>" not in text
    assert "до 21:00" in text and "до 23:00" in text
    assert "Анна (@anna) — до 23:00 (причина: работа &lt;b&gt;)" in text
    assert "Анна (@anna2) — до 23:00 (причина: учёба)" in text
    assert text.count("•") == 3
    assert len(text) < 4096

    # После /include исключённый снова попадает в отчёт (график был сохранён).
    assert db.is_excluded(1103, "vor") is True
    assert len(db.get_schedule(1103)) == 1
    assert db.include_target(user_id=1103) is True
    text2 = main.build_schedule_report(db, D(2026, 12, 27))[0]
    assert "Вор" in text2 and "до 20:00" in text2
    assert text2.index("Вор") < text2.index("Борис")

    # После исключения Анны (1101) её график сохраняется, но в отчёте её нет.
    db.exclude_target(user_id=1101, username="anna")
    text3 = main.build_schedule_report(db, D(2026, 12, 27))[0]
    assert "работа" not in text3
    assert "учёба" in text3
    assert len(db.get_schedule(1101)) == 1


def test_build_schedule_report_empty_and_chunking(use_db):
    db = use_db
    empty = main.build_schedule_report(db, D(2026, 12, 27))
    assert len(empty) == 1
    assert "Нет участников с графиком на эту дату" in empty[0]
    assert "27.12.2026" in empty[0]

    # Много участников: отчёт разбивается на несколько сообщений, никто не теряется.
    count = 90
    now = msk(2026, 12, 26, 9, 0)
    for i in range(count):
        uid = 5000 + i
        db.register_telegram_user(uid, f"user{i:03d}", f"Участник{i:03d}", None)
        db.replace_schedule(uid, entries(((2026, 12, 27), "22:00", "длинная причина для проверки разбиения")), now=now)
    chunks = main.build_schedule_report(db, D(2026, 12, 27))
    assert len(chunks) > 1
    assert all(len(c) < 4096 for c in chunks)
    assert all("График участников" in c and "МСК" in c for c in chunks)
    joined = "\n".join(chunks)
    for i in (0, 44, 89):
        assert f"Участник{i:03d}" in joined
    assert joined.count("•") == count
    assert sum("(продолжение)" in c for c in chunks) == len(chunks) - 1


def test_build_schedule_report_includes_poll_results_and_filters(use_db):
    db = use_db
    _setup_report_db(db)
    # Опрос опубликован 26.12 на 27.12; снимок вариантов не должен зависеть от нового шаблона.
    db.set_template("Другой шаблон на {date}", ["Совсем другой вариант"], remaining=None)
    db.record_run(
        "2026-12-26",
        "scheduled",
        700,
        "poll-27",
        ["Буду ровно в 19:00", "Не смогу быть"],
    )
    db.record_vote("poll-27", 1102, "boris", "Борис", [0])  # активен, есть график
    db.register_telegram_user(1201, "voter2", "Голосующий <b>", None)
    db.record_vote("poll-27", 1201, "voter2", "Голосующий <b>", [1])
    db.record_vote("poll-27", 1103, "vor", "Вор", [0])  # исключён
    db.record_vote("poll-27", 1104, "left", "Ушедший", [1])  # неактивен
    db.record_vote("poll-27", 1105, "noschedule", "Безграфиковый", [0])  # активен, без графика

    text = "\n".join(main.build_schedule_report(db, D(2026, 12, 27)))
    assert "Опрос на 27.12.2026" in text
    assert "проголосовали: 3 из 5" in text
    assert "исключённые и неактивные не показаны" in text
    assert "Буду ровно в 19:00" in text and "Не смогу быть" in text
    assert "Совсем другой вариант" not in text
    assert "Борис" in text and "Голосующий &lt;b&gt;" in text and "Безграфиковый" in text
    assert "Вор" not in text and "Ушедший" not in text
    # Маркер «•» остаётся только у списка графиков.
    assert text.count("•") == 3
    # В блоке опроса участники сгруппированы по вариантам, внутри — по имени,
    # и рядом с именем обязательно показан @username (чтобы не путать тёзок).
    poll_part = text.split("Опрос на 27.12.2026", 1)[1].split("Не проголосовали</b>", 1)[0]
    assert "Борис (@boris)" in poll_part
    assert "Безграфиковый (@noschedule)" in poll_part
    assert "Голосующий &lt;b&gt; (@voter2)" in poll_part
    assert poll_part.index("Буду ровно в 19:00") < poll_part.index("Безграфиковый") < poll_part.index("Не смогу быть")
    # Отдельный блок: активные неисключённые участники, которые не голосовали.
    assert "Не проголосовали</b> — 3:" in text
    non_voters_part = text.split("Не проголосовали</b>", 1)[1]
    assert "Анна (@anna)" in non_voters_part
    assert "Анна (@anna2)" in non_voters_part
    assert "Другой (@otherday)" in non_voters_part
    assert "Вор" not in non_voters_part and "Ушедший" not in non_voters_part
    assert "Борис" not in non_voters_part and "Безграфиковый" not in non_voters_part
    assert "Голосующий" not in non_voters_part


def test_build_schedule_report_poll_fallback_empty_skipped_and_no_poll(use_db):
    db = use_db
    text = "\n".join(main.build_schedule_report(db, D(2026, 12, 27)))
    assert "Опрос на 27.12.2026" in text and "опрос на эту дату не найден" in text

    # Старый опрос без снимка вариантов использует текущий шаблон.
    db.set_template("Сбор на {date}", ["Буду", "Не буду"], remaining=None)
    db.record_run("2026-12-26", "scheduled", 700, "poll-old")
    db.register_telegram_user(1301, "v1", "Первый", None)
    db.record_vote("poll-old", 1301, "v1", "Первый", [0])
    text2 = "\n".join(main.build_schedule_report(db, D(2026, 12, 27)))
    assert "проголосовали: 1:" in text2 and "Буду" in text2 and "Первый" in text2

    # Опрос есть, но голосов нет: все активные участники с ID попадают в «Не проголосовали».
    db.record_run("2026-12-26", "manual", 701, "poll-empty", ["Буду"])
    text3 = "\n".join(main.build_schedule_report(db, D(2026, 12, 27)))
    assert "голосов пока нет" in text3
    assert "Не проголосовали</b> — 1:" in text3 and "Первый (@v1)" in text3

    # Опрос пропущен — считаем, что опроса на дату нет.
    db.record_run("2026-12-26", "skipped", 0)
    text4 = "\n".join(main.build_schedule_report(db, D(2026, 12, 27)))
    assert "опрос на эту дату не найден" in text4


def test_build_schedule_report_hides_schedule_for_absence_votes(use_db):
    db = use_db
    now = msk(2026, 12, 26, 9, 0)
    options = [
        "Могу быть раньше (указать во сколько)",
        "Беру выходной(семья, друзья, обстоятельства)",
        "Не смогу быть(работа, учёба, проблемы)",
        "Приду под конец графика в 22:00-23:00",
        "Буду в 21:00. Сильно задерживаюсь",
        "Опоздаю на час. Буду в 20:00",
        "Буду ровно в 19:00",
    ]
    db.record_run("2026-12-26", "scheduled", 700, "poll-abs", options)

    # Взял выходной, но график до 23:00 — в блоке графиков его быть не должно.
    db.register_telegram_user(2301, "rest", "Отдыхающий", None)
    db.replace_schedule(2301, entries(((2026, 12, 27), "23:00", "был график")), now=now)
    db.record_vote("poll-abs", 2301, "rest", "Отдыхающий", [1])

    # Не сможет быть и графика нет — не показываем в «Без графика» и не напоминаем.
    db.register_telegram_user(2302, "absent", "НеСможет", None)
    db.record_vote("poll-abs", 2302, "absent", "НеСможет", [2])

    # Обычный голос (не отсутствие) график не скрывает.
    db.register_telegram_user(2303, "late", "Опоздавший", None)
    db.replace_schedule(2303, entries(((2026, 12, 27), "23:00", None)), now=now)
    db.record_vote("poll-abs", 2303, "late", "Опоздавший", [4])

    # Активный без графика и без голоса остаётся в «Без графика».
    db.register_telegram_user(2304, "nosched", "БезГрафика", None)

    text = "\n".join(main.build_schedule_report(db, D(2026, 12, 27)))
    schedule_part = text.split("Без графика", 1)[0]
    no_schedule_part = text.split("Без графика", 1)[1].split("Опрос на", 1)[0]
    poll_part = text.split("Опрос на 27.12.2026", 1)[1].split("Не проголосовали</b>", 1)[0]

    assert "Отдыхающий (@rest)" not in schedule_part
    assert "Опоздавший (@late)" in schedule_part
    assert "до 23:00" in schedule_part
    assert "Отдыхающий (@rest)" in poll_part
    assert "НеСможет (@absent)" in poll_part
    assert "Беру выходной" in poll_part and "Не смогу быть" in poll_part
    assert "НеСможет (@absent)" not in no_schedule_part
    assert "БезГрафика (@nosched)" in no_schedule_part

    # В список напоминаний о графике проголосовавшие за отсутствие не попадают.
    no_schedule_ids = {m["user_id"] for m in main._no_schedule_members(db, D(2026, 12, 27))}
    assert 2302 not in no_schedule_ids and 2301 not in no_schedule_ids
    assert 2304 in no_schedule_ids

    # CSV-отчёт использует те же правила.
    csv_rows = [
        line.split(";")
        for line in main.build_report_csv(db, D(2026, 12, 27))
        .decode("utf-8-sig")
        .splitlines()[1:]
    ]
    assert not any(
        row[0] == "27.12.2026" and row[1] == "График" and row[3] == "rest"
        for row in csv_rows
    )
    assert any(
        row[0] == "27.12.2026" and row[1] == "График" and row[3] == "late"
        for row in csv_rows
    )
    assert not any(
        row[0] == "27.12.2026" and row[1] == "Без графика" and row[3] == "absent"
        for row in csv_rows
    )
    assert any(
        row[0] == "27.12.2026" and row[1] == "Опрос" and row[3] == "rest"
        for row in csv_rows
    )


def test_build_schedule_report_poll_only_excluded_and_chunking(use_db):
    db = use_db
    db.record_run("2026-12-26", "scheduled", 700, "poll-excluded", ["Буду", "Не буду"])
    db.register_telegram_user(1401, "excluded_voter", "Исключённый", None)
    db.exclude_target(user_id=1401, username="excluded_voter")
    db.record_vote("poll-excluded", 1401, "excluded_voter", "Исключённый", [0])
    text = "\n".join(main.build_schedule_report(db, D(2026, 12, 27)))
    assert "проголосовали: 0 из 1" in text and "Исключённый" not in text
    assert "Не проголосовали:</b> нет" in text

    # Много голосов в опросе: отчёт разбивается, все голоса и названия вариантов на месте.
    db.record_run("2026-12-26", "scheduled", 702, "poll-big", ["Буду", "Не буду"])
    for i in range(300):
        uid = 6000 + i
        db.register_telegram_user(uid, f"pvoter{i:03d}", f"Голосующий{i:03d}", None)
        db.record_vote("poll-big", uid, f"pvoter{i:03d}", f"Голосующий{i:03d}", [i % 2])
    chunks = main.build_schedule_report(db, D(2026, 12, 27))
    assert len(chunks) > 1
    assert all(len(c) < 4096 for c in chunks)
    assert all("График участников" in c and "МСК" in c for c in chunks)
    assert sum("(продолжение)" in c for c in chunks) == len(chunks) - 1
    joined = "\n".join(chunks)
    for i in (0, 149, 299):
        assert f"Голосующий{i:03d}" in joined
    assert "Опрос на 27.12.2026" in joined and "проголосовали: 300:" in joined


def test_build_schedule_report_non_voters_usernames_and_all_voted(use_db):
    db = use_db
    now = msk(2026, 12, 26, 9, 0)
    db.record_run("2026-12-26", "scheduled", 700, "poll-nv", ["Буду", "Не буду"])
    db.register_telegram_user(2101, "voted_user", "Проголосовавший", None)
    db.replace_schedule(2101, entries(((2026, 12, 27), "22:00", "работа")), now=now)
    db.register_telegram_user(2102, "silent_user", "Молчун", None)
    db.register_telegram_user(2103, None, "Без ника", None)
    db.register_telegram_user(2104, "banned_user", "Исключённый", None)
    db.exclude_target(user_id=2104, username="banned_user")
    db.register_telegram_user(2105, "gone_user", "Ушедший", None)
    db.deactivate_member(2105, source="chat_member", action="member_leave")
    db.record_vote("poll-nv", 2101, "voted_user", "Проголосовавший", [0])

    text = "\n".join(main.build_schedule_report(db, D(2026, 12, 27)))
    assert "Не проголосовали</b> — 2:" in text
    part = text.split("Не проголосовали</b>", 1)[1]
    assert "Молчун (@silent_user)" in part
    assert "Без ника" in part
    assert "Исключённый" not in part and "Ушедший" not in part
    assert "Проголосовавший" not in part
    # Тот, кто голосовал, не упоминается как не проголосовавший.
    assert text.index("Не проголосовали</b>") > text.index("Проголосовавший")

    # Как только проголосовали все активные — блок сообщает, что не проголосовавших нет.
    db.record_vote("poll-nv", 2102, "silent_user", "Молчун", [1])
    db.record_vote("poll-nv", 2103, None, "Без ника", [1])
    text2 = "\n".join(main.build_schedule_report(db, D(2026, 12, 27)))
    assert "Не проголосовали:</b> нет" in text2
    non_voters_part2 = text2.split("Не проголосовали:</b>", 1)[1]
    assert "Молчун (@silent_user)" not in non_voters_part2
    # А в блоке результатов опроса имя теперь тоже с @username.
    poll_part2 = text2.split("Опрос на 27.12.2026", 1)[1].split("Не проголосовали:</b>", 1)[0]
    assert "Молчун (@silent_user)" in poll_part2
    assert "Без ника (ID 2103)" in poll_part2


def test_build_schedule_report_same_name_voter_and_non_voter_and_blocks(use_db):
    db = use_db
    db.record_run("2026-12-26", "scheduled", 700, "poll-ilya", ["Буду", "Не буду"])
    db.register_telegram_user(2201, "ilya_voted", "Илья", None)
    db.register_telegram_user(2202, "ilya_silent", "Илья", None)
    db.record_vote("poll-ilya", 2201, "ilya_voted", "Илья", [0])

    text = "\n".join(main.build_schedule_report(db, D(2026, 12, 27)))
    poll_part = text.split("Опрос на 27.12.2026", 1)[1].split("Не проголосовали</b>", 1)[0]
    non_voters_part = text.split("Не проголосовали</b>", 1)[1]
    # Тёзки различаются по @username: проголосовавший только в блоке опроса,
    # не проголосовавший — только в списке «Не проголосовали».
    assert "Илья (@ilya_voted)" in poll_part
    assert "Илья (@ilya_silent)" not in poll_part
    assert "Илья (@ilya_silent)" in non_voters_part
    assert "Илья (@ilya_voted)" not in non_voters_part
    # Отчёт разделён на визуальные блоки с заголовками и разделителями.
    assert main.REPORT_DIVIDER in text
    assert "👥 <b>Участники</b>" in text
    assert "📈 <b>Опрос на 27.12.2026</b>" in text
    assert "🙋 <b>Не проголосовали</b>" in text
    assert "🕒 Часовой пояс: Europe/Moscow (МСК)." in text


# ---------------------------------------------------------------------------
# Истечение срока и уведомления
# ---------------------------------------------------------------------------


def test_expired_candidates_and_claim_state_machine(use_db):
    db = use_db
    db.replace_schedule(4001, entries(((2026, 12, 26), "22:00", None)), now=msk(2026, 12, 25, 9, 0))
    db.replace_schedule(4002, entries(((2026, 12, 27), "22:00", None)), now=msk(2026, 12, 26, 9, 0))
    cands = db.get_expired_schedule_candidates(today=D(2026, 12, 27))
    assert [(c["user_id"], c["last_date"], c["expires_at"]) for c in cands] == [
        (4001, "2026-12-26", "2026-12-26T23:59:59+03:00")
    ]
    exp = cands[0]["expires_at"]
    t0 = msk(2026, 12, 27, 0, 0, 5)
    assert db.claim_expiry_notification(4001, exp, "2026-12-26", now=t0) is True
    # Повторный захват во время отправки (или из параллельного процесса) невозможен.
    assert db.claim_expiry_notification(4001, exp, "2026-12-26", now=t0 + timedelta(seconds=30)) is False
    # «Зависшая» отправка старше 10 минут может быть перехвачена (восстановление после падения процесса).
    assert db.claim_expiry_notification(4001, exp, "2026-12-26", now=t0 + timedelta(minutes=11)) is True
    db.finish_expiry_notification(4001, exp, "sent")
    assert db.claim_expiry_notification(4001, exp, "2026-12-26", now=t0 + timedelta(hours=2)) is False
    # blocked/undeliverable тоже не повторяются для того же срока.
    for terminal, exp2 in (
        ("blocked", "2026-12-27T23:59:59+03:00"),
        ("undeliverable", "2026-12-28T23:59:59+03:00"),
    ):
        assert db.claim_expiry_notification(4002, exp2, "2026-12-27") is True
        db.finish_expiry_notification(4002, exp2, terminal)
        assert db.claim_expiry_notification(4002, exp2, "2026-12-27") is False
    # Временная ошибка: release -> failed -> можно повторить.
    assert db.claim_expiry_notification(4002, "2027-01-01T23:59:59+03:00", "2027-01-01") is True
    db.release_expiry_claim(4002, "2027-01-01T23:59:59+03:00")
    assert db.claim_expiry_notification(4002, "2027-01-01T23:59:59+03:00", "2027-01-01") is True
    db.finish_expiry_notification(4002, "2027-01-01T23:59:59+03:00", "sent")
    # Новый срок (после продления/нового графика) — новое уведомление разрешено.
    assert db.claim_expiry_notification(4002, "2027-01-02T23:59:59+03:00", "2027-01-02") is True


class FakeBot:
    def __init__(self):
        self.calls = []
        self.outcomes = {}

    def plan(self, chat_id, *outcomes):
        self.outcomes.setdefault(chat_id, []).extend(outcomes)

    async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        self.calls.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        queue = self.outcomes.get(chat_id)
        if queue:
            outcome = queue.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
        return None

    def calls_for(self, chat_id):
        return [c for c in self.calls if c["chat_id"] == chat_id]


@pytest.fixture
def expiry_env(use_db, monkeypatch):
    fixed_today = D(2026, 12, 27)
    fake_bot = FakeBot()
    monkeypatch.setattr(main, "bot", fake_bot)
    monkeypatch.setattr(main, "today_msk", lambda: fixed_today)
    monkeypatch.setattr(main, "_expiry_lock", asyncio.Lock())
    return use_db, fake_bot, monkeypatch


async def test_notify_expiry_sends_exact_text_once(expiry_env):
    db, fake_bot, monkeypatch = expiry_env
    db.register_telegram_user(4101, "expiring", "Истекающий", None)
    db.replace_schedule(4101, entries(((2026, 12, 26), "22:00", None)), now=msk(2026, 12, 25, 9, 0))

    await main.notify_expired_schedules(reason="test")
    calls = fake_bot.calls_for(4101)
    assert len(calls) == 1
    assert calls[0]["text"] == EXPIRY_TEXT
    assert EXPIRY_TEXT == (
        "Срок действия твоего графика завершился. Если график изменился или ты хочешь "
        "продолжить его действие, отправь боту новую информацию. Если ничего не изменилось, "
        "просто продли текущий график."
    )
    buttons = [b.text for row in calls[0]["reply_markup"].inline_keyboard for b in row]
    assert "Отправить новый график" in buttons and "Продлить график" in buttons
    state = db.conn.execute("SELECT * FROM schedule_expiry_state WHERE user_id=4101").fetchone()
    assert state["status"] == "sent" and state["last_expires_at"] == "2026-12-26T23:59:59+03:00"
    actions = [a for a in db.get_action_history(user_id=4101) if a["action"] == "schedule_expire"]
    assert len(actions) == 1
    assert "Уведомление отправлено" in actions[0]["details"]

    # Повторный запуск (в т.ч. после «перезапуска») не отправляет уведомление второй раз.
    monkeypatch.setattr(main, "_expiry_lock", asyncio.Lock())
    await main.notify_expired_schedules(reason="restart")
    assert len(fake_bot.calls_for(4101)) == 1
    assert len([a for a in db.get_action_history(user_id=4101) if a["action"] == "schedule_expire"]) == 1


async def test_notify_expiry_blocked_and_bad_request_do_not_repeat(expiry_env):
    db, fake_bot, monkeypatch = expiry_env
    db.replace_schedule(4201, entries(((2026, 12, 26), "22:00", None)), now=msk(2026, 12, 25, 9, 0))
    db.replace_schedule(4202, entries(((2026, 12, 26), "23:00", None)), now=msk(2026, 12, 25, 9, 0))
    fake_bot.plan(4201, TelegramForbiddenError(method=None, message="Forbidden: bot was blocked by the user"))
    fake_bot.plan(4202, TelegramBadRequest(method=None, message="Bad Request: chat not found"))

    await main.notify_expired_schedules(reason="test")
    assert len(fake_bot.calls_for(4201)) == 1
    assert len(fake_bot.calls_for(4202)) == 1
    s1 = db.conn.execute("SELECT status FROM schedule_expiry_state WHERE user_id=4201").fetchone()["status"]
    s2 = db.conn.execute("SELECT status FROM schedule_expiry_state WHERE user_id=4202").fetchone()["status"]
    assert s1 == "blocked" and s2 == "undeliverable"
    for uid in (4201, 4202):
        acts = [a for a in db.get_action_history(user_id=uid) if a["action"] == "schedule_expire"]
        assert len(acts) == 1 and "не доставлено" in acts[0]["details"].lower()

    # Повторный запуск не долбит Telegram и не пишет повторные события.
    monkeypatch.setattr(main, "_expiry_lock", asyncio.Lock())
    await main.notify_expired_schedules(reason="retry")
    assert len(fake_bot.calls_for(4201)) == 1
    assert len(fake_bot.calls_for(4202)) == 1
    assert len([a for a in db.get_action_history(user_id=4201, limit=100) if a["action"] == "schedule_expire"]) == 1


async def test_notify_expiry_transient_error_retries_then_succeeds(expiry_env):
    db, fake_bot, monkeypatch = expiry_env
    db.replace_schedule(4301, entries(((2026, 12, 26), "22:00", None)), now=msk(2026, 12, 25, 9, 0))
    fake_bot.plan(4301, RuntimeError("network timeout"))

    await main.notify_expired_schedules(reason="first")
    assert len(fake_bot.calls_for(4301)) == 1
    state = db.conn.execute("SELECT status FROM schedule_expiry_state WHERE user_id=4301").fetchone()
    assert state["status"] == "failed"
    assert [a for a in db.get_action_history(user_id=4301) if a["action"] == "schedule_expire"] == []

    monkeypatch.setattr(main, "_expiry_lock", asyncio.Lock())
    await main.notify_expired_schedules(reason="second")
    assert len(fake_bot.calls_for(4301)) == 2
    state2 = db.conn.execute("SELECT status FROM schedule_expiry_state WHERE user_id=4301").fetchone()
    assert state2["status"] == "sent"
    assert len([a for a in db.get_action_history(user_id=4301) if a["action"] == "schedule_expire"]) == 1

    monkeypatch.setattr(main, "_expiry_lock", asyncio.Lock())
    await main.notify_expired_schedules(reason="third")
    assert len(fake_bot.calls_for(4301)) == 2


async def test_notify_expiry_new_extended_schedule_gets_new_notification(expiry_env):
    db, fake_bot, monkeypatch = expiry_env
    db.register_telegram_user(4401, "extender", "Продлевающий", None)
    db.replace_schedule(4401, entries(((2026, 12, 26), "22:00", "школа")), now=msk(2026, 12, 25, 9, 0))
    await main.notify_expired_schedules(reason="first")
    assert len(fake_bot.calls_for(4401)) == 1

    # Пользователь продлил график до 27.12; наступает 28.12 — срок снова истёк.
    db.extend_schedule(4401, 1, now=msk(2026, 12, 26, 12, 0))
    monkeypatch.setattr(main, "today_msk", lambda: D(2026, 12, 28))
    monkeypatch.setattr(main, "_expiry_lock", asyncio.Lock())
    await main.notify_expired_schedules(reason="second")
    assert len(fake_bot.calls_for(4401)) == 2
    state = db.conn.execute("SELECT * FROM schedule_expiry_state WHERE user_id=4401").fetchone()
    assert state["status"] == "sent" and state["last_expires_at"] == "2026-12-27T23:59:59+03:00"


# ---------------------------------------------------------------------------
# История действий
# ---------------------------------------------------------------------------


def test_action_history_records_actions_and_filters(use_db):
    db = use_db
    actor = {"id": 900, "first_name": "Админ", "username": "admin"}
    db.register_telegram_user(6001, "actoruser", "Пользователь", None)
    db.exclude_target(user_id=6001, username="actoruser", actor=actor)
    db.include_target(user_id=6001, username="actoruser", actor=actor)
    db.replace_schedule(6001, entries(((2026, 12, 26), "22:00", None)), now=msk(2026, 12, 26, 9, 0))
    db.extend_schedule(6001, 1, now=msk(2026, 12, 26, 10, 0))
    db.deactivate_member(6001, "actoruser", "Пользователь", None, source="chat_member", action="member_leave")
    db.register_telegram_user(6001, "actoruser", "Пользователь", None, source="chat_member")

    rows = db.get_action_history(limit=50, user_id=6001)
    actions = [r["action"] for r in rows]
    assert actions == [
        "member_return", "member_leave", "schedule_extend", "schedule_add", "include", "exclude", "member_join"
    ]
    for r in rows:
        assert r["user_id"] == 6001
        assert r["first_name"] == "Пользователь"
        assert r["created_at"]
    include_row = [r for r in rows if r["action"] == "include"][0]
    assert include_row["actor_id"] == 900 and include_row["actor_name"] == "Админ (@admin)"
    assert "Возвращён(а) в учёт" in include_row["details"]

    # Фильтр по username (в т.ч. после смены ника — по user_id находится всё).
    by_uname = db.get_action_history(limit=50, username="@ActorUser")
    assert len(by_uname) == len(rows)
    # Ограничение количества.
    assert len(db.get_action_history(limit=3, user_id=6001)) == 3
    assert len(db.get_action_history(limit=0, user_id=6001)) == 1  # clamp до 1
    assert len(db.get_action_history(limit=1000, user_id=6001)) == len(rows)

    text = main.format_history_text(rows)
    assert "История действий" in text
    assert "Обновил(а) график" not in text  # у пользователя не было обновления
    assert "Добавил(а) график" in text and "Продлил(а) график" in text
    assert "администратор: Админ (@admin)" in text
    assert "member_join" not in text
    assert main.format_history_text([]) == "История действий пока пуста."


def test_format_history_text_escapes_and_truncates(use_db):
    db = use_db
    db.log_action(
        user_id=1,
        username="evil",
        first_name="<script>",
        action="schedule_add",
        details="<b>взлом</b> " + "x" * 300,
    )
    text = main.format_history_text(db.get_action_history(limit=5))
    assert "&lt;script&gt;" in text and "<script>" not in text
    assert "&lt;b&gt;взлом&lt;/b&gt;" in text
    assert "…" in text
    assert len(text) < 4000
