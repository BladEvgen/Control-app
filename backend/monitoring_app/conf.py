"""Настройки, которые меняют в админке: conf.FACE_VERIFY_THRESHOLD вместо settings.*.

Имя настройки — имя поля AttendanceSettings, FaceSettings или SystemSettings в верхнем регистре.
Каждый процесс держит снимок значений и раз в CHECK_SECONDS сверяет его версию в общем кэше,
поэтому правка в админке за секунду доходит до всех процессов без перезапуска.
"""

import asyncio
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict

from django.core.cache import cache
from django.db import DatabaseError, connection

logger = logging.getLogger(__name__)

CHECK_SECONDS = 1
TTL_SECONDS = 60  # на случай правки в обход админки
VERSION_KEY = "conf_version"


def _models():
    from monitoring_app.models import AttendanceSettings, FaceSettings, SystemSettings

    return AttendanceSettings, FaceSettings, SystemSettings


def _values(rows) -> Dict[str, Any]:
    return {
        field.name.upper(): getattr(row, field.name)
        for row in rows
        for field in row._meta.concrete_fields
        if not field.primary_key
    }


def _load() -> Dict[str, Any]:
    return _values(model.objects.filter(pk=1).first() or model() for model in _models())


def _load_in_thread() -> Dict[str, Any]:
    """Django запрещает запросы к БД в потоке с event loop, поэтому читаем в соседнем."""

    def load():
        try:
            return _load()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(load).result()


class Conf:
    def __init__(self) -> None:
        self._snapshot: Dict[str, Any] = {}
        self._loaded_at = 0.0
        self._checked_at = 0.0
        self._version: Any = None

    def __getattr__(self, name: str) -> Any:
        if not name.isupper():
            raise AttributeError(name)
        now = time.monotonic()
        if now - self._checked_at > CHECK_SECONDS:
            self._checked_at = now
            version = cache.get(VERSION_KEY)
            if version != self._version:
                self._version = version
                self._loaded_at = 0.0
        snapshot = self._snapshot
        if not snapshot or not self._loaded_at or now - self._loaded_at > TTL_SECONDS:
            snapshot = self._refresh()
        try:
            return snapshot[name]
        except KeyError:
            raise AttributeError(f"Нет настройки {name}") from None

    def _refresh(self) -> Dict[str, Any]:
        self._loaded_at = time.monotonic()
        try:
            asyncio.get_running_loop()
            load = _load_in_thread
        except RuntimeError:
            load = _load
        try:
            self._snapshot = load()
        except DatabaseError:
            # БД недоступна или миграция ещё не прошла: лучше прежние значения, чем отказ.
            logger.exception("Не удалось прочитать настройки из БД")
            self._snapshot = self._snapshot or _values(model() for model in _models())
        return self._snapshot

    def clear(self) -> None:
        """Перечитать значения в этом процессе."""
        self._loaded_at = 0.0

    def publish(self) -> None:
        """Перечитать значения во всех процессах; вызывать после commit."""
        cache.set(VERSION_KEY, uuid.uuid4().hex, None)
        self.clear()


conf = Conf()
