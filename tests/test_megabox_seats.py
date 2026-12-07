from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from moviemax.cgv import CgvClient
from moviemax.config import Settings
from moviemax.console_web import create_app
from moviemax.megabox import MegaboxClient, booking_url, mobile_booking_url
from moviemax.seats import preferred_free_seats
from moviemax.telegram import render_event_messages
from moviemax.web_push import render_web_push_payload
from tests.test_console_store import screening as cgv_screening
from tests.test_console_web import console_context, mutation_headers  # noqa: F401
from tests.test_console_worker import worker_context  # noqa: F401
from tests.test_megabox import FakeMegaboxSession, FakeResponse, megabox_client

FIXTURES = Path(__file__).parent / "fixtures"


def seat(seat_id: str, x: int, y: int, *, free: bool) -> dict[str, Any]:
    return {"id": seat_id, "label": seat_id, "x": x, "y": y, "width": 1, "free": free}


SEATS = [
    seat("F1", 1, 6, free=True),
    seat("F2", 2, 6, free=True),
    seat("F3", 3, 6, free=False),
    seat("F4", 4, 6, free=True),
    seat("G1", 1, 7, free=True),
]


def labels(seats: list[dict[str, Any]]) -> list[str]:
    return [str(item["label"]) for item in seats]


def test_preferred_free_seats_honours_consecutive_runs() -> None:
    chosen = ["F1", "F2", "F3", "F4", "G1"]
    assert labels(preferred_free_seats(SEATS, chosen)) == ["F1", "F2", "F4", "G1"]
    assert labels(preferred_free_seats(SEATS, chosen, 2)) == ["F1", "F2"]
    assert preferred_free_seats(SEATS, chosen, 3) == []
    assert preferred_free_seats(SEATS, ["F3", "missing"]) == []


def test_seat_map_parses_status_and_special_seats() -> None:
    class SeatSession:
        def post(
            self, url: str, *, json: dict[str, Any], **_kwargs: Any
        ) -> FakeResponse:
            assert url.endswith("selectSeatPreviewInfo.do")
            assert json["playSchdlNo"] == "2612161581041"
            base = {"rowNm": "A", "vertCoorVal": 1, "horzSizeRt": 1}
            rows = [
                ("1", 3, "GERN_SELL", "GERN_CLS"),
                ("2", 4, "SCT04", "GERN_CLS"),
                ("3", 16, "SCT01", "DISABLED_CLS"),
            ]
            return FakeResponse(
                {
                    "statCd": 0,
                    "seatPreviewInfo": {
                        "seatListSD01": [
                            {
                                **base,
                                "seatUniqNo": uniq,
                                "seatNo": number,
                                "horzCoorVal": number,
                                "seatStatCd": status,
                                "seatClassCd": seat_class,
                            }
                            for uniq, number, status, seat_class in rows
                        ]
                    },
                }
            )

    seats = MegaboxClient(Settings(), SeatSession()).get_seat_map("2612161581041")
    assert [(s["label"], s["free"], s["special"]) for s in seats["seats"]] == [
        ("A3", True, False),
        ("A4", False, False),
        ("A16", True, True),
    ]
    assert booking_url("2612161581041", 2) == (
        "https://www.megabox.co.kr/booking?playSchdlNo=2612161581041"
        "&preTikcetKind=TKA+%3A+2%2C"
    )


def test_chosen_seats_alert_only_when_they_open(
    worker_context,  # noqa: F811
    monkeypatch,
) -> None:
    _settings, _base_settings, store, worker = worker_context
    session = FakeMegaboxSession()
    seat_state = {"F7": False, "F8": False}
    seat_calls: list[str] = []

    def current_seats() -> list[dict[str, Any]]:
        return [
            seat("F7", 7, 6, free=seat_state["F7"]),
            seat("F8", 8, 6, free=seat_state["F8"]),
        ]

    def get_seat_map(_self: MegaboxClient, play_schedule_no: str) -> dict[str, Any]:
        seat_calls.append(play_schedule_no)
        return {"seats": current_seats()}

    monkeypatch.setattr(MegaboxClient, "get_seat_map", get_seat_map)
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
        format_keyword="전체 포맷",
    )
    worker.process_target(target)
    dolby = next(
        item
        for item in store.list_screenings(target["id"])
        if item["start_time"] == "1000"
    )
    store.set_seat_preference(
        dolby["id"],
        current_seats(),
        min_consecutive=2,
        ticket_count=2,
        free_seats=dolby["free_seats"],
    )
    listed = next(
        item for item in store.list_screenings(target["id"]) if item["id"] == dolby["id"]
    )
    assert listed["seat_preference"]["min_consecutive"] == 2
    assert listed["watched"] is True

    def poll_with_free_seats(count: int) -> dict[str, Any]:
        for row in session.payload["scheduleList"]:
            if row["playSchdlNo"] == "2612161581041":
                row["restSeatCnt"] = count
        current = store.get_target(target["id"])
        assert current is not None
        summary = worker.process_target(current)
        assert summary is not None
        return summary

    # The first poll reads a baseline map to locate later openings.
    poll_with_free_seats(3)
    seat_calls.clear()

    # Count unchanged: the seat map is not fetched.
    assert poll_with_free_seats(3)["preferred_seat_alerts"] == 0
    assert seat_calls == []

    # One chosen seat opens but the rule needs two in a row: no alert, and the
    # generic seat-increase alert stays silent for this screening.
    seat_state["F7"] = True
    summary = poll_with_free_seats(4)
    assert summary["preferred_seat_alerts"] == 0
    assert summary["seat_increase_count"] == 0
    assert seat_calls == ["2612161581041"]

    seat_state["F8"] = True
    assert poll_with_free_seats(5)["preferred_seat_alerts"] == 1
    # The same open seats do not alert twice.
    assert poll_with_free_seats(6)["preferred_seat_alerts"] == 0

    event = next(
        item
        for item in store.pending_events(limit=20)
        if "preferred_seats" in item.payload
    )
    assert event.payload["preferred_seats"]["labels"] == ["F7", "F8"]
    message = render_event_messages(event)[0]
    assert "원하는 좌석 발생" in message
    assert "F7, F8" in message
    assert "preTikcetKind=TKA+%3A+2%2C" in message
    push = render_web_push_payload(event, fallback_url="https://max.wondering.kr")
    assert push["title"].startswith("원하는 좌석 F7, F8")


def test_seat_map_is_rechecked_periodically_without_count_changes(
    worker_context,  # noqa: F811
    monkeypatch,
) -> None:
    _settings, _base_settings, store, worker = worker_context
    session = FakeMegaboxSession()
    seat_calls: list[str] = []

    def get_seat_map(_self: MegaboxClient, play_schedule_no: str) -> dict[str, Any]:
        seat_calls.append(play_schedule_no)
        return {"seats": [seat("F7", 7, 6, free=False)]}

    monkeypatch.setattr(MegaboxClient, "get_seat_map", get_seat_map)
    monkeypatch.setattr(
        "moviemax.console_worker.MegaboxClient",
        lambda settings: MegaboxClient(settings, session),
    )
    target = store.create_target(
        company_code="MEGABOX",
        site_no="1581",
        site_name="목동",
        movie_no="26078700",
        movie_name="둠스데이",
        format_keyword="전체 포맷",
    )
    worker.process_target(target)
    dolby = next(
        item
        for item in store.list_screenings(target["id"])
        if item["start_time"] == "1000"
    )
    store.set_seat_preference(
        dolby["id"], [seat("F7", 7, 6, free=False)], free_seats=dolby["free_seats"]
    )
    for _ in range(5):
        current = store.get_target(target["id"])
        assert current is not None
        worker.process_target(current)
    assert seat_calls == ["2612161581041"]


def test_seat_preference_api_validates_against_live_map(
    console_context,  # noqa: F811
) -> None:
    settings, store, catalog, _client = console_context
    client_megabox = megabox_client()
    client_megabox.get_seat_map = lambda _no: {  # type: ignore[method-assign]
        "seats": [seat("F7", 7, 6, free=True), seat("F8", 8, 6, free=False)]
    }
    app = create_app(
        settings, store=store, catalog_client=catalog, megabox_client=client_megabox
    )
    target = store.create_target(
        company_code="MEGABOX",
        site_no="1581",
        site_name="목동",
        movie_no="26078700",
        movie_name="어벤져스: 둠스데이",
        format_keyword="전체 포맷",
    )
    store.apply_snapshot(
        target["id"],
        target["version"],
        client_megabox.fetch_movie("1581", "26078700"),
    )
    screening_id = store.list_screenings(target["id"])[0]["id"]
    url = f"/api/v1/screenings/{screening_id}/seat-preference"
    with TestClient(app) as client:
        seat_map = client.get(f"/api/v1/screenings/{screening_id}/seat-map").json()
        assert [s["label"] for s in seat_map["seats"]] == ["F7", "F8"]

        bad = client.put(
            url, json={"seat_ids": ["Z9"]}, headers=mutation_headers(settings)
        )
        assert bad.status_code == 400

        saved = client.put(
            url,
            json={"seat_ids": ["F7", "F8"], "min_consecutive": 1, "ticket_count": 2},
            headers=mutation_headers(settings),
        )
        assert saved.status_code == 200
        # F7 was already open when saved, so it is the baseline, not an alert.
        assert saved.json()["preference"]["matched"] == ["F7"]
        assert store.list_screenings(target["id"])[0]["watched"] is True

        cleared = client.put(
            url, json={"seat_ids": []}, headers=mutation_headers(settings)
        )
        assert cleared.json() == {"preference": None}


class CgvSeatSession:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, *, params: dict[str, Any], **_kwargs: Any) -> FakeResponse:
        assert url.endswith("/api/v1/booking/searchIfSeatData")
        self.calls.append(dict(params))
        return FakeResponse(self.payload)


def cgv_seat_payload() -> dict[str, Any]:
    return json.loads((FIXTURES / "cgv_seat_map.json").read_text(encoding="utf-8"))


def test_cgv_seat_map_normalises_grid_and_flags_special_seats() -> None:
    session = CgvSeatSession(cgv_seat_payload())
    seats = CgvClient(Settings(), session).get_seat_map(
        "0013", "20261220", "003", "7"
    )["seats"]
    assert session.calls == [
        {
            "coCd": "A420",
            "siteNo": "0013",
            "scnYmd": "20261220",
            "scnsNo": "003",
            "scnSseq": "7",
        }
    ]
    by_label = {item["label"]: item for item in seats}
    # CGV seats span two coordinate units; they are scaled to one cell each.
    assert [(by_label[name]["x"], by_label[name]["width"]) for name in ("A1", "A2")] == [
        (0, 1),
        (1, 1),
    ]
    assert by_label["A5"]["x"] - by_label["A4"]["x"] == 2  # aisle gap kept
    assert all(item["free"] for item in seats)
    assert by_label["I3"]["special"] is True
    assert "이동식" in by_label["I3"]["note"]
    assert by_label["A1"]["special"] is False


def test_cgv_chosen_seats_alert_with_the_screening_link(
    worker_context,  # noqa: F811
    monkeypatch,
) -> None:
    _settings, _base_settings, store, worker = worker_context
    seat_state = {"A1": False, "A2": False}

    def get_seat_map(_self: CgvClient, *_args: str) -> dict[str, Any]:
        return {
            "seats": [
                seat("A1", 0, 0, free=seat_state["A1"]),
                seat("A2", 1, 0, free=seat_state["A2"]),
            ]
        }

    monkeypatch.setattr(CgvClient, "get_seat_map", get_seat_map)
    target = store.create_target(
        site_no="0013",
        site_name="용산아이파크몰",
        movie_no="30001323",
        movie_name="오디세이",
        format_code="48",
        format_keyword="IMAX",
    )
    original = cgv_screening()
    store.apply_snapshot(target["id"], target["version"], [original])
    item = store.list_screenings(target["id"])[0]
    store.set_seat_preference(
        item["id"],
        get_seat_map(None)["seats"],  # type: ignore[arg-type]
        min_consecutive=2,
        ticket_count=3,
    )

    seat_state.update(A1=True, A2=True)
    assert worker.check_seat_preferences(target["id"]) == 1
    event = next(
        entry for entry in store.pending_events(limit=20) if "preferred_seats" in entry.payload
    )
    # CGV links cannot preselect a head count, so the alert does not claim one.
    assert event.payload["preferred_seats"]["ticket_count"] == 0
    assert event.payload["changes"][0]["screening"]["booking_url"] == original.booking_url
    message = render_event_messages(event)[0]
    assert "CGV 원하는 좌석 발생" in message
    assert "성인" not in message


def test_cgv_seat_preference_api_uses_the_cgv_map(console_context) -> None:  # noqa: F811
    settings, store, catalog, _client = console_context
    catalog.get_seat_map = lambda *_args: {  # type: ignore[attr-defined]
        "seats": [seat("A1", 0, 0, free=True), seat("A2", 1, 0, free=False)]
    }
    app = create_app(settings, store=store, catalog_client=catalog)
    target = store.create_target(
        site_no="0013",
        site_name="용산아이파크몰",
        movie_no="30001323",
        movie_name="오디세이",
        format_code="48",
        format_keyword="IMAX",
    )
    store.apply_snapshot(target["id"], target["version"], [cgv_screening()])
    screening_id = store.list_screenings(target["id"])[0]["id"]
    with TestClient(app) as client:
        seat_map = client.get(f"/api/v1/screenings/{screening_id}/seat-map").json()
        assert [entry["label"] for entry in seat_map["seats"]] == ["A1", "A2"]
        saved = client.put(
            f"/api/v1/screenings/{screening_id}/seat-preference",
            json={"seat_ids": ["A1", "A2"]},
            headers=mutation_headers(settings),
        )
    assert saved.status_code == 200
    assert saved.json()["preference"]["matched"] == ["A1"]


def test_large_seat_selection_is_saved(console_context) -> None:  # noqa: F811
    settings, store, catalog, _client = console_context
    client_megabox = megabox_client()
    many = [seat(f"S{index}", index % 22, index // 22, free=False) for index in range(70)]
    client_megabox.get_seat_map = lambda _no: {"seats": many}  # type: ignore[method-assign]
    app = create_app(
        settings, store=store, catalog_client=catalog, megabox_client=client_megabox
    )
    target = store.create_target(
        company_code="MEGABOX",
        site_no="1581",
        site_name="목동",
        movie_no="26078700",
        movie_name="둠스데이",
        format_keyword="전체 포맷",
    )
    store.apply_snapshot(
        target["id"],
        target["version"],
        client_megabox.fetch_movie("1581", "26078700"),
    )
    screening_id = store.list_screenings(target["id"])[0]["id"]
    with TestClient(app) as client:
        saved = client.put(
            f"/api/v1/screenings/{screening_id}/seat-preference",
            json={"seat_ids": [item["id"] for item in many]},
            headers=mutation_headers(settings),
        )
    assert saved.status_code == 200
    assert len(saved.json()["preference"]["seats"]) == 70


def test_mobile_booking_url_points_phones_at_the_mobile_seat_page() -> None:
    desktop = booking_url("2612161581041", 2)
    assert mobile_booking_url(desktop) == (
        "https://m.megabox.co.kr/booking/seat?playSchdlNo=2612161581041"
        "&preTikcetKind=TKA+%3A+2%2C"
    )
    cgv = "https://cgv.co.kr/cnm/movieBook/movie?siteNo=0013"
    assert mobile_booking_url(cgv) == cgv


def test_booking_redirect_sends_phones_to_the_mobile_seat_page(
    console_context,  # noqa: F811
) -> None:
    _settings, _store, _catalog, client = console_context
    desktop = booking_url("2612161581041", 2)
    from_pc = client.get(
        "/booking",
        params={"url": desktop},
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        follow_redirects=False,
    )
    assert from_pc.headers["location"] == desktop
    from_phone = client.get(
        "/booking",
        params={"url": desktop},
        headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile"},
        follow_redirects=False,
    )
    assert from_phone.headers["location"] == mobile_booking_url(desktop)


def test_seat_increase_alerts_name_the_seats_that_opened(
    worker_context,  # noqa: F811
    monkeypatch,
) -> None:
    _settings, _base_settings, store, worker = worker_context
    session = FakeMegaboxSession()
    open_seats = {"A16"}
    seat_calls: list[str] = []

    def get_seat_map(_self: MegaboxClient, play_schedule_no: str) -> dict[str, Any]:
        seat_calls.append(play_schedule_no)
        return {
            "seats": [
                seat(label, x, 1, free=label in open_seats)
                for x, label in enumerate(["F7", "F8", "A16"])
            ]
        }

    monkeypatch.setattr(MegaboxClient, "get_seat_map", get_seat_map)
    monkeypatch.setattr(
        "moviemax.console_worker.MegaboxClient",
        lambda settings: MegaboxClient(settings, session),
    )
    target = store.create_target(
        company_code="MEGABOX",
        site_no="1581",
        site_name="목동",
        movie_no="26078700",
        movie_name="둠스데이",
        format_keyword="전체 포맷",
    )
    worker.process_target(target)
    dolby = next(
        item
        for item in store.list_screenings(target["id"])
        if item["start_time"] == "1000"
    )
    store.set_watch(dolby["id"], enabled=True)

    def poll(count: int) -> dict[str, Any]:
        for row in session.payload["scheduleList"]:
            if row["playSchdlNo"] == "2612161581041":
                row["restSeatCnt"] = count
        current = store.get_target(target["id"])
        assert current is not None
        summary = worker.process_target(current)
        assert summary is not None
        return summary

    poll(1)  # baseline map: only A16 open
    assert seat_calls == ["2612161581041"]
    poll(1)  # unchanged count: no extra map read
    assert seat_calls == ["2612161581041"]

    open_seats.update({"F7", "F8"})
    assert poll(3)["seat_increase_count"] == 1
    event = next(
        item for item in store.pending_events(limit=20) if item.kind == "seat_increases"
    )
    assert [seat["label"] for seat in event.payload["opened_seats"]] == ["F7", "F8"]
    assert "빈 좌석 위치: <b>F7, F8</b>" in render_event_messages(event)[0]
    push = render_web_push_payload(event, fallback_url="https://max.wondering.kr")
    assert push["body"].endswith("빈 좌석: F7, F8")
    activity = store.list_activity_page(
        target_id=target["id"], kind="seat_increases", notifications_only=True
    )["items"]
    assert [seat["label"] for seat in activity[0]["notification"]["opened_seats"]] == [
        "F7",
        "F8",
    ]

    # F8 sells, then is cancelled: it is reported again as newly open.
    open_seats.discard("F8")
    poll(2)
    open_seats.add("F8")
    poll(3)
    latest = [
        item for item in store.pending_events(limit=20) if item.kind == "seat_increases"
    ][-1]
    assert [seat["label"] for seat in latest.payload["opened_seats"]] == ["F8"]


def test_seats_opening_before_the_count_rises_are_still_reported(
    worker_context,  # noqa: F811
    monkeypatch,
) -> None:
    _settings, _base_settings, store, worker = worker_context
    session = FakeMegaboxSession()
    open_seats: set[str] = set()

    def get_seat_map(_self: MegaboxClient, _no: str) -> dict[str, Any]:
        return {
            "seats": [
                seat(label, x, 1, free=label in open_seats)
                for x, label in enumerate(["J12", "J13", "J14", "J15", "K1"])
            ]
        }

    monkeypatch.setattr(MegaboxClient, "get_seat_map", get_seat_map)
    monkeypatch.setattr(
        "moviemax.console_worker.MegaboxClient",
        lambda settings: MegaboxClient(settings, session),
    )
    target = store.create_target(
        company_code="MEGABOX",
        site_no="1581",
        site_name="목동",
        movie_no="26078700",
        movie_name="둠스데이",
        format_keyword="전체 포맷",
    )
    worker.process_target(target)
    dolby = next(
        item
        for item in store.list_screenings(target["id"])
        if item["start_time"] == "1000"
    )
    store.set_watch(dolby["id"], enabled=True)

    def poll(count: int) -> None:
        for row in session.payload["scheduleList"]:
            if row["playSchdlNo"] == "2612161581041":
                row["restSeatCnt"] = count
        current = store.get_target(target["id"])
        assert current is not None
        worker.process_target(current)

    open_seats.add("K1")
    poll(1)  # baseline
    # The timetable drops by one while the seat map already shows J12-J14 open:
    # there is no increase alert to attach them to yet.
    open_seats.discard("K1")
    open_seats.update({"J12", "J13", "J14"})
    poll(0)
    # The count then catches up; J15 also opens.
    open_seats.add("J15")
    poll(4)
    event = [
        item for item in store.pending_events(limit=20) if item.kind == "seat_increases"
    ][-1]
    assert [seat["label"] for seat in event.payload["opened_seats"]] == [
        "J12",
        "J13",
        "J14",
        "J15",
    ]


def test_activity_log_shows_opened_seats_without_an_alert(
    worker_context,  # noqa: F811
    monkeypatch,
) -> None:
    _settings, _base_settings, store, worker = worker_context
    session = FakeMegaboxSession()
    open_seats: set[str] = set()

    def get_seat_map(_self: MegaboxClient, _no: str) -> dict[str, Any]:
        return {
            "seats": [
                seat(label, x, 1, free=label in open_seats)
                for x, label in enumerate(["H5", "H6", "H7"])
            ]
        }

    monkeypatch.setattr(MegaboxClient, "get_seat_map", get_seat_map)
    monkeypatch.setattr(
        "moviemax.console_worker.MegaboxClient",
        lambda settings: MegaboxClient(settings, session),
    )
    target = store.create_target(
        company_code="MEGABOX",
        site_no="1581",
        site_name="목동",
        movie_no="26078700",
        movie_name="둠스데이",
        format_keyword="전체 포맷",
    )
    worker.process_target(target)
    dolby = next(
        item
        for item in store.list_screenings(target["id"])
        if item["start_time"] == "1000"
    )
    # Watched, but only increases of 10 or more raise an alert.
    store.set_watch(dolby["id"], enabled=True, seat_change_threshold=10)

    def poll(count: int) -> None:
        for row in session.payload["scheduleList"]:
            if row["playSchdlNo"] == "2612161581041":
                row["restSeatCnt"] = count
        current = store.get_target(target["id"])
        assert current is not None
        worker.process_target(current)

    poll(0)  # baseline
    open_seats.update({"H6", "H7"})
    poll(2)
    assert not [
        item for item in store.pending_events(limit=20) if item.kind == "seat_increases"
    ]
    history = store.list_activity_page(target_id=target["id"], kind="seat_increases")
    assert [seat["label"] for seat in history["items"][0]["opened_seats"]] == ["H6", "H7"]
