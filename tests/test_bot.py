"""tests/test_bot.py — /start reply building and webhook secret (no network)."""

import re

from app import bot

PUBLIC = "https://lammot.example"


def _update(text, chat_id=42):
    return {"message": {"chat": {"id": chat_id}, "text": text}}


def test_start_reply_has_web_app_button():
    reply = bot.build_start_reply(_update("/start"), PUBLIC)
    button = reply["reply_markup"]["inline_keyboard"][0][0]
    assert reply["chat_id"] == 42
    assert button == {"text": bot.OPEN_BUTTON_TEXT, "web_app": {"url": PUBLIC}}


def test_start_with_playlist_payload_opens_that_playlist():
    reply = bot.build_start_reply(_update("/start playlist_AbCdEfGhIjKlMnOpQr12"), PUBLIC)
    url = reply["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
    assert url == f"{PUBLIC}/?playlist=AbCdEfGhIjKlMnOpQr12"


def test_other_messages_are_ignored():
    assert bot.build_start_reply(_update("hello"), PUBLIC) is None
    assert bot.build_start_reply({"edited_message": {}}, PUBLIC) is None


def test_webhook_secret_fits_telegram_rules():
    secret = bot.webhook_secret("123:abc")
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,256}", secret)
    assert secret != bot.webhook_secret("123:other")


def test_parse_cookies_command_from_text_and_caption():
    text_update = {
        "message": {
            "message_id": 5,
            "chat": {"id": 42},
            "from": {"id": 777},
            "text": "/cookies",
            "document": {"file_id": "f1"},
        }
    }
    parsed = bot.parse_cookies_command(text_update)
    assert parsed == {
        "chat_id": 42,
        "user_id": 777,
        "message_id": 5,
        "document": {"file_id": "f1"},
        "target": "primary",
    }

    caption_update = {
        "message": {
            "message_id": 6,
            "chat": {"id": 42},
            "from": {"id": 777},
            "caption": "/cookies@lammot_bot reserve",
            "document": {"file_id": "f2"},
        }
    }
    parsed = bot.parse_cookies_command(caption_update)
    assert parsed["target"] == "reserve"


def test_other_commands_are_not_cookies():
    assert bot.parse_cookies_command(_update("/start")) is None
    assert bot.parse_cookies_command(_update("/cookies-extra")) is None


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeClient:
    """Minimal stand-in for httpx.AsyncClient; records every Bot API call."""

    def __init__(self):
        self.calls = []

    async def post(self, url, json, timeout):
        self.calls.append((url, json))
        method = url.rsplit("/", 1)[-1]
        if method == "getMe":
            return _FakeResponse({"ok": True, "result": {"username": "lammot_bot"}})
        return _FakeResponse({"ok": True, "result": True})


async def test_setup_subscribes_to_callback_queries():
    client = _FakeClient()

    username = await bot.setup(client, "123:abc", PUBLIC)

    assert username == "lammot_bot"
    webhook = next(payload for url, payload in client.calls if url.endswith("/setWebhook"))
    assert webhook["allowed_updates"] == ["message", "callback_query"]


async def test_answer_callback_query_payload():
    client = _FakeClient()

    await bot.answer_callback_query(client, "123:abc", "cb-1", text="Подожди")

    url, payload = client.calls[0]
    assert url.endswith("/answerCallbackQuery")
    assert payload["callback_query_id"] == "cb-1"
    assert payload["text"] == "Подожди"


async def test_edit_message_text_payload():
    client = _FakeClient()

    await bot.edit_message_text(
        client, "123:abc", 42, 7, "hello", reply_markup={"inline_keyboard": []}
    )

    url, payload = client.calls[0]
    assert url.endswith("/editMessageText")
    assert payload["chat_id"] == 42
    assert payload["message_id"] == 7
    assert payload["text"] == "hello"
    assert payload["reply_markup"] == {"inline_keyboard": []}
