from datetime import datetime, time, timedelta
from types import SimpleNamespace

import pytest
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError

import main
from fakes import (
    FakeBot,
    FakeCallbackQuery,
    FakeChat,
    FakeMessage,
    FakeUser,
    button_data,
    buttons,
    make_fsm_factory,
)
from main import CHAT_ID, REPORT_CHAT_ID, TIMEZONE, ParsedScheduleEntry, ScheduleFlow


def fmt(d):
    return d.strftime("%d.%m.%Y")


def today():
    return main.today_msk()


def dt_days(days=0, hh=0, mm=5, ss=0):
    d = today() + timedelta(days=days)
    return datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=TIMEZONE)


@pytest.fixture
def fsm():
    return make_fsm_factory()


@pytest.fixture(autouse=True)
def offline_membership(monkeypatch):
    calls = []

    async def fake_resolve(user):
        calls.append(user.id)
        return True

    monkeypatch.setattr(main, "resolve_membership_for_schedule", fake_resolve)
    return calls


def menu_callback(user, data):
    return FakeCallbackQuery(user, data)


# ---------------------------------------------------------------------------
# /start, /help, личный кабинет
# ---------------------------------------------------------------------------


async def test_start_help_private_and_groups(use_db, fsm):
    user = FakeUser(101, "starter", "Стартер")
    private_msg = FakeMessage(text="/start", user=user, chat=FakeChat(user.id, ChatType.PRIVATE))
    await main.cmd_start_help(private_msg, fsm(user.id))
    assert "Личный кабинет графика" in private_msg.last_text
    assert buttons(private_msg.last_markup) == [
        "Отправить график", "Текущая информация", "Продлить график", "Инструкция"
    ]

    group_msg = FakeMessage(text="/help", user=user, chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP))
    await main.cmd_start_help(group_msg, fsm(user.id))
    assert "/schedule_report" in group_msg.last_text and "/history" in group_msg.last_text
    assert "/now" in group_msg.last_text and "/exclude" in group_msg.last_text
    assert "Для всех участников" in group_msg.last_text
    assert "Для администраторов" in group_msg.last_text
    assert "/start" in group_msg.last_text
    assert "/backup" in group_msg.last_text
    assert "/cleanup purge" in group_msg.last_text

    report_msg = FakeMessage(text="/help", user=user, chat=FakeChat(REPORT_CHAT_ID, ChatType.SUPERGROUP))
    await main.cmd_start_help(report_msg, fsm(user.id))
    assert "/schedule_report" in report_msg.last_text

    foreign_msg = FakeMessage(text="/start", user=user, chat=FakeChat(-100777, ChatType.SUPERGROUP))
    await main.cmd_start_help(foreign_msg, fsm(user.id))
    assert "Добавь меня в рабочую супергруппу" in foreign_msg.last_text


async def test_callback_menu_main_and_group_protection(use_db, fsm):
    user = FakeUser(102, "cbuser", "Кнопочный")
    cb = FakeCallbackQuery(user, "menu:main")
    await main.cb_menu_main(cb, fsm(user.id))
    edit = cb.last_edit
    assert "Личный кабинет графика" in edit["text"]
    assert buttons(edit["reply_markup"]) == [
        "Отправить график", "Текущая информация", "Продлить график", "Инструкция"
    ]
    assert cb.answers and cb.answers[-1]["text"] is None

    # Кнопки личного кабинета в группе не работают и не меняют состояние.
    state = fsm(user.id)
    group_cb = FakeCallbackQuery(user, "menu:new", chat_type=ChatType.SUPERGROUP)
    await main.cb_menu_new(group_cb, state)
    assert group_cb.answers[-1]["show_alert"] is True
    assert "только в личном чате" in group_cb.answers[-1]["text"]
    assert await state.get_state() is None
    assert group_cb.last_edit is None


async def test_help_button_shows_instruction(use_db, fsm):
    user = FakeUser(103)
    cb = FakeCallbackQuery(user, "menu:help")
    await main.cb_menu_help(cb, fsm(user.id))
    text = cb.last_edit["text"]
    assert "Инструкция по отправке графика" in text
    assert "Всё верно" in text and "Продлить график" in text
    assert "Europe/Moscow" in text
    assert "1. Напиши, до какого времени ты доступен" in text
    assert "Причина» необязательна" in text
    assert "т.к. не написал причину" in text
    assert "Отправить график" in buttons(cb.last_edit["reply_markup"])


# ---------------------------------------------------------------------------
# Отправка графика, подтверждение, исправление, дубликаты
# ---------------------------------------------------------------------------


async def test_schedule_send_confirm_save_and_duplicate(use_db, fsm, offline_membership):
    db = use_db
    user = FakeUser(201, "tester", "Тестер")
    state = fsm(user.id)
    t = today()
    tomorrow = t + timedelta(days=1)

    cb_new = FakeCallbackQuery(user, "menu:new")
    await main.cb_menu_new(cb_new, state)
    assert await state.get_state() == ScheduleFlow.waiting_schedule.state
    assert "Отправь график одним сообщением" in cb_new.last_edit["text"]
    assert cb_new.last_edit["reply_markup"] is not None

    text = f"Сегодня до 22:00\nПричина: школа\n\n{fmt(tomorrow)} до 23:00"
    msg = FakeMessage(text=text, user=user)
    await main.state_waiting_schedule(msg, state)
    assert await state.get_state() == ScheduleFlow.waiting_confirm.state
    confirm_text = msg.last_text
    assert "<b>Проверь свой график</b>" in confirm_text
    assert fmt(t) in confirm_text and "до 22:00" in confirm_text and "Причина: школа" in confirm_text
    assert fmt(tomorrow) in confirm_text and "до 23:00" in confirm_text
    markup = msg.last_markup
    assert buttons(markup)[:2] == ["Всё верно", "Исправить"]
    # До подтверждения график не активен.
    assert db.get_schedule(user.id) == []
    assert db.get_action_history(user_id=user.id) == []

    save_data = button_data(markup, "Всё верно")
    cb_save = FakeCallbackQuery(user, save_data)
    await main.cb_confirm_save(cb_save, state)
    assert await state.get_state() is None
    saved_text = cb_save.last_edit["text"]
    assert "График сохранён" in saved_text and "Дней: <b>2</b>" in saved_text
    assert fmt(t) in saved_text and fmt(tomorrow) in saved_text
    assert "Текущая информация" in buttons(cb_save.last_edit["reply_markup"])
    assert "Продлить график" in buttons(cb_save.last_edit["reply_markup"])
    rows = db.get_schedule(user.id)
    assert [(r["schedule_date"], r["until_time"], r["reason"]) for r in rows] == [
        (t.isoformat(), "22:00", "школа"),
        (tomorrow.isoformat(), "23:00", None),
    ]
    assert offline_membership == [user.id]
    acts = db.get_action_history(user_id=user.id)
    assert [a["action"] for a in acts] == ["schedule_add"]

    # Повторное нажатие «Всё верно» (в т.ч. двойной клик) не создаёт дубль.
    cb_again = FakeCallbackQuery(user, save_data)
    await main.cb_confirm_save(cb_again, state)
    assert cb_again.answers[-1]["show_alert"] is True
    assert "неактивна" in cb_again.answers[-1]["text"]
    assert cb_again.last_edit is None
    assert len(db.get_schedule(user.id)) == 2
    assert len(db.get_action_history(user_id=user.id)) == 1

    # Повторная отправка того же графика — дружелюбный отказ, без записи в историю действий.
    cb_new2 = FakeCallbackQuery(user, "menu:new")
    await main.cb_menu_new(cb_new2, state)
    msg2 = FakeMessage(text=text, user=user)
    await main.state_waiting_schedule(msg2, state)
    assert "заменит текущий" in msg2.last_text
    cb_dup = FakeCallbackQuery(user, button_data(msg2.last_markup, "Всё верно"))
    await main.cb_confirm_save(cb_dup, state)
    assert "Такой график уже сохранён" in cb_dup.last_edit["text"]
    assert len(db.get_schedule(user.id)) == 2
    assert [a["action"] for a in db.get_action_history(user_id=user.id)] == ["schedule_add"]
    assert len(db.get_schedule_history(user_id=user.id)) == 2


async def test_schedule_edit_button_and_old_nonce_inactive(use_db, fsm):
    db = use_db
    user = FakeUser(202, "editor", "Редактор")
    state = fsm(user.id)
    tomorrow = today() + timedelta(days=1)
    day_after = today() + timedelta(days=2)

    cb_new = FakeCallbackQuery(user, "menu:new")
    await main.cb_menu_new(cb_new, state)
    msg = FakeMessage(text="Завтра до 21:00", user=user)
    await main.state_waiting_schedule(msg, state)
    save_data = button_data(msg.last_markup, "Всё верно")
    edit_data = button_data(msg.last_markup, "Исправить")

    cb_edit = FakeCallbackQuery(user, edit_data)
    await main.cb_confirm_edit(cb_edit, state)
    assert await state.get_state() == ScheduleFlow.waiting_schedule.state
    assert "исправь график" in cb_edit.last_edit["text"]

    # Старая кнопка сохранения больше не работает.
    cb_old = FakeCallbackQuery(user, save_data)
    await main.cb_confirm_save(cb_old, state)
    assert cb_old.answers[-1]["show_alert"] is True
    assert db.get_schedule(user.id) == []

    # Отправляем исправленный график.
    msg2 = FakeMessage(text="Послезавтра до 20:00\nПричина: гости", user=user)
    await main.state_waiting_schedule(msg2, state)
    assert fmt(day_after) in msg2.last_text and "Причина: гости" in msg2.last_text
    assert "заменит текущий" not in msg2.last_text  # сохранённого графика ещё нет
    cb_save2 = FakeCallbackQuery(user, button_data(msg2.last_markup, "Всё верно"))
    await main.cb_confirm_save(cb_save2, state)
    rows = db.get_schedule(user.id)
    assert [(r["schedule_date"], r["until_time"], r["reason"]) for r in rows] == [
        (day_after.isoformat(), "20:00", "гости")
    ]
    assert await state.get_state() is None


async def test_schedule_confirm_rejects_past_date_after_midnight(use_db, fsm, monkeypatch):
    db = use_db
    user = FakeUser(203, "midnight", "Полуночник")
    state = fsm(user.id)
    cb_new = FakeCallbackQuery(user, "menu:new")
    await main.cb_menu_new(cb_new, state)
    msg = FakeMessage(text="Сегодня до 22:00", user=user)
    await main.state_waiting_schedule(msg, state)
    save_data = button_data(msg.last_markup, "Всё верно")

    # Наступил следующий день — «сегодня» из подтверждения уже в прошлом.
    real_today_msk = main.today_msk
    next_day = real_today_msk() + timedelta(days=1)
    monkeypatch.setattr(main, "today_msk", lambda: next_day)
    cb_save = FakeCallbackQuery(user, save_data)
    await main.cb_confirm_save(cb_save, state)
    assert cb_save.answers[-1]["show_alert"] is True
    assert "уже прошла" in cb_save.answers[-1]["text"]
    assert "Дата в графике уже прошла" in cb_save.last_edit["text"]
    assert await state.get_state() == ScheduleFlow.waiting_schedule.state
    assert db.get_schedule(user.id) == []


async def test_schedule_parse_error_keeps_state_and_shows_friendly_error(use_db, fsm):
    db = use_db
    user = FakeUser(204)
    state = fsm(user.id)
    await state.set_state(ScheduleFlow.waiting_schedule)
    msg = FakeMessage(text="Сегодня до 25:00", user=user)
    await main.state_waiting_schedule(msg, state)
    assert "Не удалось распознать график" in msg.last_text
    assert "Неправильное время" in msg.last_text
    assert await state.get_state() == ScheduleFlow.waiting_schedule.state
    assert db.get_schedule(user.id) == []

    # Неизвестная команда в состоянии не ломает сценарий.
    msg_cmd = FakeMessage(text="/unknown", user=user)
    await main.state_waiting_schedule(msg_cmd, state)
    assert "Неизвестная команда" in msg_cmd.last_text
    assert await state.get_state() == ScheduleFlow.waiting_schedule.state


async def test_schedule_save_failure_restores_nonce(use_db, fsm, monkeypatch, offline_membership):
    db = use_db
    user = FakeUser(205)
    state = fsm(user.id)
    cb_new = FakeCallbackQuery(user, "menu:new")
    await main.cb_menu_new(cb_new, state)
    msg = FakeMessage(text="Сегодня до 22:00", user=user)
    await main.state_waiting_schedule(msg, state)
    save_data = button_data(msg.last_markup, "Всё верно")

    real_replace = db.replace_schedule
    fail = {"flag": True}

    def flaky_replace(*args, **kwargs):
        if fail["flag"]:
            fail["flag"] = False
            raise RuntimeError("database is locked")
        return real_replace(*args, **kwargs)

    monkeypatch.setattr(db, "replace_schedule", flaky_replace)
    cb_save = FakeCallbackQuery(user, save_data)
    await main.cb_confirm_save(cb_save, state)
    assert "Не удалось сохранить график" in cb_save.last_edit["text"]
    assert await state.get_state() == ScheduleFlow.waiting_confirm.state
    data = await state.get_data()
    assert data["pending_nonce"] == save_data.rsplit(":", 1)[-1]
    assert db.get_schedule(user.id) == []

    # Повторное нажатие той же кнопки после устранения сбоя сохраняет график.
    cb_retry = FakeCallbackQuery(user, save_data)
    await main.cb_confirm_save(cb_retry, state)
    assert "График сохранён" in cb_retry.last_edit["text"]
    assert len(db.get_schedule(user.id)) == 1


# ---------------------------------------------------------------------------
# Текущая информация
# ---------------------------------------------------------------------------


async def test_info_no_schedule_active_expired_and_cancel(use_db, fsm):
    db = use_db
    user = FakeUser(301, "infouser", "Инфо")
    state = fsm(user.id)
    t = today()
    tomorrow = t + timedelta(days=1)

    cb = FakeCallbackQuery(user, "menu:info")
    await main.cb_menu_info(cb, state)
    text = cb.last_edit["text"]
    assert "Инфо" in text and f"<code>{user.id}</code>" in text
    assert "Discord:</b> не указан" in text
    assert "нет сохранённого графика" in text
    assert "Отправить график" in buttons(cb.last_edit["reply_markup"])
    assert "Указать Discord-ник" in buttons(cb.last_edit["reply_markup"])

    db.replace_schedule(
        user.id,
        [
            ParsedScheduleEntry(t, "22:00", "школа"),
            ParsedScheduleEntry(tomorrow, "23:30", "работа"),
        ],
        now=dt_days(0, 0, 5),
    )
    cb2 = FakeCallbackQuery(user, "menu:info")
    await main.cb_menu_info(cb2, state)
    text2 = cb2.last_edit["text"]
    assert "Статус:</b> действует" in text2
    assert f"Дата окончания:</b> {fmt(tomorrow)} (23:59 МСК)" in text2
    assert fmt(t) in text2 and "до 22:00" in text2 and "Причина: школа" in text2
    assert "до 23:30" in text2 and "Причина: работа" in text2
    labels2 = buttons(cb2.last_edit["reply_markup"])
    assert "Продлить график" in labels2 and "Отправить новый" in labels2

    # Истёкший график: статус и предложение отправить новый.
    db.replace_schedule(
        user.id,
        [
            ParsedScheduleEntry(t - timedelta(days=2), "22:00", "школа"),
            ParsedScheduleEntry(t - timedelta(days=1), "23:00", None),
        ],
        now=dt_days(-4, 10, 0),
    )
    cb3 = FakeCallbackQuery(user, "menu:info")
    await main.cb_menu_info(cb3, state)
    text3 = cb3.last_edit["text"]
    assert "Статус:</b> срок истёк" in text3
    assert "График истёк" in text3 and "Отправить новый график" in text3
    labels3 = buttons(cb3.last_edit["reply_markup"])
    assert "Отправить новый график" in labels3 and "Продлить график" not in labels3

    # Кнопка «В меню» / отмена.
    await state.set_state(ScheduleFlow.waiting_schedule)
    cb_cancel = FakeCallbackQuery(user, "schedule:cancel")
    await main.cb_schedule_cancel(cb_cancel, state)
    assert await state.get_state() is None
    assert "Действие отменено" in cb_cancel.last_edit["text"]
    assert "Личный кабинет графика" in cb_cancel.last_edit["text"]
    assert buttons(cb_cancel.last_edit["reply_markup"]) == [
        "Отправить график", "Текущая информация", "Продлить график", "Инструкция"
    ]


# ---------------------------------------------------------------------------
# Продление графика
# ---------------------------------------------------------------------------


async def test_extend_no_schedule_and_expired(use_db, fsm):
    db = use_db
    user = FakeUser(401, "ext", "Продлевающий")
    state = fsm(user.id)
    t = today()

    cb = FakeCallbackQuery(user, "menu:extend")
    await main.cb_menu_extend(cb, state)
    assert "нет сохранённого графика" in cb.last_edit["text"]
    assert buttons(cb.last_edit["reply_markup"]) == ["Отправить график", "В меню"]

    db.replace_schedule(
        user.id,
        [ParsedScheduleEntry(t - timedelta(days=2), "22:00", "школа"), ParsedScheduleEntry(t - timedelta(days=1), "23:00", "работа")],
        now=dt_days(-3, 10, 0),
    )
    before = [dict(r) for r in db.get_schedule(user.id)]
    cb2 = FakeCallbackQuery(user, "menu:extend")
    await main.cb_menu_extend(cb2, state)
    text = cb2.last_edit["text"]
    assert "уже истёк" in text and "Продлить старый график нельзя" in text
    assert fmt(t - timedelta(days=1)) in text
    assert buttons(cb2.last_edit["reply_markup"]) == ["Отправить новый график", "В меню"]
    assert [dict(r) for r in db.get_schedule(user.id)] == before
    assert cb2.answers[-1]["show_alert"] is False


async def test_extend_buttons_reuse_last_day_and_nonce_protection(use_db, fsm):
    db = use_db
    user = FakeUser(402, "ext2", "Продлевающий2")
    state = fsm(user.id)
    t = today()
    tomorrow = t + timedelta(days=1)
    db.sync_profile(user.id, user.username, user.first_name, None)
    db.replace_schedule(
        user.id,
        [
            ParsedScheduleEntry(t, "22:00", "школа"),
            ParsedScheduleEntry(tomorrow, "23:00", "работа"),
        ],
        now=dt_days(0, 0, 5),
    )

    cb = FakeCallbackQuery(user, "menu:extend")
    await main.cb_menu_extend(cb, state)
    text = cb.last_edit["text"]
    assert "Продление графика" in text
    assert f"Последний день: <b>{fmt(tomorrow)}</b> (23:59 МСК)" in text
    assert "Время: до <b>23:00</b>" in text and "Причина: работа" in text
    markup = cb.last_edit["reply_markup"]
    assert buttons(markup)[:3] == ["+1 день", "+3 дня", "+7 дней"]
    assert "Другое количество" in buttons(markup)
    apply3 = button_data(markup, "+3 дня")
    assert apply3.startswith("extend:apply:") and apply3.endswith(":3")

    cb_apply = FakeCallbackQuery(user, apply3)
    await main.cb_extend_apply(cb_apply, state)
    rows = db.get_schedule(user.id)
    assert [(r["schedule_date"], r["until_time"], r["reason"]) for r in rows] == [
        (t.isoformat(), "22:00", "школа"),
        (tomorrow.isoformat(), "23:00", "работа"),
        ((tomorrow + timedelta(days=1)).isoformat(), "23:00", "работа"),
        ((tomorrow + timedelta(days=2)).isoformat(), "23:00", "работа"),
        ((tomorrow + timedelta(days=3)).isoformat(), "23:00", "работа"),
    ]
    text2 = cb_apply.last_edit["text"]
    assert "График продлён на 3 дня" in text2
    assert f"Новая дата окончания: <b>{fmt(tomorrow + timedelta(days=3))}</b>" in text2
    # Панель продления обновилась с новой nonce; старая кнопка больше не активна.
    new_markup = cb_apply.last_edit["reply_markup"]
    labels = buttons(new_markup)
    assert any("+5 дней (как сейчас)" in b for b in labels)
    assert apply3 not in [b.callback_data for row in new_markup.inline_keyboard for b in row]

    cb_double = FakeCallbackQuery(user, apply3)
    await main.cb_extend_apply(cb_double, state)
    assert cb_double.answers[-1]["show_alert"] is True
    assert "неактивна" in cb_double.answers[-1]["text"]
    assert len(db.get_schedule(user.id)) == 5
    assert len([a for a in db.get_action_history(user_id=user.id) if a["action"] == "schedule_extend"]) == 1

    # Кнопка «как сейчас» (+5 дней) продлевает на исходную длину периода (5 дней).
    apply_span = button_data(new_markup, "+5 дней (как сейчас)")
    cb_span = FakeCallbackQuery(user, apply_span)
    await main.cb_extend_apply(cb_span, state)
    rows2 = db.get_schedule(user.id)
    assert len(rows2) == 10
    assert rows2[-1]["schedule_date"] == (tomorrow + timedelta(days=8)).isoformat()
    assert rows2[-1]["until_time"] == "23:00" and rows2[-1]["reason"] == "работа"


async def test_extend_custom_days_flow(use_db, fsm):
    db = use_db
    user = FakeUser(403, "custom", "Кастомный")
    state = fsm(user.id)
    t = today()
    tomorrow = t + timedelta(days=1)
    db.sync_profile(user.id, user.username, user.first_name, None)
    db.replace_schedule(
        user.id,
        [ParsedScheduleEntry(tomorrow, "21:15", "учёба")],
        now=dt_days(0, 0, 5),
    )
    cb = FakeCallbackQuery(user, "menu:extend")
    await main.cb_menu_extend(cb, state)
    custom_data = button_data(cb.last_edit["reply_markup"], "Другое количество")
    cb_custom = FakeCallbackQuery(user, custom_data)
    await main.cb_extend_custom(cb_custom, state)
    assert await state.get_state() == ScheduleFlow.waiting_extend_days.state
    assert "на своё количество дней" in cb_custom.last_edit["text"]

    for bad, expected in (("abc", "Напиши целое число дней"), ("0", "от 1 до 365"), ("500", "от 1 до 365")):
        msg_bad = FakeMessage(text=bad, user=user)
        await main.state_waiting_extend_days(msg_bad, state)
        assert expected in msg_bad.last_text
        assert await state.get_state() == ScheduleFlow.waiting_extend_days.state
        assert len(db.get_schedule(user.id)) == 1

    msg_ok = FakeMessage(text="2 дня", user=user)
    await main.state_waiting_extend_days(msg_ok, state)
    assert await state.get_state() is None
    assert "График продлён на 2 дня" in msg_ok.last_text
    rows = db.get_schedule(user.id)
    assert [(r["schedule_date"], r["until_time"], r["reason"]) for r in rows] == [
        (tomorrow.isoformat(), "21:15", "учёба"),
        ((tomorrow + timedelta(days=1)).isoformat(), "21:15", "учёба"),
        ((tomorrow + timedelta(days=2)).isoformat(), "21:15", "учёба"),
    ]
    # После ручного продления панель/состояние сброшены: старый ввод не сработает.
    msg_extra = FakeMessage(text="2", user=user)
    await main.state_waiting_extend_days(msg_extra, state) if await state.get_state() == ScheduleFlow.waiting_extend_days.state else None
    assert len(db.get_schedule(user.id)) == 3

    # Просроченный график при ручном вводе количества дней.
    user2 = FakeUser(404)
    state2 = fsm(user2.id)
    db.replace_schedule(
        user2.id,
        [ParsedScheduleEntry(t - timedelta(days=1), "22:00", None)],
        now=dt_days(-2, 10, 0),
    )
    await state2.set_state(ScheduleFlow.waiting_extend_days)
    msg_exp = FakeMessage(text="3", user=user2)
    await main.state_waiting_extend_days(msg_exp, state2)
    assert await state2.get_state() is None
    assert "уже истёк" in msg_exp.last_text
    assert buttons(msg_exp.last_markup) == ["Отправить новый график", "В меню"]
    assert len(db.get_schedule(user2.id)) == 1


# ---------------------------------------------------------------------------
# Discord-ник
# ---------------------------------------------------------------------------


async def test_discord_nick_set_change_and_info(use_db, fsm):
    db = use_db
    user = FakeUser(501, "discorder", "Дискордер")
    state = fsm(user.id)

    cb = FakeCallbackQuery(user, "menu:discord")
    await main.cb_menu_discord(cb, state)
    assert await state.get_state() == ScheduleFlow.waiting_discord.state
    assert "Discord-ник" in cb.last_edit["text"]
    assert "нужно указать один раз вручную" in cb.last_edit["text"]
    assert buttons(cb.last_edit["reply_markup"]) == ["Отмена"]

    # Некорректный ник — понятная ошибка, состояние сохраняется.
    msg_bad = FakeMessage(text="a" * 65, user=user)
    await main.state_waiting_discord(msg_bad, state)
    assert "Не удалось сохранить ник" in msg_bad.last_text
    assert await state.get_state() == ScheduleFlow.waiting_discord.state
    assert db.get_member(user.id)["discord_nickname"] is None

    # Корректный ник сохраняется, показывается текущая информация.
    msg_ok = FakeMessage(text="  @My_Nick#1  ", user=user)
    await main.state_waiting_discord(msg_ok, state)
    assert await state.get_state() is None
    assert "Discord:</b> My_Nick#1" in msg_ok.last_text
    assert "Изменить Discord-ник" in buttons(msg_ok.last_markup)
    row = db.get_member(user.id)
    assert row["discord_nickname"] == "My_Nick#1"
    # Пользователь только в ЛС — активным участником основной группы не становится.
    assert row["active"] == 0
    assert [a["action"] for a in db.get_action_history(user_id=user.id)] == ["discord_set"]

    # Повторное открытие показывает текущий ник; можно изменить.
    cb2 = FakeCallbackQuery(user, "menu:discord")
    await main.cb_menu_discord(cb2, state)
    assert "Сейчас указан: <b>My_Nick#1</b>" in cb2.last_edit["text"]
    msg_change = FakeMessage(text="NewNick_2", user=user)
    await main.state_waiting_discord(msg_change, state)
    assert "Discord:</b> NewNick_2" in msg_change.last_text
    assert db.get_member(user.id)["discord_nickname"] == "NewNick_2"
    hist = [a for a in db.get_action_history(user_id=user.id) if a["action"] == "discord_set"]
    assert len(hist) == 2
    assert "было: My_Nick#1" in hist[0]["details"]


# ---------------------------------------------------------------------------
# Текст в ЛС вне состояния и /cancel
# ---------------------------------------------------------------------------


async def test_private_text_outside_state_and_inside_confirm(use_db, fsm):
    db = use_db
    user = FakeUser(601, "freetext", "Свободный")
    state = fsm(user.id)

    msg_hello = FakeMessage(text="Привет", user=user)
    await main.on_private_text(msg_hello, state)
    assert "Не понял сообщение" in msg_hello.last_text
    assert buttons(msg_hello.last_markup) == [
        "Отправить график", "Текущая информация", "Продлить график", "Инструкция"
    ]
    assert await state.get_state() is None

    # Текст, похожий на график, вне состояния тоже приводит к подтверждению.
    msg_sched = FakeMessage(text="Сегодня до 22:00", user=user)
    await main.on_private_text(msg_sched, state)
    assert await state.get_state() == ScheduleFlow.waiting_confirm.state
    assert "<b>Проверь свой график</b>" in msg_sched.last_text
    nonce1 = (await state.get_data())["pending_nonce"]

    # В waiting_confirm обычный текст не теряет подтверждение.
    msg_other = FakeMessage(text="ну не знаю", user=user)
    await main.on_private_text(msg_other, state)
    assert "Нажми «Всё верно»" in msg_other.last_text
    assert "Всё верно" in buttons(msg_other.last_markup)
    assert await state.get_state() == ScheduleFlow.waiting_confirm.state
    assert db.get_schedule(user.id) == []

    # А похожий на график — заменяет ожидающее подтверждение.
    tomorrow = today() + timedelta(days=1)
    msg_new = FakeMessage(text="Завтра до 21:00\nПричина: работа", user=user)
    await main.on_private_text(msg_new, state)
    assert "<b>Проверь свой график</b>" in msg_new.last_text
    assert fmt(tomorrow) in msg_new.last_text
    data = await state.get_data()
    assert data["pending_nonce"] != nonce1
    assert len(data["pending_entries"]) == 1
    assert data["pending_entries"][0]["schedule_date"] == tomorrow.isoformat()

    # /cancel сбрасывает состояние и возвращает меню.
    msg_cancel = FakeMessage(text="/cancel", user=user)
    await main.cmd_cancel(msg_cancel, state)
    assert await state.get_state() is None
    assert "Действие отменено" in msg_cancel.last_text
    assert len(buttons(msg_cancel.last_markup)) == 4

    # Неизвестная команда вне состояния.
    msg_cmd = FakeMessage(text="/whatever", user=user)
    await main.on_private_text(msg_cmd, state)
    assert "Неизвестная команда" in msg_cmd.last_text and "/start" in msg_cmd.last_text

    # Нетекст в ЛС (стикер и т.п.).
    msg_other_type = FakeMessage(text=None, user=user)
    await main.on_private_other(msg_other_type, state)
    assert "Я понимаю только текст" in msg_other_type.last_text


# ---------------------------------------------------------------------------
# Участники, chat_member, голосования
# ---------------------------------------------------------------------------


async def test_group_message_registers_member_once(use_db):
    db = use_db
    user = FakeUser(701, "Group_User", "Групповой", "Фамилия")
    msg = FakeMessage(text="всем привет", user=user, chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP))
    await main.on_group_message(msg)
    row = db.get_member(701)
    assert row is not None and row["active"] == 1
    assert row["username"] == "group_user" and row["first_name"] == "Групповой" and row["last_name"] == "Фамилия"
    await main.on_group_message(msg)
    assert db.conn.execute("SELECT COUNT(*) FROM members WHERE user_id=701").fetchone()[0] == 1
    assert [a["action"] for a in db.get_action_history(user_id=701)] == ["member_join"]


async def test_group_message_does_not_reactivate_left_member_from_stale_update(use_db, monkeypatch):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    user = FakeUser(705, "left_user", "Ушедший")
    db.register_telegram_user(705, user.username, user.first_name, user.last_name)
    db.deactivate_member(705, source="chat_member", action="member_leave")
    fake.chat_members[(CHAT_ID, 705)] = SimpleNamespace(status=ChatMemberStatus.LEFT)
    msg = FakeMessage(text="старое сообщение", user=user, chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP))

    await main.on_group_message(msg)
    assert db.get_member(705)["active"] == 0

    # Временная ошибка Telegram тоже не должна реактивировать участника.
    fake.chat_members[(CHAT_ID, 705)] = RuntimeError("telegram timeout")
    await main.on_group_message(msg)
    assert db.get_member(705)["active"] == 0

    # Реальный возврат в группу подтверждается и снова делает участника активным.
    fake.chat_members[(CHAT_ID, 705)] = SimpleNamespace(status=ChatMemberStatus.MEMBER)
    await main.on_group_message(msg)
    assert db.get_member(705)["active"] == 1
    actions = [a["action"] for a in db.get_action_history(user_id=705, limit=10)]
    assert actions.count("member_return") == 1


async def test_poll_answer_from_left_member_records_vote_but_does_not_reactivate(
    use_db, monkeypatch
):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    user = FakeUser(802, "left_voter", "Ушедший из группы")
    db.register_telegram_user(802, user.username, user.first_name, user.last_name)
    db.deactivate_member(802, source="chat_member", action="member_leave")
    fake.chat_members[(CHAT_ID, 802)] = SimpleNamespace(status=ChatMemberStatus.LEFT)

    await main.on_poll_answer(
        SimpleNamespace(poll_id="poll-left", option_ids=[1], user=user)
    )
    assert db.get_member(802)["active"] == 0
    assert db.get_voter_ids("poll-left") == {802}

    fake.chat_members[(CHAT_ID, 802)] = SimpleNamespace(status=ChatMemberStatus.MEMBER)
    await main.on_poll_answer(
        SimpleNamespace(poll_id="poll-left", option_ids=[0], user=user)
    )
    assert db.get_member(802)["active"] == 1


async def test_chat_member_join_leave_return_and_ignore(use_db):
    db = use_db
    user = FakeUser(702, "member_user", "Участник")
    event_join = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT_ID),
        new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER, user=user),
        from_user=user,
    )
    await main.on_chat_member_update(event_join)
    row = db.get_member(702)
    assert row["active"] == 1
    original_id = row["id"]
    await main.on_chat_member_update(event_join)  # повторное событие
    assert db.get_member(702)["id"] == original_id
    assert [a["action"] for a in db.get_action_history(user_id=702)] == ["member_join"]

    event_leave = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT_ID),
        new_chat_member=SimpleNamespace(status=ChatMemberStatus.LEFT, user=user),
        from_user=user,
    )
    await main.on_chat_member_update(event_leave)
    assert db.get_member(702)["active"] == 0
    assert db.get_member(702)["id"] == original_id

    event_return = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT_ID),
        new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER, user=user),
        from_user=user,
    )
    await main.on_chat_member_update(event_return)
    assert db.get_member(702)["active"] == 1
    assert db.get_member(702)["id"] == original_id
    assert db.conn.execute("SELECT COUNT(*) FROM members WHERE user_id=702").fetchone()[0] == 1
    actions = [a["action"] for a in db.get_action_history(user_id=702, limit=10)]
    assert actions == ["member_return", "member_leave", "member_join"]

    # События из другого чата и по ботам игнорируются.
    other_chat = SimpleNamespace(
        chat=SimpleNamespace(id=-100999),
        new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER, user=FakeUser(703)),
        from_user=FakeUser(703),
    )
    await main.on_chat_member_update(other_chat)
    assert db.get_member(703) is None
    bot_event = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT_ID),
        new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER, user=FakeUser(704, is_bot=True)),
        from_user=FakeUser(704, is_bot=True),
    )
    await main.on_chat_member_update(bot_event)
    assert db.get_member(704) is None


async def test_poll_answer_registers_and_records_vote(use_db):
    db = use_db
    user = FakeUser(801, "voter", "Голосующий")
    answer = SimpleNamespace(poll_id="poll-abc", option_ids=[2], user=user)
    await main.on_poll_answer(answer)
    row = db.get_member(801)
    assert row["active"] == 1 and row["username"] == "voter"
    assert db.get_voter_ids("poll-abc") == {801}
    vote = db.conn.execute("SELECT * FROM poll_votes WHERE poll_id='poll-abc' AND user_id=801").fetchone()
    assert vote["option_ids"] == "[2]" and vote["first_name"] == "Голосующий"

    # Отмена голоса удаляет запись, но участник остаётся активным.
    await main.on_poll_answer(SimpleNamespace(poll_id="poll-abc", option_ids=[], user=user))
    assert db.get_voter_ids("poll-abc") == set()
    assert db.get_member(801)["active"] == 1


# ---------------------------------------------------------------------------
# /schedule_report
# ---------------------------------------------------------------------------


def _setup_report_data(db):
    t = today()
    tomorrow = t + timedelta(days=1)
    now = dt_days(0, 0, 5)

    db.register_telegram_user(8101, "alina", "Алина", None)
    db.replace_schedule(
        8101,
        [
            ParsedScheduleEntry(t, "22:00", "школа"),
            ParsedScheduleEntry(tomorrow, "21:00", "работа"),
        ],
        now=now,
    )
    db.register_telegram_user(8102, "bogdan", "Богдан", None)
    db.replace_schedule(8102, [ParsedScheduleEntry(t, "23:00", None)], now=now)
    db.register_telegram_user(8103, "vor", "Вор", None)
    db.replace_schedule(8103, [ParsedScheduleEntry(t, "20:00", None)], now=now)
    db.exclude_target(user_id=8103, username="vor")
    db.register_telegram_user(8104, "left", "Ушедший", None)
    db.replace_schedule(8104, [ParsedScheduleEntry(t, "19:00", None)], now=now)
    db.deactivate_member(8104, source="chat_member", action="member_leave")
    db.register_telegram_user(8105, "nosched", "Безграфиковый", None)
    db.register_telegram_user(8106, "zavtr", "Завтрашний", None)
    db.replace_schedule(8106, [ParsedScheduleEntry(tomorrow, "18:00", None)], now=now)
    return t, tomorrow


def _admin_msg(user_id=900, chat_id=CHAT_ID, args=""):
    return FakeMessage(
        text="/schedule_report",
        user=FakeUser(user_id, "admin", "Админ"),
        chat=FakeChat(chat_id, ChatType.SUPERGROUP),
    ), SimpleNamespace(args=args)


async def test_schedule_report_command_dates_and_rule(use_db, monkeypatch):
    db = use_db
    t, tomorrow = _setup_report_data(db)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    admin_calls = []

    async def fake_is_admin(uid, chat_id):
        admin_calls.append((uid, chat_id))
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    # Сегодня (без аргумента).
    msg, cmd = _admin_msg(args="")
    await main.cmd_schedule_report(msg, cmd)
    reports = fake.sent_messages(REPORT_CHAT_ID)
    assert len(reports) == 1
    report = reports[0]["text"]
    assert f"На {fmt(t)} (МСК)" in report
    participants_part = report.split("Без графика", 1)[0]
    no_schedule_part = report.split("Без графика", 1)[1].split("Опрос на", 1)[0]
    assert "Алина" in participants_part and "до 22:00" in participants_part and "причина: школа" in participants_part
    assert "Богдан" in participants_part and "до 23:00" in participants_part
    assert "Вор" not in report and "Ушедший" not in report
    # Активные участники без графика на дату попадают в отдельный блок «Без графика»,
    # но не в список участников с графиком.
    assert "Безграфиковый" not in participants_part and "Завтрашний" not in participants_part
    assert "Безграфиковый (@nosched)" in no_schedule_part
    assert "Завтрашний (@zavtr)" in no_schedule_part
    assert "отправлен в отчётную группу" in msg.last_text
    # Отчёт ушёл только в отчётную группу, не в основную.
    assert fake.sent_messages(CHAT_ID) == []
    assert admin_calls == [(900, CHAT_ID)]
    # Админ основной группы активирован (activity admin_only).
    assert db.get_member(900)["active"] == 1

    # «завтра».
    msg2, cmd2 = _admin_msg(args="завтра")
    await main.cmd_schedule_report(msg2, cmd2)
    reports2 = fake.sent_messages(REPORT_CHAT_ID)
    assert len(reports2) == 2
    report2 = reports2[1]["text"]
    assert f"На {fmt(tomorrow)} (МСК)" in report2
    participants_part2 = report2.split("Без графика", 1)[0]
    no_schedule_part2 = report2.split("Без графика", 1)[1].split("Опрос на", 1)[0]
    assert "Алина" in participants_part2 and "до 21:00" in participants_part2 and "Завтрашний" in participants_part2
    assert "Богдан" not in participants_part2 and "Вор" not in participants_part2
    assert "Богдан (@bogdan)" in no_schedule_part2
    assert "Безграфиковый (@nosched)" in no_schedule_part2

    # Конкретная дата.
    msg3, cmd3 = _admin_msg(args=fmt(tomorrow))
    await main.cmd_schedule_report(msg3, cmd3)
    report3 = fake.sent_messages(REPORT_CHAT_ID)[2]["text"]
    assert f"На {fmt(tomorrow)} (МСК)" in report3 and "Алина" in report3

    # Пустая дата.
    msg4, cmd4 = _admin_msg(args=fmt(t - timedelta(days=1)))
    await main.cmd_schedule_report(msg4, cmd4)
    report4 = fake.sent_messages(REPORT_CHAT_ID)[3]["text"]
    assert "Нет участников с графиком на эту дату" in report4

    # Некорректная дата — понятная ошибка, отчёт не отправляется.
    msg5, cmd5 = _admin_msg(args="вчера")
    await main.cmd_schedule_report(msg5, cmd5)
    assert "Не удалось понять дату" in msg5.last_text and "/schedule_report" in msg5.last_text
    assert len(fake.sent_messages(REPORT_CHAT_ID)) == 4


async def test_schedule_report_in_report_group_and_permissions(use_db, monkeypatch):
    db = use_db
    t, _ = _setup_report_data(db)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    checked = []

    async def fake_is_admin(uid, chat_id):
        checked.append((uid, chat_id))
        if chat_id == REPORT_CHAT_ID:
            return uid == 950
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    # Админ отчётной группы вызывает команду в отчётной группе:
    # отчёт отправляется сразу в REPORT_CHAT_ID, без лишнего подтверждения.
    msg, cmd = _admin_msg(user_id=950, chat_id=REPORT_CHAT_ID, args="")
    await main.cmd_schedule_report(msg, cmd)
    assert checked == [(950, REPORT_CHAT_ID)]
    assert len(fake.sent_messages(REPORT_CHAT_ID)) == 1
    assert "Алина" in fake.sent_messages(REPORT_CHAT_ID)[0]["text"]
    assert msg.sent == []
    # Админ отчётной группы не становится активным участником основной группы.
    assert db.get_member(950)["active"] == 0

    # Не-админ отчётной группы не может запустить отчёт.
    msg2, cmd2 = _admin_msg(user_id=951, chat_id=REPORT_CHAT_ID, args="")
    await main.cmd_schedule_report(msg2, cmd2)
    assert "только администраторам" in msg2.last_text
    assert len(fake.sent_messages(REPORT_CHAT_ID)) == 1

    # Не-админ основной группы.
    msg3, cmd3 = _admin_msg(user_id=901, chat_id=CHAT_ID, args="")
    await main.cmd_schedule_report(msg3, cmd3)
    assert "только администраторам" in msg3.last_text
    assert len(fake.sent_messages(REPORT_CHAT_ID)) == 1

    # В личном чате команда недоступна.
    private_msg = FakeMessage(
        text="/schedule_report",
        user=FakeUser(900, "admin", "Админ"),
        chat=FakeChat(900, ChatType.PRIVATE),
    )
    await main.cmd_schedule_report(private_msg, SimpleNamespace(args=""))
    assert "только в основной или отчётной группе" in private_msg.last_text
    assert len(fake.sent_messages(REPORT_CHAT_ID)) == 1


async def test_schedule_report_send_errors_are_friendly(use_db, monkeypatch):
    db = use_db
    _setup_report_data(db)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return True

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    fake.plan(REPORT_CHAT_ID, TelegramForbiddenError(method=None, message="Forbidden: bot is not a member"))
    msg, cmd = _admin_msg(args="")
    await main.cmd_schedule_report(msg, cmd)
    assert "нет доступа к ней" in msg.last_text and "REPORT_CHAT_ID" in msg.last_text

    fake.plan(REPORT_CHAT_ID, TelegramBadRequest(method=None, message="Bad Request: chat not found"))
    msg2, cmd2 = _admin_msg(args="")
    await main.cmd_schedule_report(msg2, cmd2)
    assert "чат не найден или бот удалён" in msg2.last_text
    assert str(REPORT_CHAT_ID) in msg2.last_text

    fake.plan(REPORT_CHAT_ID, TelegramAPIError(method=None, message="Internal Server Error"))
    msg3, cmd3 = _admin_msg(args="")
    await main.cmd_schedule_report(msg3, cmd3)
    assert "Telegram временно недоступен" in msg3.last_text


# ---------------------------------------------------------------------------
# /history
# ---------------------------------------------------------------------------


async def test_history_command_filters_and_admin_only(use_db, monkeypatch):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    db.register_telegram_user(8201, "historyuser", "Истори", None)
    db.replace_schedule(8201, [ParsedScheduleEntry(today(), "22:00", None)], now=dt_days(0, 0, 5))
    db.extend_schedule(8201, 1, now=dt_days(0, 0, 6))
    db.exclude_target(user_id=8201, username="historyuser", actor={"id": 900, "first_name": "Админ"})
    db.register_telegram_user(8202, "otheruser", "Другой", None)

    msg, cmd = _admin_msg(args="@HistoryUser")
    await main.cmd_history(msg, cmd)
    text = msg.last_text
    assert "История действий" in text
    assert "Добавил(а) график" in text and "Продлил(а) график" in text and "Исключён(а) из учёта" in text
    assert "администратор: Админ" in text
    # События 8202 не попадают в фильтр по 8201.
    assert "Другой" not in text and "otheruser" not in text and "8202" not in text
    assert "Истори" in text and "historyuser" in text

    # Фильтр по ID и лимит.
    msg2, cmd2 = _admin_msg(args="8201 1")
    await main.cmd_history(msg2, cmd2)
    text2 = msg2.last_text
    assert text2.count("•") == 1
    assert "Исключён(а) из учёта" in text2

    # Общий лимит.
    msg3, cmd3 = _admin_msg(args="2")
    await main.cmd_history(msg3, cmd3)
    assert msg3.last_text.count("•") == 2

    # Неизвестный username — пустая история без ошибки.
    msg4, cmd4 = _admin_msg(args="@nobody_here")
    await main.cmd_history(msg4, cmd4)
    assert "История действий пока пуста" in msg4.last_text

    # Некорректные аргументы.
    msg5, cmd5 = _admin_msg(args="abc")
    await main.cmd_history(msg5, cmd5)
    assert "Использование" in msg5.last_text and "/history" in msg5.last_text

    # Не-админ не видит историю.
    msg6, cmd6 = _admin_msg(user_id=901, args="")
    await main.cmd_history(msg6, cmd6)
    assert "только администраторам" in msg6.last_text
    assert "История действий" not in msg6.last_text


# ---------------------------------------------------------------------------
# /exclude, /include, /excluded (включая отчётную группу)
# ---------------------------------------------------------------------------


async def test_exclude_include_excluded_commands(use_db, monkeypatch):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    msg, cmd = _admin_msg(args="@Target_User")
    await main.cmd_exclude(msg, cmd)
    assert "добавлен(а) в исключения" in msg.last_text
    assert "Упоминания и отчёты" in msg.last_text
    assert db.is_excluded(username="target_user") is True

    msg_dup, cmd_dup = _admin_msg(args="@target_user")
    await main.cmd_exclude(msg_dup, cmd_dup)
    assert "уже находится в списке исключений" in msg_dup.last_text

    msg_list, _ = _admin_msg()
    await main.cmd_excluded(msg_list)
    assert "Исключения:" in msg_list.last_text and "@target_user" in msg_list.last_text

    msg_inc, cmd_inc = _admin_msg(args="@target_user")
    await main.cmd_include(msg_inc, cmd_inc)
    assert "убран(а) из исключений" in msg_inc.last_text
    assert db.is_excluded(username="target_user") is False

    msg_inc2, cmd_inc2 = _admin_msg(args="@target_user")
    await main.cmd_include(msg_inc2, cmd_inc2)
    assert "не найден(а) в списке исключений" in msg_inc2.last_text

    # Без аргументов и без reply — подсказка.
    msg_empty, cmd_empty = _admin_msg(args="")
    await main.cmd_exclude(msg_empty, cmd_empty)
    assert "Укажи @username" in msg_empty.last_text

    # Исключение ответом на сообщение участника: цель определяется по Telegram ID.
    replied_user = FakeUser(8300, "reply_victim", "Реплай", "Жертва")
    db.register_telegram_user(8300, "reply_victim", "Реплай", "Жертва")
    admin_msg = FakeMessage(
        text="/exclude",
        user=FakeUser(900, "admin", "Админ"),
        chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP),
        reply_to_message=SimpleNamespace(from_user=replied_user),
    )
    await main.cmd_exclude(admin_msg, SimpleNamespace(args=""))
    assert "добавлен(а) в исключения" in admin_msg.last_text
    assert db.is_excluded(8300, "reply_victim") is True
    row = db.conn.execute("SELECT * FROM exclusions WHERE user_id=8300").fetchone()
    assert row is not None and row["username"] == "reply_victim"

    msg_list2, _ = _admin_msg()
    await main.cmd_excluded(msg_list2)
    assert "Реплай Жертва" in msg_list2.last_text and "@reply_victim" in msg_list2.last_text
    assert "ID 8300" in msg_list2.last_text

    # Исключение по ID.
    msg_id, cmd_id = _admin_msg(args="8301")
    await main.cmd_exclude(msg_id, cmd_id)
    assert "ID 8301" in msg_id.last_text and db.is_excluded(8301) is True

    # Не-админ не может исключать.
    msg_na, cmd_na = _admin_msg(user_id=901, args="@someone")
    await main.cmd_exclude(msg_na, cmd_na)
    assert "только администраторам" in msg_na.last_text
    assert db.is_excluded(username="someone") is False


async def test_exclude_works_in_report_group(use_db, monkeypatch):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return uid == 950 and chat_id == REPORT_CHAT_ID

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    msg, cmd = _admin_msg(user_id=950, chat_id=REPORT_CHAT_ID, args="@report_group_target")
    await main.cmd_exclude(msg, cmd)
    assert "добавлен(а) в исключения" in msg.last_text
    assert db.is_excluded(username="report_group_target") is True
    # Админ отчётной группы не активируется в основной.
    assert db.get_member(950)["active"] == 0


# ---------------------------------------------------------------------------
# /delete_user — безвозвратное удаление всех данных, /cleanup — очистка
# ---------------------------------------------------------------------------


async def test_delete_user_command_hard_delete_and_permissions(use_db, monkeypatch):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    victim = FakeUser(8400, "delete_me", "Удаляемый", "Человек")
    db.register_telegram_user(victim.id, victim.username, victim.first_name, victim.last_name)
    db.replace_schedule(
        victim.id, [ParsedScheduleEntry(today(), "22:00", None)], now=dt_days(0, 0, 5)
    )
    db.exclude_target(user_id=victim.id, username=victim.username)
    db.record_vote("poll-del", victim.id, victim.username, victim.first_name, [0])
    db.log_action(
        user_id=victim.id,
        username=victim.username,
        first_name=victim.first_name,
        action="exclude",
        details="test",
    )
    db.register_telegram_user(8401, "keep_me", "Оставить", None)

    # Не-админ не может удалять.
    na_msg, na_cmd = _admin_msg(user_id=901, args="@delete_me")
    await main.cmd_delete_user(na_msg, na_cmd)
    assert "только администраторам" in na_msg.last_text
    assert db.get_member(victim.id) is not None

    # Без аргумента и без reply — подсказка.
    empty_msg, empty_cmd = _admin_msg(args="")
    await main.cmd_delete_user(empty_msg, empty_cmd)
    assert "Использование" in empty_msg.last_text and "/delete_user" in empty_msg.last_text

    # Удаление по @username.
    msg, cmd = _admin_msg(args="@Delete_Me")
    await main.cmd_delete_user(msg, cmd)
    text = msg.last_text
    assert "Удалено безвозвратно" in text
    assert "Удаляемый" in text and "@delete_me" in text and "ID 8400" in text
    assert "Запись участника: 1" in text
    assert "Графики: 1" in text
    assert "Голоса в опросах: 1" in text
    assert "Исключения: 1" in text
    assert db.get_member(victim.id) is None
    assert db.conn.execute(
        "SELECT COUNT(*) FROM schedules WHERE user_id=?", (victim.id,)
    ).fetchone()[0] == 0
    assert db.conn.execute(
        "SELECT COUNT(*) FROM poll_votes WHERE user_id=?", (victim.id,)
    ).fetchone()[0] == 0
    assert db.conn.execute(
        "SELECT COUNT(*) FROM exclusions WHERE user_id=?", (victim.id,)
    ).fetchone()[0] == 0
    assert db.conn.execute(
        "SELECT COUNT(*) FROM excluded WHERE username='delete_me'"
    ).fetchone()[0] == 0
    assert db.conn.execute(
        "SELECT COUNT(*) FROM action_history WHERE user_id=?", (victim.id,)
    ).fetchone()[0] == 0
    assert db.get_member(8401) is not None

    # Повторно — уже не найден.
    msg_again, cmd_again = _admin_msg(args="8400")
    await main.cmd_delete_user(msg_again, cmd_again)
    assert "не найден(а)" in msg_again.last_text

    # Ответом на сообщение: удаляется по Telegram ID.
    replied = FakeUser(8402, "reply_delete", "Ответный")
    db.register_telegram_user(replied.id, replied.username, replied.first_name)
    reply_msg = FakeMessage(
        text="/delete_user",
        user=FakeUser(900, "admin", "Админ"),
        chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP),
        reply_to_message=SimpleNamespace(from_user=replied),
    )
    await main.cmd_delete_user(reply_msg, SimpleNamespace(args=""))
    assert "Удалено безвозвратно" in reply_msg.last_text
    assert "@reply_delete" in reply_msg.last_text and "ID 8402" in reply_msg.last_text
    assert db.get_member(replied.id) is None

    # /forget по-прежнему мягкий: запись остаётся, active=0.
    assert db.forget_member("@keep_me") is True
    assert db.get_member(8401) is not None and db.get_member(8401)["active"] == 0


async def test_cleanup_removes_placeholders_and_ghost_exclusions_from_mentions(
    use_db, monkeypatch
):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    db.register_telegram_user(9200, "stay_user", "Остаётся", None)
    fake.chat_members[(CHAT_ID, 9200)] = SimpleNamespace(status=ChatMemberStatus.MEMBER)
    fake.chat_members[(CHAT_ID, 900)] = SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)
    admin = FakeUser(900, "admin", "Админ")
    msg = FakeMessage(
        text="/help",
        user=admin,
        chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP),
    )
    await main.cmd_start_help(msg, make_fsm_factory()(900))
    assert "/delete_user" in msg.last_text
    assert "/cleanup" in msg.last_text

    cleanup_msg = FakeMessage(
        text="/cleanup",
        user=admin,
        chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP),
    )
    await main.cmd_cleanup(cleanup_msg)
    text = cleanup_msg.last_text
    assert (
        f"Убрано из упоминаний записей без Telegram ID: {len(main.INITIAL_MEMBERS)}" in text
    )
    assert (
        f"Удалено устаревших исключений без участника: {len(main.EXCLUDED_DEFAULT)}" in text
    )
    assert db.list_excluded() == []
    mentions = " ".join(main.render_mentions())
    assert "@stay_user" in mentions
    assert "@karmatxs" not in mentions
    assert all(m["user_id"] is not None for m in db.list_members())


def _group_admin_callback(user, data):
    cb = FakeCallbackQuery(user, data, chat_type=ChatType.SUPERGROUP)
    cb.message.chat = FakeChat(CHAT_ID, ChatType.SUPERGROUP)
    return cb


async def test_backup_command_creates_copy_and_checks_admin(use_db, monkeypatch):
    db = use_db
    monkeypatch.setattr(main, "bot", FakeBot())

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)
    admin = FakeUser(900, "admin", "Админ")
    msg = FakeMessage(text="/backup", user=admin, chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP))
    await main.cmd_backup(msg)
    text = msg.last_text
    assert "Резервная копия создана" in text
    assert "Автобэкап: каждый день в 04:00 МСК" in text
    backups = main.list_db_backups(db)
    assert len(backups) == 1
    assert backups[0].name.endswith("-manual.sqlite3")
    assert backups[0].name in text

    # Не-админ не может создавать резервные копии.
    outer = FakeUser(901, "member", "Участник")
    outer_msg = FakeMessage(text="/backup", user=outer, chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP))
    await main.cmd_backup(outer_msg)
    assert "только администраторам" in outer_msg.last_text
    assert len(main.list_db_backups(db)) == 1


async def test_cleanup_purge_shows_list_requires_confirm_and_deletes_only_inactive(
    use_db, monkeypatch
):
    db = use_db
    main._purge_confirmations.clear()
    monkeypatch.setattr(main, "bot", FakeBot())

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)
    admin = FakeUser(900, "admin", "Админ")
    db.register_telegram_user(9501, "active_keep", "Активный", None)
    db.replace_schedule(
        9501, [ParsedScheduleEntry(today(), "22:00", "работа")], now=dt_days(0, 0, 5)
    )
    db.register_telegram_user(9502, "gone_one", "Ушедший", None)
    db.register_telegram_user(9503, "gone_two", "Второй", None)
    db.deactivate_member(9502, "gone_one", "Ушедший", None, source="cleanup", action="member_leave")
    db.deactivate_member(9503, "gone_two", "Второй", None, source="cleanup", action="member_leave")

    start_msg = FakeMessage(
        text="/cleanup purge",
        user=admin,
        chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP),
    )
    await main.cmd_cleanup(start_msg, SimpleNamespace(args="purge"))
    text = start_msg.last_text
    assert "Удалить неактивных участников безвозвратно?" in text
    assert "Найдено неактивных участников: <b>2</b>" in text
    assert "Ушедший (@gone_one)" in text and "Второй (@gone_two)" in text
    assert "@active_keep" not in text
    confirm_data = button_data(start_msg.last_markup, "Удалить навсегда (2)")
    cancel_data = button_data(start_msg.last_markup, "Отмена")
    # До подтверждения данные не удалены.
    assert db.get_member(9502) is not None and db.get_member(9503) is not None

    # Не-админ не может подтвердить удаление.
    non_admin_cb = _group_admin_callback(FakeUser(901, "member", "Участник"), confirm_data)
    await main.cb_cleanup_purge_confirm(non_admin_cb)
    assert "только администраторам" in non_admin_cb.last_answer["text"]
    assert db.get_member(9502) is not None

    # Отмена оставляет данные на месте.
    cancel_cb = _group_admin_callback(admin, cancel_data)
    await main.cb_cleanup_purge_cancel(cancel_cb)
    assert "отменено" in cancel_cb.last_edit["text"]
    assert db.get_member(9502) is not None and db.get_member(9503) is not None

    # Повторный запуск и подтверждение: удаляются только неактивные, активный остаётся.
    start2 = FakeMessage(
        text="/cleanup purge",
        user=admin,
        chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP),
    )
    await main.cmd_cleanup(start2, SimpleNamespace(args="purge"))
    confirm2 = button_data(start2.last_markup, "Удалить навсегда (2)")
    confirm_cb = _group_admin_callback(admin, confirm2)
    await main.cb_cleanup_purge_confirm(confirm_cb)
    result_text = confirm_cb.last_edit["text"]
    assert "Удалено участников: <b>2</b>" in result_text
    assert "создана резервная копия" in result_text
    assert "Активные участники не затронуты." in result_text
    assert db.get_member(9502) is None and db.get_member(9503) is None
    assert db.get_member(9501) is not None and len(db.get_schedule(9501)) == 1
    assert any(p.name.endswith("-before-purge.sqlite3") for p in main.list_db_backups(db))

    # Повторное нажатие на ту же кнопку ничего не удаляет.
    again_cb = _group_admin_callback(admin, confirm2)
    await main.cb_cleanup_purge_confirm(again_cb)
    assert "неактивна" in again_cb.last_answer["text"]
    assert db.get_member(9501) is not None
