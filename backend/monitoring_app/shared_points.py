import datetime
import logging
import math
from collections import Counter, defaultdict
from typing import Any, Iterable

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.utils import timezone

from monitoring_app import utils
from monitoring_app.models import (
    AttendanceSettings,
    ClassLocation,
    LessonAttendance,
    SharedPointChain,
    SharedPointChainMark,
)

logger = logging.getLogger(__name__)

POINT_DECIMALS = 7
MIN_MATCH_DECIMALS = 6
SIMULTANEOUS_SECONDS = 20
RETAKE_SECONDS = 60
CHAIN_BREAK_SECONDS = 20 * 60
CRITICAL_PEOPLE = 3
SHARED_POINTS_GROUP = "shared_points"
SNAPSHOT_CHAIN_LIMIT = 1000
SNAPSHOT_PARTNER_LIMIT = 5
SNAPSHOT_MAX_DAYS = 366
DEFAULT_LOCATION_RADIUS_M = 100
METERS_PER_DEGREE_MIN = 60_000

Point = tuple[float, float]


def point_signature(latitude: Any, longitude: Any) -> str:
    return f"{float(latitude):.7f}|{float(longitude):.7f}"


def coordinate_decimals(value: float) -> int:
    text = repr(float(value))
    if "e" in text or "." not in text:
        return POINT_DECIMALS
    return min(len(text.split(".", 1)[1]), POINT_DECIMALS)


def same_coordinate(left: float, right: float) -> bool:
    decimals = min(coordinate_decimals(left), coordinate_decimals(right))
    if decimals < MIN_MATCH_DECIMALS:
        decimals = POINT_DECIMALS
    return abs(left - right) <= 0.5 * 10**-decimals + 1e-9


def same_point(left: Point, right: Point) -> bool:
    return same_coordinate(left[0], right[0]) and same_coordinate(left[1], right[1])


def point_cell(point: Point, scale: float = 1e5) -> tuple[int, int]:
    return math.floor(point[0] * scale), math.floor(point[1] * scale)


def merge_same_points(points: Iterable[Point], radius_m: float = 0.0) -> dict[Point, Point]:
    scale = min(1e5, METERS_PER_DEGREE_MIN / radius_m) if radius_m > 0 else 1e5
    cells: dict[tuple[int, int], list[Point]] = defaultdict(list)
    merged: dict[Point, Point] = {}
    ordered = sorted(
        set(points),
        key=lambda point: (
            -min(coordinate_decimals(point[0]), coordinate_decimals(point[1])),
            point,
        ),
    )
    for point in ordered:
        row, col = point_cell(point, scale)
        target = next(
            (
                kept
                for d_row in (-1, 0, 1)
                for d_col in (-1, 0, 1)
                for kept in cells.get((row + d_row, col + d_col), ())
                if same_point(point, kept)
                or (radius_m > 0 and _distance_m(*point, *kept) <= radius_m)
            ),
            None,
        )
        if target is None:
            cells[(row, col)].append(point)
            target = point
        merged[point] = target
    return merged


def drop_retakes(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    last_seen: dict[int, datetime.datetime] = {}
    kept = []
    for row in rows:
        previous = last_seen.get(row["staff_id"])
        last_seen[row["staff_id"]] = row["first_in"]
        if previous is None or (row["first_in"] - previous).total_seconds() > RETAKE_SECONDS:
            kept.append(row)
    return kept


def split_by_breaks(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    segments: list[list[dict[str, Any]]] = []
    for row in rows:
        if (
            segments
            and (row["first_in"] - segments[-1][-1]["first_in"]).total_seconds()
            <= CHAIN_BREAK_SECONDS
        ):
            segments[-1].append(row)
        else:
            segments.append([row])
    return segments


def chain_signature(point: Point, started: datetime.datetime) -> str:
    return f"{point_signature(*point)}|{timezone.localtime(started):%H%M%S}"


def _chain_plan(point: Point, rows: list[dict[str, Any]]) -> dict[str, Any]:
    nearest_other: list[float | None] = []
    for row in rows:
        gaps = [
            abs((other["first_in"] - row["first_in"]).total_seconds())
            for other in rows
            if other["staff_id"] != row["staff_id"]
        ]
        nearest_other.append(min(gaps) if gaps else None)
    marks = []
    for index, row in enumerate(rows):
        gap = (
            None
            if index == 0
            else int((row["first_in"] - rows[index - 1]["first_in"]).total_seconds())
        )
        nearest = nearest_other[index]
        marks.append(
            (
                int(row["id"]),
                int(row["staff_id"]),
                index + 1,
                gap,
                nearest is not None and nearest < SIMULTANEOUS_SECONDS,
            )
        )
    flagged_people = {staff_id for _id, staff_id, _o, _g, simultaneous in marks if not simultaneous}
    known_gaps = [gap for gap in nearest_other if gap is not None]
    return {
        "fields": {
            "latitude": point[0],
            "longitude": point[1],
            "people_count": len({row["staff_id"] for row in rows}),
            "marks_count": len(rows),
            "sequential": len(flagged_people) >= 2,
            "min_gap_seconds": int(min(known_gaps)) if known_gaps else None,
            "span_seconds": int((rows[-1]["first_in"] - rows[0]["first_in"]).total_seconds()),
        },
        "marks": marks,
    }


def _stored_plan(chain: SharedPointChain) -> dict[str, Any]:
    return {
        "fields": {
            "latitude": chain.latitude,
            "longitude": chain.longitude,
            "people_count": chain.people_count,
            "marks_count": chain.marks_count,
            "sequential": chain.sequential,
            "min_gap_seconds": chain.min_gap_seconds,
            "span_seconds": chain.span_seconds,
        },
        "marks": [
            (mark.attendance_id, mark.staff_id, mark.order, mark.gap_seconds, mark.simultaneous)
            for mark in chain.marks.all()
        ],
    }


def plan_shared_point_chains(day: datetime.date) -> dict[tuple[int, str], dict[str, Any]]:
    rows = drop_retakes(
        list(
            LessonAttendance.objects.filter(
                date_at=day,
                staff_image_path__gt="",
                latitude__isnull=False,
                longitude__isnull=False,
            )
            .values("id", "staff_id", "tutor_id", "first_in", "latitude", "longitude")
            .order_by("first_in", "id")
        )
    )
    merged = merge_same_points(
        ((float(row["latitude"]), float(row["longitude"])) for row in rows),
        radius_m=AttendanceSettings.load().shared_point_radius_m,
    )
    groups: dict[tuple[int, Point], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        point = merged[(float(row["latitude"]), float(row["longitude"]))]
        groups[(int(row["tutor_id"]), point)].append(row)
    return {
        (tutor_id, chain_signature(point, segment[0]["first_in"])): _chain_plan(point, segment)
        for (tutor_id, point), group in groups.items()
        for segment in split_by_breaks(group)
        if len({row["staff_id"] for row in segment}) >= 2
    }


def rebuild_shared_point_chains(day: datetime.date) -> bool:
    planned = plan_shared_point_chains(day)
    with transaction.atomic():
        existing = {
            (chain.tutor_id, chain.signature): chain
            for chain in SharedPointChain.objects.select_for_update()
            .filter(date_at=day)
            .prefetch_related("marks")
        }
        stale = [chain.id for key, chain in existing.items() if key not in planned]
        changed = {
            key: plan
            for key, plan in planned.items()
            if key not in existing or _stored_plan(existing[key]) != plan
        }
        if not stale and not changed:
            return False
        SharedPointChain.objects.filter(id__in=stale).delete()
        SharedPointChainMark.objects.filter(
            chain_id__in=[existing[key].id for key in changed if key in existing]
        ).delete()
        new_marks = []
        for (tutor_id, signature), plan in changed.items():
            chain, _created = SharedPointChain.objects.update_or_create(
                date_at=day, tutor_id=tutor_id, signature=signature, defaults=plan["fields"]
            )
            new_marks.extend(
                SharedPointChainMark(
                    chain=chain,
                    attendance_id=attendance_id,
                    staff_id=staff_id,
                    order=order,
                    gap_seconds=gap,
                    simultaneous=simultaneous,
                )
                for attendance_id, staff_id, order, gap, simultaneous in plan["marks"]
            )
        SharedPointChainMark.objects.bulk_create(new_marks)
    return True


def broadcast_chains_changed(days: Iterable[datetime.date]) -> None:
    values = sorted({day.isoformat() for day in days})
    layer = get_channel_layer()
    if not values or layer is None:
        return
    try:
        async_to_sync(layer.group_send)(
            SHARED_POINTS_GROUP, {"type": "chains.changed", "days": values}
        )
    except Exception:
        logger.warning("shared points broadcast failed for %s", values, exc_info=True)


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    value = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2) ** 2
    )
    return 6371000 * 2 * math.asin(math.sqrt(value))


def _nearest_location(
    point: Point, locations: list[tuple[str, float, float, float]]
) -> tuple[str | None, bool]:
    best: tuple[float, str, float] | None = None
    for name, latitude, longitude, radius in locations:
        distance = _distance_m(point[0], point[1], latitude, longitude)
        if best is None or distance < best[0]:
            best = (distance, name, radius)
    if best is None:
        return None, False
    return best[1], best[0] <= best[2]


def chains_snapshot(
    *,
    date_from: datetime.date,
    date_to: datetime.date,
    sequential_only: bool = True,
    min_people: int = 2,
) -> dict[str, Any]:
    queryset = SharedPointChain.objects.filter(
        date_at__gte=date_from, date_at__lte=date_to, people_count__gte=max(2, min_people)
    )
    if sequential_only:
        queryset = queryset.filter(sequential=True)
    total = queryset.count()
    chains = list(queryset.order_by("-date_at", "-people_count", "id")[:SNAPSHOT_CHAIN_LIMIT])
    members_by_chain: dict[int, list[SharedPointChainMark]] = defaultdict(list)
    for mark in (
        SharedPointChainMark.objects.filter(chain_id__in=[chain.id for chain in chains])
        .select_related("staff__department", "attendance")
        .only(
            "chain_id",
            "staff_id",
            "attendance_id",
            "order",
            "gap_seconds",
            "simultaneous",
            "staff__pin",
            "staff__surname",
            "staff__name",
            "staff__department__name",
            "attendance__first_in",
            "attendance__subject_name",
            "attendance__tutor",
        )
        .order_by("chain_id", "order")
    ):
        members_by_chain[mark.chain_id].append(mark)
    locations = [
        (
            str(location.name),
            float(location.latitude),
            float(location.longitude),
            float(location.acceptance_radius_m or DEFAULT_LOCATION_RADIUS_M),
        )
        for location in ClassLocation.objects.filter(
            latitude__isnull=False, longitude__isnull=False
        ).only("name", "latitude", "longitude", "acceptance_radius_m")
    ]

    places: dict[Point, tuple[str | None, bool]] = {}
    people: dict[int, dict[str, Any]] = {}
    partners: dict[int, Counter[int]] = defaultdict(Counter)
    chain_rows = []
    for chain in chains:
        members = members_by_chain[chain.id]
        point = (chain.latitude, chain.longitude)
        if point not in places:
            places[point] = _nearest_location(point, locations)
        location_name, inside = places[point]
        severity = "critical" if chain.people_count >= CRITICAL_PEOPLE else "high"
        flagged = {member.staff_id for member in members if not member.simultaneous}
        for member in members:
            people.setdefault(
                member.staff_id,
                {
                    "pin": utils.pin_to_external_format(member.staff.pin),
                    "fio": f"{member.staff.surname} {member.staff.name}".strip(),
                    "group": member.staff.department.name if member.staff.department else None,
                    "dates": set(),
                    "chains": 0,
                    "critical": 0,
                },
            )
        for staff_id in flagged:
            person = people[staff_id]
            person["dates"].add(chain.date_at)
            person["chains"] += 1
            person["critical"] += severity == "critical"
            partners[staff_id].update(flagged - {staff_id})
        first = members[0] if members else None
        chain_rows.append(
            {
                "id": chain.id,
                "date": chain.date_at.isoformat(),
                "lat": chain.latitude,
                "lon": chain.longitude,
                "peopleCount": chain.people_count,
                "marksCount": chain.marks_count,
                "spanSeconds": chain.span_seconds,
                "minGapSeconds": chain.min_gap_seconds,
                "sequential": chain.sequential,
                "severity": severity,
                "subject": first.attendance.subject_name if first else "",
                "tutor": first.attendance.tutor if first else "",
                "locationName": location_name,
                "insideKnownLocation": inside,
                "members": [
                    {
                        "pin": people[member.staff_id]["pin"],
                        "fio": people[member.staff_id]["fio"],
                        "group": people[member.staff_id]["group"],
                        "attendanceId": member.attendance_id,
                        "firstIn": timezone.localtime(member.attendance.first_in).isoformat(),
                        "order": member.order,
                        "gapSeconds": member.gap_seconds,
                        "simultaneous": member.simultaneous,
                    }
                    for member in members
                ],
            }
        )

    ranked = sorted(
        ((staff_id, person) for staff_id, person in people.items() if person["dates"]),
        key=lambda item: (-len(item[1]["dates"]), -item[1]["critical"], item[1]["fio"]),
    )
    people_rows = [
        {
            "pin": person["pin"],
            "fio": person["fio"],
            "group": person["group"],
            "chainDays": len(person["dates"]),
            "chains": person["chains"],
            "critical": person["critical"],
            "lastDate": max(person["dates"]).isoformat(),
            "partners": [
                {"pin": people[other]["pin"], "fio": people[other]["fio"], "chains": count}
                for other, count in partners[staff_id].most_common(SNAPSHOT_PARTNER_LIMIT)
            ],
        }
        for staff_id, person in ranked
    ]
    return {
        "type": "snapshot",
        "filters": {
            "dateFrom": date_from.isoformat(),
            "dateTo": date_to.isoformat(),
            "sequentialOnly": sequential_only,
            "minPeople": max(2, min_people),
        },
        "summary": {
            "chains": total,
            "shown": len(chain_rows),
            "critical": sum(row["severity"] == "critical" for row in chain_rows),
            "people": len(people_rows),
            "days": len({row["date"] for row in chain_rows}),
        },
        "chains": chain_rows,
        "people": people_rows,
        "generatedAt": timezone.now().isoformat(),
    }
