from types import SimpleNamespace

from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage


class FakeUser:
    def __init__(self, uid, username=None, first_name="Тест", last_name=None, is_bot=False):
        self.id = uid
        self.username = username
        self.first_name = first_name
        self.last_name = last_name
        self.is_bot = is_bot


class FakeChat:
    def __init__(self, chat_id, chat_type=ChatType.PRIVATE, title=None):
        self.id = chat_id
        self.type = chat_type
        self.title = title


class FakeMessage:
    def __init__(self, text=None, user=None, chat=None, reply_to_message=None, message_id=1):
        self.text = text
        self.from_user = user
        self.chat = chat or FakeChat(user.id if user else 1)
        self.reply_to_message = reply_to_message
        self.message_id = message_id
        self.sent = []

    async def answer(self, text, reply_markup=None, **kwargs):
        self.sent.append({"text": text, "reply_markup": reply_markup, **kwargs})
        return None

    @property
    def last_text(self):
        return self.sent[-1]["text"] if self.sent else None

    @property
    def last_markup(self):
        return self.sent[-1]["reply_markup"] if self.sent else None


class FakeCallbackMessage:
    def __init__(self, user, chat_type=ChatType.PRIVATE):
        self.from_user = user
        self.chat = FakeChat(user.id if chat_type == ChatType.PRIVATE else -100, chat_type)
        self.edits = []

    async def edit_text(self, text, reply_markup=None, **kwargs):
        self.edits.append({"text": text, "reply_markup": reply_markup, **kwargs})
        return None

    @property
    def last_edit(self):
        return self.edits[-1] if self.edits else None


class FakeCallbackQuery:
    def __init__(self, user, data, message=None, chat_type=ChatType.PRIVATE):
        self.from_user = user
        self.data = data
        self.message = message or FakeCallbackMessage(user, chat_type=chat_type)
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append({"text": text, "show_alert": show_alert})
        return None

    @property
    def last_edit(self):
        return self.message.last_edit

    @property
    def last_answer(self):
        return self.answers[-1] if self.answers else None


def make_fsm_factory():
    storage = MemoryStorage()
    contexts = {}

    def get(uid):
        if uid not in contexts:
            contexts[uid] = FSMContext(
                storage=storage,
                key=StorageKey(bot_id=42, chat_id=uid, user_id=uid),
            )
        return contexts[uid]

    get.storage = storage
    return get


def buttons(markup):
    if markup is None:
        return []
    return [b.text for row in markup.inline_keyboard for b in row]


def button_data(markup, text):
    for row in markup.inline_keyboard:
        for b in row:
            if b.text == text:
                return b.callback_data
    raise AssertionError(f"Кнопка {text!r} не найдена среди {buttons(markup)}")


def button_datas(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


class FakeBot:
    """Универсальный фейковый бот для обработчиков, отчётов и уведомлений."""

    def __init__(self):
        self.calls = []
        self.outcomes = {}
        self.chat_members = {}
        self.chat_admins = {}
        self.poll_message_id = 500
        self.poll_id = "poll-1"

    def plan(self, chat_id, *outcomes):
        self.outcomes.setdefault(chat_id, []).extend(outcomes)

    async def _maybe_raise(self, chat_id):
        queue = self.outcomes.get(chat_id)
        if queue:
            outcome = queue.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
        return None

    async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        self.calls.append(
            {"method": "send_message", "chat_id": chat_id, "text": text, "reply_markup": reply_markup, **kwargs}
        )
        await self._maybe_raise(chat_id)
        return SimpleNamespace(message_id=len(self.calls))

    async def send_poll(self, chat_id, question, options, **kwargs):
        self.calls.append(
            {"method": "send_poll", "chat_id": chat_id, "question": question, "options": list(options), **kwargs}
        )
        await self._maybe_raise(chat_id)
        return SimpleNamespace(
            message_id=self.poll_message_id,
            poll=SimpleNamespace(id=self.poll_id),
        )

    async def send_document(self, chat_id, document, caption=None, **kwargs):
        self.calls.append(
            {
                "method": "send_document",
                "chat_id": chat_id,
                "document": document,
                "filename": getattr(document, "filename", None),
                "data": getattr(document, "data", None),
                "caption": caption,
                **kwargs,
            }
        )
        await self._maybe_raise(chat_id)
        return SimpleNamespace(message_id=len(self.calls))

    def sent_documents(self, chat_id=None):
        result = [c for c in self.calls if c["method"] == "send_document"]
        if chat_id is not None:
            result = [c for c in result if c["chat_id"] == chat_id]
        return result

    async def get_chat_member(self, chat_id, user_id):
        outcome = self.chat_members.get((chat_id, user_id))
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is not None:
            return outcome
        # По умолчанию — не в чате.
        return SimpleNamespace(status="left", user=None)

    async def get_chat_administrators(self, chat_id):
        outcome = self.chat_admins.get(chat_id)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome or []

    async def set_my_commands(self, commands):
        self.calls.append({"method": "set_my_commands", "commands": commands})

    def sent_messages(self, chat_id=None):
        result = [c for c in self.calls if c["method"] == "send_message"]
        if chat_id is not None:
            result = [c for c in result if c["chat_id"] == chat_id]
        return result

    def sent_polls(self):
        return [c for c in self.calls if c["method"] == "send_poll"]
