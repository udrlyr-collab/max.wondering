from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from moviemax.config import Settings
from moviemax.console_web import create_app
from moviemax.megabox import MegaboxClient, MegaboxError
from moviemax.models import OutboxEvent
from moviemax.telegram import render_event_messages
from tests.test_console_web import console_context, mutation_headers  # noqa: F401
from tests.test_console_worker import worker_context  # noqa: F401

FIXTURES = Path(__file__).parent / "fixtures"


def schedule_payload() -> dict[str, Any]:
    return json.loads((FIXTURES / "megabox_schedule.json").read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code

    def json(self) -> dict[str, Any]:
        return self.payload


class FakeMegaboxSession:
    """Serve the fixture rows of the requested date; default to the last date."""

    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.payload = payload or schedule_payload()
        self.bodies: list[dict[str, Any]] = []

    def post(self, _url: str, *, json: dict[str, Any], **_kwargs: Any) -> FakeResponse:
        self.bodies.append(json)
        if json.get("menuId") == "M-RE-TH-01":
            return FakeResponse(
                {
                    "statCd": 0,
                    "branchList": [
                        {
                            "areaCd": "10",
                            "areaCdNm": "서울",
                            "brchNo": "1581",
                            "brchNm": "목동",
                            "brchBokdUnableAt": "N",
                        },
                        {
                            "areaCd": "10",
                            "areaCdNm": "서울",
                            "brchNo": "0102",
                            "brchNm": "상봉",
                            "brchBokdUnableAt": "Y",
                        },
                    ],
                }
            )
        play_date = json.get("playDe") or "20261216"
        return FakeResponse(
            {
                **self.payload,
                "scheduleList": [
                    row
                    for row in self.payload["scheduleList"]
                    if row["playDe"] == play_date
                ],
            }
        )


def megabox_client(session: FakeMegaboxSession | None = None) -> MegaboxClient:
    return MegaboxClient(Settings(request_gap_seconds=0), session or FakeMegaboxSession())


def test_regions_group_branches_and_flag_unbookable_sites() -> None:
    regions = megabox_client().get_regions_and_sites()

    assert regions == [
        {
            "region_code": "10",
            "region_name": "서울",
            "sites": [
                {"site_no": "1581", "site_name": "목동", "operation_status": "운영중"},
                {"site_no": "0102", "site_name": "상봉", "operation_status": "예매불가"},
            ],
        }
    ]


def test_movie_lists_every_screen_under_the_representative_title() -> None:
    session = FakeMegaboxSession()
    movies = megabox_client(session).get_site_movies("1581")

    avengers = next(movie for movie in movies if movie["movie_no"] == "26078700")
    assert avengers["movie_name"] == "어벤져스: 둠스데이"
    assert avengers["screen_names"] == ["3관 [Laser]", "DOLBY VISION+ATMOS"]
    assert avengers["screening_count"] == 4
    assert avengers["dates"] == ["20261216"]
    # The default response covers 20261216; only 20261215 needs a second request.
    assert [body.get("playDe") for body in session.bodies] == [None, "20261215"]


def test_screenings_parse_seats_times_and_booking_state() -> None:
    screenings = megabox_client().fetch_movie("1581", "26078700")

    by_time = {item.start_time: item for item in screenings}
    assert sorted(by_time) == ["0800", "1000", "1300", "2500"]
    dolby = by_time["1000"]
    assert dolby.company_code == "MEGABOX"
    assert dolby.site_name == "목동"
    assert dolby.screen_name == "DOLBY VISION+ATMOS"
    assert dolby.format_name == "2D Infinity Vision DVA(자막)"
    assert dolby.sequence == "2612161581041"
    assert (dolby.free_seats, dolby.total_seats) == (3, 318)
    assert dolby.end_time == "1240"
    assert dolby.is_sale_open
    assert dolby.booking_url == (
        "https://www.megabox.co.kr/booking/seat?playSchdlNo=2612161581041"
    )


def test_invalid_responses_raise_megabox_errors() -> None:
    payload = schedule_payload()
    payload["scheduleList"][0]["restSeatCnt"] = -1
    with pytest.raises(MegaboxError, match="negative"):
        megabox_client(FakeMegaboxSession(payload)).fetch_movie("1581", "26078700")

    class FailingSession:
        def post(self, *_args: Any, **_kwargs: Any) -> FakeResponse:
            return FakeResponse({}, status_code=403)

    with pytest.raises(MegaboxError, match="HTTP 403"):
        MegaboxClient(Settings(), FailingSession()).get_regions_and_sites()


def test_console_creates_megabox_branch_movie_targets(console_context) -> None:  # noqa: F811
    settings, store, catalog, _client = console_context
    app = create_app(
        settings,
        store=store,
        catalog_client=catalog,
        megabox_client=megabox_client(),
    )
    with TestClient(app) as client:
        regions = client.get("/api/v1/megabox/sites").json()["regions"]
        assert regions[0]["sites"][0] == {
            "site_no": "1581",
            "site_name": "목동",
            "status": "운영중",
        }
        movies = client.get("/api/v1/megabox/sites/1581/movies").json()["movies"]
        assert {movie["movie_no"] for movie in movies} == {"26078700", "26074000"}

        created = client.post(
            "/api/v1/targets",
            json={
                "chain": "megabox",
                "site_no": "1581",
                "site_name": "목동",
                "movie_no": "26078700",
                "movie_name": "어벤져스: 둠스데이",
            },
            headers=mutation_headers(settings),
        )
        assert created.status_code == 201
        target = created.json()["target"]
        assert target["company_code"] == "MEGABOX"
        assert target["format_keyword"] == "전체 포맷"
        assert target["auto_track_new"] is False

        missing_format = client.post(
            "/api/v1/targets",
            json={
                "site_no": "0013",
                "site_name": "용산아이파크몰",
                "movie_no": "30001323",
                "movie_name": "오디세이",
            },
            headers=mutation_headers(settings),
        )
        assert missing_format.status_code == 422

        redirect = client.get(
            "/booking",
            params={"url": "https://m.megabox.co.kr/booking/theater?brchNo=1581"},
            follow_redirects=False,
        )
        assert redirect.status_code == 303


def test_worker_polls_megabox_targets_and_tracks_seat_changes(
    worker_context,  # noqa: F811
    monkeypatch,
) -> None:
    _settings, _base_settings, store, worker = worker_context
    session = FakeMegaboxSession()
    monkeypatch.setattr(
        "moviemax.console_worker.MegaboxClient",
        lambda settings: MegaboxClient(settings, session),
    )
    target = store.create_target(
        company_code="MEGABOX",
        site_no="1581",
        site_name="목동",
        movie_no="26078700",
        movie_name="어벤져스: 둠스데이",
        format_keyword="전체 상영관",
    )

    summary = worker.process_target(target)
    assert summary is not None
    assert summary["screening_count"] == 4
    screenings = store.list_screenings(target["id"])
    dolby = next(item for item in screenings if item["start_time"] == "1000")
    store.set_watch(dolby["id"], enabled=True)

    for row in session.payload["scheduleList"]:
        if row["playSchdlNo"] == "2612161581041":
            row["restSeatCnt"] = 7
    target = store.get_target(target["id"])
    assert target is not None
    summary = worker.process_target(target)
    assert summary is not None
    assert summary["seat_increase_count"] == 1

    events = store.pending_events(limit=10)
    seat_event = next(event for event in events if event.kind == "seat_increases")
    message = "\n".join(render_event_messages(seat_event))
    assert "메가박스 잔여석 증가 감지" in message
    assert "메가박스 목동" in message


def test_telegram_keeps_cgv_label_for_cgv_events() -> None:
    event = OutboxEvent(
        id=1,
        event_key="k",
        kind="new_screenings",
        payload={
            "screenings": [
                {
                    "company_code": "A420",
                    "site_no": "0013",
                    "site_name": "용산아이파크몰",
                    "movie_no": "1",
                    "movie_name": "오디세이",
                    "screening_date": "20260810",
                    "screen_no": "1",
                    "screen_name": "IMAX관",
                    "sequence": "1",
                    "start_time": "1000",
                    "end_time": "1200",
                    "format_name": "IMAX",
                    "screen_grade_code": "",
                    "total_seats": 10,
                    "free_seats": 5,
                    "control_yn": "N",
                    "booking_url": "https://cgv.co.kr/",
                }
            ]
        },
        attempts=0,
        delivered_parts=0,
    )
    assert "CGV 새 예매 회차 감지" in render_event_messages(event)[0]


def test_worker_shares_branch_requests_across_megabox_targets(
    worker_context,  # noqa: F811
    monkeypatch,
) -> None:
    _settings, _base_settings, store, worker = worker_context
    session = FakeMegaboxSession()
    monkeypatch.setattr(
        "moviemax.console_worker.MegaboxClient",
        lambda settings: MegaboxClient(settings, session),
    )
    targets = [
        store.create_target(
            company_code="MEGABOX",
            site_no="1581",
            site_name="목동",
            movie_no=movie_no,
            movie_name=movie_no,
            format_keyword="전체 상영관",
        )
        for movie_no in ("26078700", "26074000")
    ]

    result = worker.fetch_targets(targets)

    assert len(result[targets[0]["id"]]) == 4
    assert [item.start_time for item in result[targets[1]["id"]]] == ["0700"]
    assert len(session.bodies) == 2


def test_movies_expose_formats_and_targets_can_filter_one_format() -> None:
    client = megabox_client()
    avengers = next(
        movie for movie in client.get_site_movies("1581") if movie["movie_no"] == "26078700"
    )

    formats = {item["format_code"]: item for item in avengers["formats"]}
    assert formats["MK56"]["format_name"] == "2D Infinity Vision DVA(자막)"
    assert formats["MK56"]["screen_names"] == ["DOLBY VISION+ATMOS"]
    assert formats["MK56"]["screening_count"] == 3
    assert formats["MK01"]["screen_names"] == ["3관 [Laser]"]

    dolby_only = client.fetch_movie("1581", "26078700", "MK56")
    assert [item.start_time for item in dolby_only] == ["1000", "1300", "2500"]
    assert {item.screen_name for item in dolby_only} == {"DOLBY VISION+ATMOS"}
