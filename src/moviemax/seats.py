from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from moviemax.cgv import CgvClient
from moviemax.config import Settings
from moviemax.megabox import MegaboxClient, booking_url, is_megabox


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


def fetch_seat_map(
    settings: Settings,
    screening: Mapping[str, Any],
    *,
    megabox: MegaboxClient | None = None,
    cgv: CgvClient | None = None,
) -> dict[str, Any]:
    """Load the live seat map of a stored screening from its own chain."""
    if is_megabox(screening.get("company_code")):
        client = megabox or MegaboxClient(settings)
        return client.get_seat_map(str(screening["sequence"]))
    client_cgv = cgv or CgvClient(settings)
    return client_cgv.get_seat_map(
        str(screening["site_no"]),
        str(screening["screening_date"]),
        str(screening["screen_no"]),
        str(screening["sequence"]),
    )


def seat_alert_link(screening: Mapping[str, Any], ticket_count: int) -> tuple[str, int]:
    """Booking link for a seat alert and the ticket count it preselects.

    Only Megabox accepts a preselected head count in the link.
    """
    if is_megabox(screening.get("company_code")):
        return booking_url(str(screening["sequence"]), ticket_count), ticket_count
    return str(screening.get("booking_url") or ""), 0
