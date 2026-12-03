from __future__ import annotations

import html
import time
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any
from urllib.parse import urlencode

from curl_cffi import requests

from moviemax.config import Settings
from moviemax.models import Screening

MEGABOX_COMPANY_CODE = "MEGABOX"
MEGABOX_BASE_URL = "https://m.megabox.co.kr"
_BOOKING_LIST_PATH = "/on/oh/ohb/SimpleBooking/selectBokdList.do"
_SEAT_PREVIEW_PATH = "/on/oh/ohb/SimpleBooking/selectSeatPreviewInfo.do"
# GERN_SELL is an ordinary open seat; SCT01 is an open special seat such as a
# wheelchair space. SCT04 and anything unknown is treated as taken.
_FREE_SEAT_STATUSES = {"GERN_SELL", "SCT01"}
ADULT_TICKET_KIND = "TKA"
MAX_TICKET_COUNT = 8
_SELL_CHANNEL = "MOBILEWEB"


class MegaboxError(RuntimeError):
    """Raised when Megabox data cannot be retrieved or validated."""


def is_megabox(company_code: Any) -> bool:
    return str(company_code or "").strip().upper() == MEGABOX_COMPANY_CODE


def _text(value: Any) -> str:
    # Megabox HTML-escapes parentheses and ampersands inside JSON strings.
    return html.unescape(str(value or "")).strip()


def _required(row: Mapping[str, Any], field: str, context: str) -> str:
    value = _text(row.get(field))
    if not value:
        raise MegaboxError(f"Megabox {context} is missing {field}")
    return value


def _validated_date(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if len(text) != 8 or not text.isdigit():
        raise MegaboxError(f"Megabox returned an invalid {field}")
    try:
        date.fromisoformat(f"{text[:4]}-{text[4:6]}-{text[6:8]}")
    except ValueError as exc:
        raise MegaboxError(f"Megabox returned an invalid {field}") from exc
    return text


def _clock(value: Any, field: str) -> str:
    """Convert Megabox ``HH:MM`` (hours may exceed 23) to the ``HHMM`` form."""
    text = str(value or "").strip().replace(":", "")
    if len(text) != 4 or not text.isdigit():
        raise MegaboxError(f"Megabox returned an invalid {field}")
    return text


def _non_negative_int(value: Any, field: str) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise MegaboxError(f"Megabox returned an invalid {field}") from exc
    if result < 0:
        raise MegaboxError(f"Megabox returned a negative {field}")
    return result


def movie_key(row: Mapping[str, Any]) -> str:
    """Megabox gives each format its own movieNo; group by the parent title."""
    return _text(row.get("rpstMovieNo")) or _text(row.get("movieNo"))


def movie_title(row: Mapping[str, Any]) -> str:
    return _text(row.get("rpstMovieNm")) or _text(row.get("movieNm"))


def booking_url(play_schedule_no: str, ticket_count: int = 0) -> str:
    """Open the seat map of one screening, optionally with adults preselected."""
    params = {"playSchdlNo": play_schedule_no}
    if 0 < ticket_count <= MAX_TICKET_COUNT:
        params["preTikcetKind"] = f"{ADULT_TICKET_KIND} : {ticket_count},"
    return f"{MEGABOX_BASE_URL}/booking/seat?{urlencode(params)}"


def preferred_free_seats(
    seats: Sequence[Mapping[str, Any]],
    preferred_ids: Sequence[str],
    min_consecutive: int = 1,
) -> list[dict[str, Any]]:
    """Return the chosen seats that are open and satisfy the run-length rule.

    With ``min_consecutive`` above one, only open chosen seats that sit next to
    each other in the same row, in runs at least that long, count.
    """
    by_id = {str(seat["id"]): seat for seat in seats}
    free = [
        dict(by_id[seat_id])
        for seat_id in dict.fromkeys(str(value) for value in preferred_ids)
        if seat_id in by_id and by_id[seat_id].get("free")
    ]
    free.sort(key=lambda seat: (int(seat["y"]), int(seat["x"])))
    if min_consecutive <= 1:
        return free
    matched: list[dict[str, Any]] = []
    run: list[dict[str, Any]] = []
    for seat in free:
        previous = run[-1] if run else None
        adjacent = (
            previous is not None
            and int(previous["y"]) == int(seat["y"])
            and int(seat["x"]) == int(previous["x"]) + int(previous.get("width") or 1)
        )
        if not adjacent:
            if len(run) >= min_consecutive:
                matched.extend(run)
            run = []
        run.append(seat)
    if len(run) >= min_consecutive:
        matched.extend(run)
    return matched


class MegaboxClient:
    def __init__(self, settings: Settings, session: Any | None = None) -> None:
        self.settings = settings
        self.session = session or requests.Session(
            impersonate=settings.cgv_impersonate,
            headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Accept-Language": "ko-KR",
                "Referer": f"{MEGABOX_BASE_URL}/booking/theater",
                "X-Requested-With": "XMLHttpRequest",
            },
        )

    def _post(
        self,
        body: Mapping[str, Any],
        path: str = _BOOKING_LIST_PATH,
    ) -> dict[str, Any]:
        try:
            response = self.session.post(
                f"{MEGABOX_BASE_URL}{path}",
                json={**body, "sellChnlCd": _SELL_CHANNEL},
                timeout=self.settings.request_timeout_seconds,
            )
        except Exception as exc:  # curl-cffi exposes multiple transport exception types
            raise MegaboxError(
                f"Megabox request failed ({type(exc).__name__})"
            ) from exc
        if int(response.status_code) != 200:
            raise MegaboxError(f"Megabox returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except Exception as exc:
            raise MegaboxError("Megabox returned invalid JSON") from exc
        if not isinstance(payload, Mapping):
            raise MegaboxError("Megabox returned an invalid response object")
        if payload.get("statCd", 0) not in (0, "0", None):
            message = _text(payload.get("msg")) or "unknown Megabox error"
            raise MegaboxError(f"Megabox API error: {message}")
        return dict(payload)

    @staticmethod
    def _rows(payload: Mapping[str, Any], field: str) -> list[dict[str, Any]]:
        value = payload.get(field)
        if value is None:
            return []
        if not isinstance(value, Sequence) or isinstance(
            value, (str, bytes, bytearray)
        ):
            raise MegaboxError(f"Megabox {field} is not a list")
        rows: list[dict[str, Any]] = []
        for index, item in enumerate(value):
            if not isinstance(item, Mapping):
                raise MegaboxError(f"Megabox {field} row {index} is not an object")
            rows.append(dict(item))
        return rows

    def get_regions_and_sites(self) -> list[dict[str, Any]]:
        payload = self._post({"menuId": "M-RE-TH-01"})
        regions: dict[str, dict[str, Any]] = {}
        for index, row in enumerate(self._rows(payload, "branchList")):
            context = f"branch row {index}"
            region_code = _required(row, "areaCd", context)
            region = regions.setdefault(
                region_code,
                {
                    "region_code": region_code,
                    "region_name": _required(row, "areaCdNm", context),
                    "sites": [],
                },
            )
            unavailable = str(row.get("brchBokdUnableAt") or "").upper() == "Y"
            region["sites"].append(
                {
                    "site_no": _required(row, "brchNo", context),
                    "site_name": _required(row, "brchNm", context),
                    "operation_status": "예매불가" if unavailable else "운영중",
                }
            )
        return list(regions.values())

    def get_site_schedule(
        self,
        site_no: str,
        play_date: str = "",
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Return the branch's bookable dates and its schedule rows.

        Without ``play_date`` Megabox answers with its default (first) date.
        """
        body: dict[str, Any] = {
            "menuId": "M-RE-TH-02",
            "sortMthd": "3",
            "flag": "BRANCH",
            "brchNo1": site_no,
            "spclbCdGroup": None,
        }
        if play_date:
            body["playDe"] = _validated_date(play_date, "playDe")
        payload = self._post(body)
        dates = sorted(
            {
                _validated_date(row.get("playDe"), "playDe")
                for row in self._rows(payload, "playDateList")
            }
        )
        return dates, self._rows(payload, "scheduleList")

    def get_site_rows_by_date(self, site_no: str) -> dict[str, list[dict[str, Any]]]:
        """Fetch every bookable date of a branch, one request per date."""
        dates, first_rows = self.get_site_schedule(site_no)
        rows_by_date: dict[str, list[dict[str, Any]]] = {}
        for play_date in dates:
            matching = [
                row for row in first_rows if str(row.get("playDe") or "") == play_date
            ]
            if matching:
                rows_by_date[play_date] = matching
                continue
            if self.settings.request_gap_seconds:
                time.sleep(self.settings.request_gap_seconds)
            _dates, rows = self.get_site_schedule(site_no, play_date)
            rows_by_date[play_date] = [
                row for row in rows if str(row.get("playDe") or "") == play_date
            ]
        return rows_by_date

    def parse_screening(self, row: Mapping[str, Any], *, index: int = 0) -> Screening:
        context = f"schedule row {index}"
        site_no = _required(row, "brchNo", context)
        play_date = _validated_date(row.get("playDe"), f"{context} playDe")
        bookable = str(row.get("bokdAbleAt") or "").strip().upper()
        if bookable not in {"Y", "N"}:
            raise MegaboxError(f"Megabox {context} has an invalid bokdAbleAt")
        return Screening(
            company_code=MEGABOX_COMPANY_CODE,
            site_no=site_no,
            site_name=_required(row, "brchNm", context),
            movie_no=movie_key(row) or _required(row, "movieNo", context),
            movie_name=movie_title(row) or _required(row, "movieNm", context),
            screening_date=play_date,
            screen_no=_required(row, "theabNo", context),
            screen_name=_text(row.get("theabExpoNm")) or "상영관",
            sequence=_required(row, "playSchdlNo", context),
            start_time=_clock(row.get("playStartTime"), f"{context} playStartTime"),
            end_time=_clock(row.get("playEndTime"), f"{context} playEndTime"),
            format_name=_required(row, "playKindNm", context),
            screen_grade_code=_text(row.get("theabKindCd")),
            total_seats=_non_negative_int(row.get("totSeatCnt"), "totSeatCnt"),
            free_seats=_non_negative_int(row.get("restSeatCnt"), "restSeatCnt"),
            control_yn="N" if bookable == "Y" else "Y",
            booking_url=booking_url(_required(row, "playSchdlNo", context)),
        )

    def parse_movie_rows(
        self,
        movie_no: str,
        rows: Sequence[Mapping[str, Any]],
        format_code: str = "",
    ) -> list[Screening]:
        """Parse one movie's rows, optionally limited to one ``playKindCd``."""
        screenings = [
            self.parse_screening(row, index=index)
            for index, row in enumerate(rows)
            if movie_key(row) == movie_no
            and (not format_code or _text(row.get("playKindCd")) == format_code)
        ]
        return sorted(
            screenings,
            key=lambda item: (item.screening_date, item.start_time, item.sequence),
        )

    def get_site_movies(self, site_no: str) -> list[dict[str, Any]]:
        movies: dict[str, dict[str, Any]] = {}
        for play_date, rows in self.get_site_rows_by_date(site_no).items():
            for index, row in enumerate(rows):
                context = f"schedule row {index}"
                movie_no = movie_key(row) or _required(row, "movieNo", context)
                entry = movies.setdefault(
                    movie_no,
                    {
                        "movie_no": movie_no,
                        "movie_name": movie_title(row)
                        or _required(row, "movieNm", context),
                        "screen_names": set(),
                        "dates": set(),
                        "screening_count": 0,
                        "formats": {},
                    },
                )
                screen_name = _text(row.get("theabExpoNm")) or "상영관"
                format_code = _required(row, "playKindCd", context)
                format_entry = entry["formats"].setdefault(
                    format_code,
                    {
                        "format_code": format_code,
                        "format_name": _required(row, "playKindNm", context),
                        "screen_names": set(),
                        "dates": set(),
                        "screening_count": 0,
                    },
                )
                for bucket in (entry, format_entry):
                    bucket["screen_names"].add(screen_name)
                    bucket["dates"].add(play_date)
                    bucket["screening_count"] += 1
        return sorted(
            (
                {
                    **entry,
                    "screen_names": sorted(entry["screen_names"]),
                    "dates": sorted(entry["dates"]),
                    "formats": sorted(
                        (
                            {
                                **item,
                                "screen_names": sorted(item["screen_names"]),
                                "dates": sorted(item["dates"]),
                            }
                            for item in entry["formats"].values()
                        ),
                        key=lambda item: (-item["screening_count"], item["format_name"]),
                    ),
                }
                for entry in movies.values()
            ),
            key=lambda item: (item["movie_name"], item["movie_no"]),
        )

    def get_seat_map(self, play_schedule_no: str) -> dict[str, Any]:
        """Return every seat of one screening with its position and status."""
        payload = self._post(
            {"mobileAt": "Y", "playSchdlNo": play_schedule_no},
            _SEAT_PREVIEW_PATH,
        )
        info = payload.get("seatPreviewInfo")
        if not isinstance(info, Mapping):
            raise MegaboxError("Megabox seat map is missing seatPreviewInfo")
        seats = []
        for index, row in enumerate(self._rows(info, "seatListSD01")):
            context = f"seat row {index}"
            row_name = _required(row, "rowNm", context)
            seats.append(
                {
                    "id": _required(row, "seatUniqNo", context),
                    "label": f"{row_name}{_text(row.get('seatNo'))}",
                    "row": row_name,
                    "x": _non_negative_int(row.get("horzCoorVal"), "horzCoorVal"),
                    "y": _non_negative_int(row.get("vertCoorVal"), "vertCoorVal"),
                    "width": max(1, int(row.get("horzSizeRt") or 1)),
                    "free": _text(row.get("seatStatCd")) in _FREE_SEAT_STATUSES,
                    "special": _text(row.get("seatClassCd")) not in {"", "GERN_CLS"},
                    "note": _text(row.get("seatNotiMsg")),
                }
            )
        if not seats:
            raise MegaboxError("Megabox seat map has no seats")
        return {"play_schedule_no": play_schedule_no, "seats": seats}

    def fetch_movie(
        self,
        site_no: str,
        movie_no: str,
        format_code: str = "",
    ) -> list[Screening]:
        return [
            screening
            for rows in self.get_site_rows_by_date(site_no).values()
            for screening in self.parse_movie_rows(movie_no, rows, format_code)
        ]
