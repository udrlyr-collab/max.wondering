from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import mimetypes
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse
from urllib.request import urlopen

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from moviemax.cgv import CgvClient, CgvError
from moviemax.console_config import ConsoleSettings
from moviemax.console_store import (
    MAX_PREFERRED_SEATS,
    MAX_SEAT_CHANGE_THRESHOLD,
    ConsoleStore,
    StaleVersionError,
)
from moviemax.megabox import (
    MEGABOX_COMPANY_CODE,
    MegaboxClient,
    MegaboxError,
    mobile_booking_url,
)
from moviemax.polling import MAX_POLL_JITTER_SECONDS, MIN_POLL_INTERVAL_SECONDS
from moviemax.seats import fetch_seat_map, preferred_free_seats
from moviemax.telegram import TelegramClient, TelegramError
from moviemax.watchdog import WorkerWatchdog
from moviemax.web_push import WebPushClient, WebPushError

_ASSETS = Path(__file__).parent / "web_assets"
mimetypes.add_type("font/ttf", ".ttf")
mimetypes.add_type("font/woff2", ".woff2")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_MUTATION_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_MOBILE_USER_AGENT = re.compile(r"Mobi|Android|iPhone|iPad|iPod", re.IGNORECASE)
_MAX_BODY_BYTES = 32 * 1024


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _identifier(value: str, label: str) -> str:
    normalized = value.strip()
    if not _IDENTIFIER.fullmatch(normalized):
        raise ValueError(f"{label} 형식이 올바르지 않습니다")
    return normalized


def _display_name(value: str, label: str) -> str:
    normalized = value.strip()
    if (
        not normalized
        or len(normalized) > 100
        or any(ord(char) < 32 for char in normalized)
    ):
        raise ValueError(f"{label} 형식이 올바르지 않습니다")
    return normalized


class TargetCreate(StrictModel):
    chain: Literal["cgv", "megabox"] = "cgv"
    site_no: str
    site_name: str
    movie_no: str
    movie_name: str
    format_code: str = ""
    format_name: str = ""
    poll_interval_seconds: int | None = Field(
        default=None,
        ge=MIN_POLL_INTERVAL_SECONDS,
        le=3600,
    )
    poll_jitter_seconds: int | None = Field(
        default=None,
        ge=0,
        le=MAX_POLL_JITTER_SECONDS,
    )
    telegram_enabled: bool = False
    telegram_chat_id: str | None = Field(default=None, max_length=64)
    telegram_notify_new: bool = True
    telegram_notify_seat_increase: bool = True

    @field_validator("site_no")
    @classmethod
    def validate_site_no(cls, value: str) -> str:
        return _identifier(value, "극장 번호")

    @field_validator("movie_no")
    @classmethod
    def validate_movie_no(cls, value: str) -> str:
        return _identifier(value, "영화 번호")

    @field_validator("format_code")
    @classmethod
    def validate_format_code(cls, value: str) -> str:
        return _identifier(value, "포맷 번호") if value.strip() else ""

    @field_validator("site_name")
    @classmethod
    def validate_site_name(cls, value: str) -> str:
        return _display_name(value, "극장 이름")

    @field_validator("movie_name")
    @classmethod
    def validate_movie_name(cls, value: str) -> str:
        return _display_name(value, "영화 이름")

    @field_validator("format_name")
    @classmethod
    def validate_format_name(cls, value: str) -> str:
        return _display_name(value, "포맷 이름") if value.strip() else ""

    @field_validator("telegram_chat_id")
    @classmethod
    def strip_telegram_chat_id(cls, value: str | None) -> str | None:
        normalized = value.strip() if value is not None else ""
        return normalized or None

    @model_validator(mode="after")
    def require_telegram_user(self) -> TargetCreate:
        if self.telegram_enabled and not self.telegram_chat_id:
            raise ValueError("Telegram을 사용하려면 수신자를 선택하세요")
        if self.chain == "cgv" and not (self.format_code and self.format_name):
            raise ValueError("CGV 대상은 상영 포맷을 선택하세요")
        return self


class TargetUpdate(StrictModel):
    version: int = Field(ge=1)
    enabled: bool | None = None
    notify_new: bool | None = None
    auto_track_new: bool | None = None
    poll_interval_seconds: int | None = Field(
        default=None,
        ge=MIN_POLL_INTERVAL_SECONDS,
        le=3600,
    )
    poll_jitter_seconds: int | None = Field(
        default=None,
        ge=0,
        le=MAX_POLL_JITTER_SECONDS,
    )
    telegram_enabled: bool | None = None
    telegram_chat_id: str | None = Field(default=None, max_length=64)
    telegram_notify_new: bool | None = None
    telegram_notify_seat_increase: bool | None = None

    @field_validator("telegram_chat_id")
    @classmethod
    def strip_telegram_chat_id(cls, value: str | None) -> str | None:
        normalized = value.strip() if value is not None else ""
        return normalized or None


class TargetDelete(StrictModel):
    version: int = Field(ge=1)


class WatchUpdate(StrictModel):
    enabled: bool
    seat_change_threshold: int | None = Field(
        default=None,
        ge=1,
        le=MAX_SEAT_CHANGE_THRESHOLD,
    )


class SeatPreferenceUpdate(StrictModel):
    seat_ids: list[str] = Field(default_factory=list, max_length=MAX_PREFERRED_SEATS)
    min_consecutive: int = Field(default=1, ge=1, le=8)
    ticket_count: int = Field(default=1, ge=1, le=8)

    @field_validator("seat_ids")
    @classmethod
    def validate_seat_ids(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(_identifier(item, "좌석 번호") for item in value))


class BulkWatchThresholdUpdate(StrictModel):
    seat_change_threshold: int = Field(ge=1, le=MAX_SEAT_CHANGE_THRESHOLD)


class TelegramUpdate(StrictModel):
    bot_token: str | None = Field(default=None, min_length=20, max_length=256)
    chat_id: str = Field(min_length=1, max_length=64)
    enabled: bool = True
    version: int | None = Field(default=None, ge=1)

    @field_validator("bot_token", "chat_id")
    @classmethod
    def strip_value(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None


class TelegramCandidateRequest(StrictModel):
    bot_token: str | None = Field(default=None, min_length=20, max_length=256)

    @field_validator("bot_token")
    @classmethod
    def strip_token(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None


def _web_push_endpoint(value: str) -> str:
    normalized = value.strip()
    if not normalized or len(normalized) > 2048:
        raise ValueError("Web Push endpoint 형식이 올바르지 않습니다")
    parsed = urlparse(normalized)
    hostname = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ValueError("Web Push endpoint는 외부 HTTPS 주소여야 합니다")
    lowered = hostname.rstrip(".").lower()
    try:
        address = ipaddress.ip_address(lowered)
    except ValueError:
        if (
            "." not in lowered
            or lowered == "localhost"
            or lowered.endswith((".local", ".localhost", ".internal", ".lan"))
        ):
            raise ValueError("Web Push endpoint 호스트가 허용되지 않습니다")
    else:
        if not address.is_global:
            raise ValueError("Web Push endpoint IP가 허용되지 않습니다")
    return normalized


def _web_push_key(value: str, *, expected_length: int, label: str) -> str:
    normalized = value.strip()
    try:
        encoded = normalized.encode("ascii")
        decoded = base64.urlsafe_b64decode(encoded + b"=" * (-len(encoded) % 4))
    except (UnicodeEncodeError, ValueError, binascii.Error) as exc:
        raise ValueError(f"{label} 형식이 올바르지 않습니다") from exc
    if len(decoded) != expected_length:
        raise ValueError(f"{label} 형식이 올바르지 않습니다")
    if label == "p256dh" and decoded[0] != 4:
        raise ValueError("p256dh 형식이 올바르지 않습니다")
    return normalized


class WebPushKeys(StrictModel):
    p256dh: str = Field(min_length=1, max_length=256)
    auth: str = Field(min_length=1, max_length=128)

    @field_validator("p256dh")
    @classmethod
    def validate_p256dh(cls, value: str) -> str:
        return _web_push_key(value, expected_length=65, label="p256dh")

    @field_validator("auth")
    @classmethod
    def validate_auth(cls, value: str) -> str:
        return _web_push_key(value, expected_length=16, label="auth")


class WebPushSubscriptionUpdate(StrictModel):
    endpoint: str
    expiration_time: float | None = Field(default=None, ge=0, le=4.1e12)
    keys: WebPushKeys
    reactivate: bool = False

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        return _web_push_endpoint(value)


class WebPushSubscriptionReference(StrictModel):
    endpoint: str

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        return _web_push_endpoint(value)


def _masked_chat_id(chat_id: str) -> str:
    if len(chat_id) <= 6:
        return "•" * len(chat_id)
    return f"{chat_id[:3]}{'•' * max(3, len(chat_id) - 6)}{chat_id[-3:]}"


def _telegram_public(store: ConsoleStore) -> dict[str, Any]:
    config = store.get_telegram_config()
    if config is None:
        return {
            "configured": False,
            "enabled": False,
            "chat_id": "",
            "chat_id_masked": "",
            "bot_username": "",
            "version": 0,
        }
    chat_id = str(config["chat_id"])
    return {
        "configured": True,
        "enabled": bool(config["enabled"]),
        "chat_id": chat_id,
        "chat_id_masked": _masked_chat_id(chat_id),
        "bot_username": store.get_metadata("telegram_bot_username") or "",
        "version": int(config["version"]),
        "updated_at": config["updated_at"],
    }


def _worker_status(store: ConsoleStore) -> dict[str, Any]:
    raw = store.get_metadata("console_worker_heartbeat")
    if raw is None:
        return {"worker_ok": False, "status": "starting", "age_seconds": None}
    try:
        heartbeat = json.loads(raw)
        timestamp = datetime.fromisoformat(str(heartbeat["timestamp"]))
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - timestamp.astimezone(UTC)).total_seconds()
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return {"worker_ok": False, "status": "invalid", "age_seconds": None}
    repeated_failures = any(
        target["enabled"] and int(target["consecutive_failures"]) >= 3
        for target in store.list_targets()
    )
    return {
        "worker_ok": age <= 60 and not repeated_failures,
        "status": heartbeat.get("status", "unknown"),
        "age_seconds": max(0, int(age)),
        "target_errors": heartbeat.get("target_errors", 0),
        "dead_letters": heartbeat.get("dead_letters", 0),
    }


def _get_configured_telegram(store: ConsoleStore) -> dict[str, Any]:
    config = store.get_telegram_config(include_token=True)
    if config is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Telegram 봇을 먼저 설정하세요")
    return config


def create_app(
    settings: ConsoleSettings | None = None,
    *,
    store: ConsoleStore | None = None,
    catalog_client: CgvClient | None = None,
    megabox_client: MegaboxClient | None = None,
) -> FastAPI:
    configured = settings or ConsoleSettings.from_env()
    base_settings = configured.base_cgv_settings
    database = store or ConsoleStore(
        configured.database_path, configured.encryption_key
    )
    if configured.seed_default_target:
        database.ensure_default_target(
            company_code=base_settings.company_code,
            site_no=base_settings.site_no,
            site_name=base_settings.site_name,
            movie_no=base_settings.movie_no,
            movie_name=base_settings.movie_name,
            format_code=base_settings.format_code,
            format_keyword=base_settings.format_keyword,
            screen_grade_code=base_settings.screen_grade_code,
            poll_interval_seconds=base_settings.poll_interval_seconds,
            poll_jitter_seconds=base_settings.poll_jitter_seconds,
        )
    cgv = catalog_client or CgvClient(base_settings)
    megabox = megabox_client or MegaboxClient(base_settings)

    app = FastAPI(
        title="MovieMax Console",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.console_settings = configured
    app.state.store = database
    app.state.catalog_client = cgv
    app.state.megabox_client = megabox
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=list(configured.allowed_hosts)
    )

    @app.middleware("http")
    async def secure_requests(request: Request, call_next: Any) -> Any:
        response: Any | None = None
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > _MAX_BODY_BYTES:
                    response = JSONResponse(
                        {"detail": "요청 본문이 너무 큽니다"},
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    )
            except ValueError:
                response = JSONResponse(
                    {"detail": "Content-Length가 올바르지 않습니다"},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
        if (
            response is None
            and request.url.path.startswith("/api/")
            and request.method in _MUTATION_METHODS
        ):
            if request.headers.get("X-MovieMax-CSRF") != "1":
                response = JSONResponse(
                    {"detail": "변경 요청 검증에 실패했습니다"},
                    status_code=status.HTTP_403_FORBIDDEN,
                )
            origin = request.headers.get("origin")
            if (
                response is None
                and origin
                and origin.rstrip("/") != configured.public_origin
            ):
                response = JSONResponse(
                    {"detail": "허용되지 않은 Origin입니다"},
                    status_code=status.HTTP_403_FORBIDDEN,
                )

        if response is None:
            response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=(), payment=()"
        )
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
            "worker-src 'self'; manifest-src 'self'; base-uri 'none'; "
            "form-action 'self'"
        )
        return response

    @app.exception_handler(StaleVersionError)
    async def stale_version_handler(_request: Request, _exc: StaleVersionError) -> Any:
        return JSONResponse(
            {
                "detail": "설정이 다른 화면에서 변경되었습니다. 새로고침 후 다시 시도하세요."
            },
            status_code=status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(CgvError)
    async def cgv_error_handler(_request: Request, exc: CgvError) -> Any:
        return JSONResponse(
            {"detail": f"CGV 조회 실패: {exc}"},
            status_code=status.HTTP_502_BAD_GATEWAY,
        )

    @app.exception_handler(MegaboxError)
    async def megabox_error_handler(_request: Request, exc: MegaboxError) -> Any:
        return JSONResponse(
            {"detail": f"메가박스 조회 실패: {exc}"},
            status_code=status.HTTP_502_BAD_GATEWAY,
        )

    @app.exception_handler(TelegramError)
    async def telegram_error_handler(_request: Request, exc: TelegramError) -> Any:
        return JSONResponse(
            {"detail": f"Telegram 요청 실패: {exc}"},
            status_code=status.HTTP_502_BAD_GATEWAY,
        )

    @app.exception_handler(WebPushError)
    async def web_push_error_handler(_request: Request, exc: WebPushError) -> Any:
        response_status = (
            status.HTTP_410_GONE if exc.expired else status.HTTP_502_BAD_GATEWAY
        )
        return JSONResponse(
            {
                "detail": f"브라우저 알림 전송 실패: {exc}",
                "requires_resubscribe": exc.expired,
            },
            status_code=response_status,
        )

    @app.get("/healthz")
    def health() -> dict[str, Any]:
        return {"status": "ok", "database": database.health_check()}

    @app.get("/api/v1/bootstrap")
    def bootstrap() -> dict[str, Any]:
        return {
            "server_time": datetime.now(UTC).isoformat(),
            "targets": database.list_targets(),
            "activity": database.list_activity_page(limit=50)["items"],
            "telegram": _telegram_public(database),
            "telegram_users": database.list_telegram_chat_candidates(private_only=True),
            "web_push": database.web_push_status(),
            "status": _worker_status(database),
        }

    @app.get("/api/v1/activity")
    def activity(
        limit: int = Query(default=50, ge=1, le=100),
        cursor: int | None = Query(default=None, ge=1),
        target_id: int | None = Query(default=None, ge=1),
        screening_id: int | None = Query(default=None, ge=1),
        notifications_only: bool = Query(default=False),
        kind: Literal[
            "new_screenings",
            "booking_opened",
            "booking_closed",
            "seat_increases",
            "seat_decreases",
            "total_seats_changed",
            "screening_updated",
        ]
        | None = None,
    ) -> dict[str, Any]:
        return database.list_activity_page(
            limit=limit,
            cursor=cursor,
            target_id=target_id,
            screening_id=screening_id,
            kind=kind,
            notifications_only=notifications_only,
        )

    @app.get("/api/v1/catalog/sites")
    def catalog_sites() -> dict[str, Any]:
        regions = cgv.get_regions_and_sites()
        return {
            "regions": [
                {
                    "code": region["region_code"],
                    "name": region["region_name"],
                    "sites": [
                        {
                            "site_no": site["site_no"],
                            "site_name": site["site_name"],
                            "status": site["operation_status"],
                        }
                        for site in region["sites"]
                    ],
                }
                for region in regions
            ]
        }

    @app.get("/api/v1/catalog/sites/{site_no}/movies")
    def catalog_movies(site_no: str) -> dict[str, Any]:
        try:
            validated = _identifier(site_no, "극장 번호")
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        movies = cgv.get_site_movies(validated)
        return {
            "movies": [
                {
                    "movie_no": movie["movie_no"],
                    "movie_name": movie["movie_name"],
                    "formats": movie["formats"],
                    "dates": movie["screening_dates"],
                }
                for movie in movies
            ]
        }

    @app.get("/api/v1/megabox/sites")
    def megabox_sites() -> dict[str, Any]:
        return {
            "regions": [
                {
                    "code": region["region_code"],
                    "name": region["region_name"],
                    "sites": [
                        {
                            "site_no": site["site_no"],
                            "site_name": site["site_name"],
                            "status": site["operation_status"],
                        }
                        for site in region["sites"]
                    ],
                }
                for region in megabox.get_regions_and_sites()
            ]
        }

    @app.get("/api/v1/megabox/sites/{site_no}/movies")
    def megabox_movies(site_no: str) -> dict[str, Any]:
        try:
            validated = _identifier(site_no, "극장 번호")
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        return {"movies": megabox.get_site_movies(validated)}

    @app.post("/api/v1/targets", status_code=status.HTTP_201_CREATED)
    def create_target(payload: TargetCreate) -> dict[str, Any]:
        is_megabox_target = payload.chain == "megabox"
        try:
            target = database.create_target(
                company_code=MEGABOX_COMPANY_CODE if is_megabox_target else "A420",
                site_no=payload.site_no,
                site_name=payload.site_name,
                movie_no=payload.movie_no,
                movie_name=payload.movie_name,
                format_code=payload.format_code,
                format_keyword=(
                    payload.format_name or "전체 포맷"
                    if is_megabox_target
                    else payload.format_name
                ),
                screen_grade_code="",
                enabled=True,
                notify_new=True,
                auto_track_new=False,
                telegram_enabled=payload.telegram_enabled,
                telegram_chat_id=payload.telegram_chat_id or "",
                telegram_notify_new=payload.telegram_notify_new,
                telegram_notify_seat_increase=(payload.telegram_notify_seat_increase),
                poll_interval_seconds=(
                    payload.poll_interval_seconds
                    if payload.poll_interval_seconds is not None
                    else base_settings.poll_interval_seconds
                ),
                poll_jitter_seconds=(
                    payload.poll_jitter_seconds
                    if payload.poll_jitter_seconds is not None
                    else base_settings.poll_jitter_seconds
                ),
            )
        except ValueError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        return {"target": target}

    @app.patch("/api/v1/targets/{target_id}")
    def update_target(target_id: int, payload: TargetUpdate) -> dict[str, Any]:
        changes = payload.model_dump(exclude={"version"}, exclude_none=True)
        try:
            target = database.update_target(
                target_id,
                changes,
                expected_version=payload.version,
            )
        except KeyError as exc:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "감시 대상을 찾을 수 없습니다"
            ) from exc
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        return {"target": target}

    @app.delete("/api/v1/targets/{target_id}")
    def delete_target(target_id: int, payload: TargetDelete) -> dict[str, Any]:
        try:
            return database.delete_target(
                target_id,
                expected_version=payload.version,
            )
        except KeyError as exc:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "감시 대상을 찾을 수 없습니다",
            ) from exc

    @app.post(
        "/api/v1/targets/{target_id}/refresh", status_code=status.HTTP_202_ACCEPTED
    )
    def refresh_target(target_id: int) -> dict[str, Any]:
        try:
            target = database.request_refresh(target_id)
        except KeyError as exc:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "감시 대상을 찾을 수 없습니다"
            ) from exc
        return {"target": target, "queued": True}

    @app.get("/api/v1/targets/{target_id}/screenings")
    def target_screenings(target_id: int) -> dict[str, Any]:
        if database.get_target(target_id) is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "감시 대상을 찾을 수 없습니다"
            )
        return {
            "screenings": database.list_screenings(
                target_id,
                include_history=True,
            )
        }

    @app.put("/api/v1/screenings/{screening_id}/watch")
    def set_screening_watch(
        screening_id: int,
        payload: WatchUpdate,
    ) -> dict[str, Any]:
        try:
            watch = database.set_watch(
                screening_id,
                payload.enabled,
                payload.seat_change_threshold,
            )
        except KeyError as exc:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "상영 회차를 찾을 수 없습니다"
            ) from exc
        return {"watch": watch}

    def _seat_screening(screening_id: int) -> dict[str, Any]:
        record = database.get_screening(screening_id)
        if record is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "회차를 찾을 수 없습니다")
        return record

    def _seat_map(record: Mapping[str, Any]) -> list[dict[str, Any]]:
        screening = {**record["screening"], "company_code": record["company_code"]}
        return fetch_seat_map(base_settings, screening, megabox=megabox, cgv=cgv)[
            "seats"
        ]

    @app.get("/api/v1/screenings/{screening_id}/seat-map")
    def screening_seat_map(screening_id: int) -> dict[str, Any]:
        record = _seat_screening(screening_id)
        return {
            "screening": record["screening"],
            "seats": _seat_map(record),
            "preference": database.get_seat_preference(screening_id),
        }

    @app.put("/api/v1/screenings/{screening_id}/seat-preference")
    def set_seat_preference(
        screening_id: int,
        payload: SeatPreferenceUpdate,
    ) -> dict[str, Any]:
        record = _seat_screening(screening_id)
        if not payload.seat_ids:
            database.set_seat_preference(screening_id, [])
            return {"preference": None}
        # Resolve the ids against the live map so only real seats are stored,
        # and remember which are open now so only later openings alert.
        seats = _seat_map(record)
        by_id = {seat["id"]: seat for seat in seats}
        unknown = [seat_id for seat_id in payload.seat_ids if seat_id not in by_id]
        if unknown:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "좌석 배치가 바뀌었습니다. 좌석을 다시 선택하세요",
            )
        chosen = [by_id[seat_id] for seat_id in payload.seat_ids]
        preference = database.set_seat_preference(
            screening_id,
            chosen,
            min_consecutive=payload.min_consecutive,
            ticket_count=payload.ticket_count,
            matched=preferred_free_seats(
                seats, payload.seat_ids, payload.min_consecutive
            ),
            free_seats=int(record["screening"].get("free_seats") or 0),
        )
        return {"preference": preference}

    @app.put("/api/v1/targets/{target_id}/watches")
    def set_target_watch_thresholds(
        target_id: int,
        payload: BulkWatchThresholdUpdate,
    ) -> dict[str, Any]:
        try:
            result = database.set_watched_thresholds(
                target_id,
                payload.seat_change_threshold,
            )
        except KeyError as exc:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "감시 대상을 찾을 수 없습니다",
            ) from exc
        return {"bulk_watch_update": result}

    @app.put("/api/v1/web-push/subscription")
    def save_web_push_subscription(
        payload: WebPushSubscriptionUpdate,
        request: Request,
    ) -> dict[str, Any]:
        subscription = database.save_web_push_subscription(
            endpoint=payload.endpoint,
            p256dh=payload.keys.p256dh,
            auth=payload.keys.auth,
            expiration_time_ms=payload.expiration_time,
            user_agent=request.headers.get("user-agent", ""),
            reactivate=payload.reactivate,
        )
        return {
            "subscription": subscription,
            "web_push": database.web_push_status(),
        }

    @app.delete("/api/v1/web-push/subscription")
    def delete_web_push_subscription(
        payload: WebPushSubscriptionReference,
    ) -> dict[str, Any]:
        removed = database.delete_web_push_subscription(payload.endpoint)
        return {
            "removed": removed,
            "web_push": database.web_push_status(),
        }

    @app.post("/api/v1/web-push/test")
    def test_web_push_subscription(
        payload: WebPushSubscriptionReference,
    ) -> dict[str, Any]:
        subscription = database.get_web_push_subscription(payload.endpoint)
        if subscription is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "이 기기의 브라우저 알림 구독을 찾을 수 없습니다",
            )
        vapid = database.get_web_push_vapid(include_private=True)
        client = WebPushClient(
            str(vapid["private_key"]),
            configured.public_origin,
            base_settings.request_timeout_seconds,
        )
        try:
            client.send(
                {
                    "endpoint": subscription["endpoint"],
                    "keys": subscription["keys"],
                },
                {
                    "title": "MovieMax 브라우저 알림",
                    "body": "이 기기로 잔여석 증가 알림을 받을 수 있습니다.",
                    "tag": "moviemax-web-push-test",
                    "url": configured.public_origin,
                },
            )
        except WebPushError as exc:
            if exc.expired:
                database.delete_web_push_subscription_by_id(int(subscription["id"]))
            elif not exc.retryable and exc.status_code in {None, 400, 401, 403}:
                database.disable_web_push_subscription_by_id(
                    int(subscription["id"]),
                    f"{type(exc).__name__}: {exc}",
                )
                raise WebPushError(
                    "브라우저 Push 구독이 영구적으로 거부되어 재구독이 필요합니다",
                    expired=True,
                    status_code=exc.status_code,
                ) from exc
            raise
        return {"sent": True}

    @app.put("/api/v1/telegram")
    def save_telegram(payload: TelegramUpdate) -> dict[str, Any]:
        previous_bot_id = database.get_metadata("telegram_bot_id")
        previous_username = database.get_metadata("telegram_bot_username")
        username: str | None = None
        bot_id: str | None = None
        if payload.bot_token:
            info = TelegramClient(
                payload.bot_token,
                timeout=base_settings.request_timeout_seconds,
            ).bot_info()
            username = info["username"]
            bot_id = info["id"]
        try:
            database.save_telegram_config(
                bot_token=payload.bot_token,
                chat_id=payload.chat_id,
                enabled=payload.enabled,
                expected_version=payload.version,
            )
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        if bot_id is not None:
            bot_changed = (
                previous_bot_id is not None and previous_bot_id != bot_id
            ) or (
                previous_bot_id is None
                and previous_username is not None
                and username is not None
                and previous_username != username
            )
            if bot_changed:
                database.clear_telegram_chat_candidates()
            database.set_metadata("telegram_bot_id", bot_id)
        if username is not None:
            database.set_metadata("telegram_bot_username", username)
        return {"telegram": _telegram_public(database)}

    @app.post("/api/v1/telegram/chats")
    def telegram_chats(payload: TelegramCandidateRequest) -> dict[str, Any]:
        token = payload.bot_token
        if not token:
            token = str(_get_configured_telegram(database)["bot_token"])
        client = TelegramClient(
            token,
            timeout=base_settings.request_timeout_seconds,
        )
        chats = database.save_telegram_chat_candidates(client.chat_candidates())
        return {
            "chats": chats,
            "users": [chat for chat in chats if chat["type"] == "private"],
        }

    @app.post("/api/v1/telegram/test")
    def telegram_test() -> dict[str, bool]:
        telegram = _get_configured_telegram(database)
        if not telegram["enabled"]:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "Telegram 알림이 비활성화되어 있습니다"
            )
        TelegramClient(
            str(telegram["bot_token"]),
            str(telegram["chat_id"]),
            base_settings.request_timeout_seconds,
        ).send_message("✅ MovieMax 관리자 콘솔의 Telegram 연결이 정상입니다.")
        return {"sent": True}

    @app.post("/api/v1/outbox/requeue-dead")
    def requeue_dead() -> dict[str, int]:
        return {"requeued": database.requeue_dead()}

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(
            _ASSETS / "index.html",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/activity")
    def activity_page() -> FileResponse:
        return FileResponse(
            _ASSETS / "index.html",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/booking", include_in_schema=False)
    def booking_redirect(
        request: Request,
        url: str = Query(min_length=1, max_length=2048),
    ) -> RedirectResponse:
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").rstrip(".").lower()
        if (
            parsed.scheme != "https"
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or not any(
                hostname == domain or hostname.endswith(f".{domain}")
                for domain in ("cgv.co.kr", "megabox.co.kr")
            )
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "허용되지 않은 예매 주소입니다",
            )
        if _MOBILE_USER_AGENT.search(request.headers.get("user-agent", "")):
            url = mobile_booking_url(url)
        return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)

    @app.get("/service-worker.js", include_in_schema=False)
    def service_worker() -> FileResponse:
        return FileResponse(
            _ASSETS / "service-worker.js",
            media_type="application/javascript",
            headers={
                "Cache-Control": "no-cache",
                "Service-Worker-Allowed": "/",
            },
        )

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def web_manifest() -> FileResponse:
        return FileResponse(
            _ASSETS / "manifest.webmanifest",
            media_type="application/manifest+json",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    app.mount(
        "/assets",
        StaticFiles(directory=_ASSETS),
        name="assets",
    )
    return app


def run_console_web(settings: ConsoleSettings) -> None:
    app = create_app(settings)
    WorkerWatchdog(
        app.state.store,
        timeout=settings.base_cgv_settings.request_timeout_seconds,
    ).start()
    uvicorn.run(
        app,
        host=settings.web_host,
        port=settings.web_port,
        access_log=False,
        proxy_headers=False,
        server_header=False,
    )


def console_web_health(settings: ConsoleSettings) -> dict[str, Any]:
    with urlopen(
        f"http://127.0.0.1:{settings.web_port}/healthz",
        timeout=5,
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"Console web returned HTTP {response.status}")
        body = json.loads(response.read().decode("utf-8"))
    if body.get("status") != "ok":
        raise RuntimeError("Console web health response is invalid")
    return body
