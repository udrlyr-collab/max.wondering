from __future__ import annotations

import html
import json
import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from moviemax.console_store import ConsoleStore
from moviemax.telegram import TelegramClient, TelegramError

logger = logging.getLogger(__name__)

WORKER_STALE_AFTER_SECONDS = 180
TARGET_FAILURE_ALERT_THRESHOLD = 3
_STATE_KEY = "watchdog_state"


def _now() -> datetime:
    return datetime.now(UTC)


class WorkerWatchdog:
    """Alert the admin Telegram chat when the worker stops or targets keep failing.

    Runs inside the web process: a dead worker cannot report its own death.
    Each problem is announced once and again when it clears.
    """

    def __init__(
        self,
        store: ConsoleStore,
        *,
        timeout: float = 20.0,
        stale_after_seconds: int = WORKER_STALE_AFTER_SECONDS,
        client_factory: Callable[..., Any] = TelegramClient,
    ) -> None:
        self.store = store
        self.timeout = timeout
        self.stale_after_seconds = stale_after_seconds
        self.client_factory = client_factory

    def _heartbeat_age(self, now: datetime) -> float | None:
        raw = self.store.get_metadata("console_worker_heartbeat")
        if raw is None:
            return None
        try:
            timestamp = datetime.fromisoformat(str(json.loads(raw)["timestamp"]))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        return (now - timestamp).total_seconds()

    def _failing_targets(self) -> list[dict[str, Any]]:
        return [
            target
            for target in self.store.list_targets()
            if target["enabled"]
            and int(target["consecutive_failures"]) >= TARGET_FAILURE_ALERT_THRESHOLD
        ]

    def _load_state(self) -> dict[str, bool]:
        try:
            value = json.loads(self.store.get_metadata(_STATE_KEY) or "{}")
        except json.JSONDecodeError:
            return {}
        return {str(key): bool(flag) for key, flag in value.items()} if isinstance(
            value, dict
        ) else {}

    def _send(self, text: str) -> bool:
        config = self.store.get_telegram_config(include_token=True)
        if config is None or not config["enabled"] or not config["chat_id"]:
            return False
        try:
            self.client_factory(
                str(config["bot_token"]),
                str(config["chat_id"]),
                self.timeout,
            ).send_message(text)
        except TelegramError as exc:
            logger.warning("Watchdog alert could not be sent: %s", exc)
            return False
        return True

    def check(self, now: datetime | None = None) -> dict[str, bool]:
        """Compare current problems with the last announced ones; notify changes."""
        now = now or _now()
        previous = self._load_state()
        age = self._heartbeat_age(now)
        failing = self._failing_targets()
        problems = {
            # No heartbeat yet means a fresh install; that is not an outage.
            "worker_down": age is not None and age > self.stale_after_seconds,
            "targets_failing": bool(failing),
        }
        messages = {
            ("worker_down", True): (
                "🚨 <b>MovieMax 워커가 멈췄습니다</b>\n"
                f"마지막 신호: {int((age or 0) // 60)}분 전\n"
                "조회와 알림이 중단된 상태입니다. 서버의 worker 컨테이너를 확인하세요."
            ),
            ("worker_down", False): "✅ <b>MovieMax 워커가 다시 동작합니다</b>",
            ("targets_failing", True): (
                "⚠️ <b>MovieMax 조회가 연속 실패하고 있습니다</b>\n"
                + "\n".join(
                    f"• {html.escape(str(target['site_name']))} · "
                    f"{html.escape(str(target['movie_name']))}: "
                    f"{html.escape(str(target['last_error'] or '')[:120])}"
                    for target in failing[:5]
                )
            ),
            ("targets_failing", False): "✅ <b>MovieMax 조회가 다시 성공합니다</b>",
        }
        state = dict(previous)
        for problem, active in problems.items():
            if bool(previous.get(problem)) == active:
                continue
            if not active and problem not in previous:
                continue
            # Only remember a transition once the admin has actually been told.
            if self._send(messages[(problem, active)]):
                state[problem] = active
        if state != previous:
            self.store.set_metadata(_STATE_KEY, json.dumps(state, sort_keys=True))
        return problems

    def run_forever(self, stop_event: threading.Event, interval: float = 60) -> None:
        while not stop_event.wait(interval):
            try:
                self.check()
            except Exception:  # the watchdog must never stop the web
                logger.exception("Watchdog check failed")

    def start(self, interval: float = 60) -> threading.Event:
        stop_event = threading.Event()
        threading.Thread(
            target=self.run_forever,
            args=(stop_event, interval),
            name="moviemax-watchdog",
            daemon=True,
        ).start()
        return stop_event
