from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography.fernet import Fernet

from moviemax.console_store import ConsoleStore
from moviemax.telegram import TelegramError
from moviemax.watchdog import WorkerWatchdog

NOW = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail = False

    def factory(self, token: str, chat_id: str, _timeout: float) -> FakeTelegram:
        self.chat_id = chat_id
        assert token == "123:abc"
        return self

    def send_message(self, text: str) -> None:
        if self.fail:
            raise TelegramError("offline", retryable=True)
        self.sent.append((self.chat_id, text))


@pytest.fixture
def watchdog_context(tmp_path):
    store = ConsoleStore(tmp_path / "console.sqlite3", Fernet.generate_key().decode())
    store.save_telegram_config(bot_token="123:abc", chat_id="42")
    telegram = FakeTelegram()
    watchdog = WorkerWatchdog(store, client_factory=telegram.factory)
    return store, telegram, watchdog


def beat(store: ConsoleStore, at: datetime) -> None:
    store.set_metadata(
        "console_worker_heartbeat",
        json.dumps({"timestamp": at.isoformat(), "status": "ok"}),
    )


def test_missing_heartbeat_is_not_reported_as_an_outage(watchdog_context) -> None:
    _store, telegram, watchdog = watchdog_context

    assert watchdog.check(NOW) == {"worker_down": False, "targets_failing": False}
    assert telegram.sent == []


def test_stale_heartbeat_alerts_once_and_announces_recovery(watchdog_context) -> None:
    store, telegram, watchdog = watchdog_context
    beat(store, NOW - timedelta(minutes=10))

    assert watchdog.check(NOW)["worker_down"] is True
    watchdog.check(NOW + timedelta(minutes=1))
    assert len(telegram.sent) == 1
    chat_id, text = telegram.sent[0]
    assert chat_id == "42"
    assert "워커가 멈췄습니다" in text
    assert "10분 전" in text

    beat(store, NOW + timedelta(minutes=2))
    assert watchdog.check(NOW + timedelta(minutes=2))["worker_down"] is False
    assert "다시 동작합니다" in telegram.sent[-1][1]
    assert len(telegram.sent) == 2


def test_failed_delivery_is_retried_on_the_next_check(watchdog_context) -> None:
    store, telegram, watchdog = watchdog_context
    beat(store, NOW - timedelta(minutes=10))
    telegram.fail = True
    watchdog.check(NOW)
    assert telegram.sent == []

    telegram.fail = False
    watchdog.check(NOW)
    assert len(telegram.sent) == 1


def test_repeated_target_failures_are_reported_with_escaped_errors(
    watchdog_context,
) -> None:
    store, telegram, watchdog = watchdog_context
    beat(store, NOW)
    target = store.create_target(
        site_no="0013",
        site_name="용산<아이파크몰>",
        movie_no="1",
        movie_name="둠스데이",
        format_code="48",
        format_keyword="SCREENX",
    )
    for _ in range(3):
        current: dict[str, Any] = store.get_target(target["id"])
        store.mark_target_started(target["id"], expected_version=current["version"])
        store.mark_target_failure(
            target["id"],
            "CgvError: CGV returned HTTP 429",
            NOW,
            expected_version=current["version"],
        )

    assert watchdog.check(NOW)["targets_failing"] is True
    text = telegram.sent[-1][1]
    assert "연속 실패" in text
    assert "용산&lt;아이파크몰&gt;" in text
    assert "HTTP 429" in text


def test_disabled_telegram_sends_nothing(watchdog_context) -> None:
    store, telegram, watchdog = watchdog_context
    store.save_telegram_config(chat_id="42", enabled=False)
    beat(store, NOW - timedelta(minutes=10))

    watchdog.check(NOW)
    assert telegram.sent == []
