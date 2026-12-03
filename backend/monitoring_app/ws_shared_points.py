import asyncio
import datetime
import logging
from typing import Any

from asgiref.sync import sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.utils import timezone

from monitoring_app.shared_points import SHARED_POINTS_GROUP, SNAPSHOT_MAX_DAYS, chains_snapshot

logger = logging.getLogger(__name__)

WS_CLOSE_AUTH_FAILED = 4004
REFRESH_DELAY_SECONDS = 1.0


def default_period(today: datetime.date) -> tuple[datetime.date, datetime.date]:
    return today - datetime.timedelta(days=today.weekday() + 7), today


def parse_filters(content: dict[str, Any], today: datetime.date) -> dict[str, Any] | None:
    default_from, default_to = default_period(today)
    try:
        date_from = datetime.date.fromisoformat(str(content.get("dateFrom") or default_from))
        date_to = datetime.date.fromisoformat(str(content.get("dateTo") or default_to))
        min_people = int(content.get("minPeople") or 2)
    except (TypeError, ValueError):
        return None
    if date_from > date_to or (date_to - date_from).days >= SNAPSHOT_MAX_DAYS:
        return None
    return {
        "date_from": date_from,
        "date_to": date_to,
        "sequential_only": content.get("sequentialOnly", True) is not False,
        "min_people": max(2, min(min_people, 50)),
    }


class SharedPointsConsumer(AsyncJsonWebsocketConsumer):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.filters: dict[str, Any] | None = None
        self.refresh_task: asyncio.Task[None] | None = None

    async def connect(self) -> None:
        user = self.scope.get("user")
        if not user or not user.is_authenticated:
            await self.close(code=WS_CLOSE_AUTH_FAILED)
            return
        await self.accept()
        await self.channel_layer.group_add(SHARED_POINTS_GROUP, self.channel_name)

    async def disconnect(self, code: int) -> None:
        if self.refresh_task and not self.refresh_task.done():
            self.refresh_task.cancel()
        await self.channel_layer.group_discard(SHARED_POINTS_GROUP, self.channel_name)

    async def receive_json(self, content: Any, **kwargs: Any) -> None:
        if not isinstance(content, dict):
            return
        if content.get("type") == "ping":
            await self.send_json({"type": "pong", "timestamp": timezone.now().isoformat()})
            return
        if content.get("action") != "subscribe":
            return
        filters = parse_filters(content, timezone.localdate())
        if filters is None:
            await self.send_json({"type": "error", "error": "invalid_filters"})
            return
        self.filters = filters
        await self.send_snapshot()

    async def send_snapshot(self) -> None:
        if self.filters is None:
            return
        try:
            payload = await sync_to_async(chains_snapshot)(**self.filters)
        except Exception:
            logger.exception("shared points snapshot failed")
            await self.send_json({"type": "error", "error": "snapshot_failed"})
            return
        await self.send_json(payload)

    async def chains_changed(self, event: dict[str, Any]) -> None:
        if self.filters is None:
            return
        start = self.filters["date_from"].isoformat()
        end = self.filters["date_to"].isoformat()
        if not any(start <= day <= end for day in event.get("days", [])):
            return
        if self.refresh_task and not self.refresh_task.done():
            return
        self.refresh_task = asyncio.create_task(self._refresh_later())

    async def _refresh_later(self) -> None:
        await asyncio.sleep(REFRESH_DELAY_SECONDS)
        await self.send_json({"type": "changed"})
        await self.send_snapshot()
