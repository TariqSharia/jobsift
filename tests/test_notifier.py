import json

from notifier import send_jobs

JOB = {
    "id": "1",
    "title": "Backend Developer",
    "source": "Feed",
    "url": "https://example.com/1",
    "ref": "ab12cd",
}


class Telegram:
    def __init__(self):
        self.sent = []

    def post(self, url, data, timeout):
        self.sent.append(data)
        return type("Answer", (), {"ok": True})()


def test_no_button_by_default(monkeypatch):
    monkeypatch.delenv("MATCH_BUTTON", raising=False)
    telegram = Telegram()
    assert send_jobs([JOB], "t", "7", telegram) == ["1"]
    assert "reply_markup" not in telegram.sent[0]


def test_match_button_carries_the_ref(monkeypatch):
    monkeypatch.setenv("MATCH_BUTTON", "1")
    telegram = Telegram()
    send_jobs([JOB, {**JOB, "id": "2", "ref": None}], "t", "7", telegram)
    button = json.loads(telegram.sent[0]["reply_markup"])["inline_keyboard"][0][0]
    assert button["callback_data"] == "match:ab12cd"
    assert "reply_markup" not in telegram.sent[1]
