import logging
import re
from typing import Any, cast
from uuid import uuid4

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.core.cache import cache as django_cache
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone

from monitoring_app.services import attendance_day

from .cache_conf import (
    Cache,
    invalidate_attendance_scope,
    invalidate_cache,
    invalidate_cache_pattern,
    invalidate_staff_attendance_caches,
    invalidate_staff_detail_for_department,
    invalidate_staff_detail_for_pin,
)
from .conf import conf
from .lesson_locations_conf import (
    CLASS_LOCATION_ACCEPTANCE_RADII_CACHE_KEY,
    CLASS_LOCATION_CACHE_VERSION_KEY,
    CLASS_LOCATION_LIST_CACHE_KEY,
    CLASS_LOCATION_LIST_CACHE_TTL,
    PUBLIC_HOLIDAY_LIST_CACHE_KEY,
    PUBLIC_HOLIDAY_LIST_CACHE_TTL,
)
from .models import (
    AttendanceSettings,
    ChildDepartment,
    ClassLocation,
    FaceSettings,
    LessonAttendance,
    LessonAttendanceCaptureMeta,
    PublicHoliday,
    SkudDevice,
    Staff,
    StaffAttendance,
    SystemSettings,
)

logger = logging.getLogger(__name__)
STATE_CREATED_NO_PHOTO = "CREATED_NO_PHOTO"
STATE_PHOTO_ATTACHED = "PHOTO_ATTACHED"
STATE_UPDATED_META = "UPDATED_META"
STATE_DELETED = "DELETED"
SUSPICIOUS_LOCATION_PATTERNS_EPOCH_CACHE_KEY = "suspicious_location_patterns_epoch"
SUSPICIOUS_LOCATION_PATTERNS_EPOCH_TTL = 365 * 24 * 60 * 60
SHARED_POINT_REBUILD_LOCK_PREFIX = "shared_point_rebuild"


def sanitize_group_name(name):
    return re.sub(r"[^a-zA-Z0-9_\-\.]", "_", name)[:100]


def _send_photo_event(instance, *, op, state_code):
    """Шлёт событие по LessonAttendance в группу по дате записи (кроме отметок Commander)."""
    if instance.source == LessonAttendance.SOURCE_COMMANDER:
        return
    channel_layer = get_channel_layer()
    if channel_layer is None:
        logger.warning(
            "Skipping photo event for attendance_id=%s op=%s state=%s: no channel layer",
            instance.id,
            op,
            state_code,
        )
        return
    group_name = sanitize_group_name(f"photos_{instance.date_at.isoformat()}")
    event_type = "attendance_deleted" if op == "deleted" else "new_photo"
    try:
        async_to_sync(channel_layer.group_send)(
            group_name,
            {
                "type": event_type,
                "attendance_id": instance.id,
                "attendance_ids": [instance.id],
                "op": op,
                "stateCode": state_code,
                "versionTs": timezone.now().isoformat(),
            },
        )
    except Exception as exc:
        logger.warning(
            "Failed to send photo event attendance_id=%s op=%s state=%s error=%s",
            instance.id,
            op,
            state_code,
            exc,
        )
        return
    logger.info(
        "Sent photo event to group %s for attendance_id %s op=%s state=%s",
        group_name,
        instance.id,
        op,
        state_code,
    )


def bump_suspicious_location_patterns_epoch() -> str:
    epoch_value = timezone.now().isoformat()
    Cache.set(
        SUSPICIOUS_LOCATION_PATTERNS_EPOCH_CACHE_KEY,
        epoch_value,
        SUSPICIOUS_LOCATION_PATTERNS_EPOCH_TTL,
    )
    return epoch_value


def _resolve_state_code(instance, *, created, update_fields):
    if created:
        return STATE_PHOTO_ATTACHED if instance.staff_image_path else STATE_CREATED_NO_PHOTO
    if update_fields and "staff_image_path" in update_fields:
        return STATE_PHOTO_ATTACHED if instance.staff_image_path else STATE_UPDATED_META
    return STATE_UPDATED_META


def _enqueue_immediate_photo_pad_scan(instance: LessonAttendance) -> None:
    if not instance.id or not instance.staff_image_path:
        return

    def _enqueue() -> None:
        from monitoring_app.tasks import rescan_lesson_attendance_photo_ids

        rescan_task = cast(Any, rescan_lesson_attendance_photo_ids)
        rescan_task.apply_async(
            kwargs={
                "attendance_ids": [int(instance.id)],
                "force_manual": False,
                "batch_size": 1,
                "auto_eligible_only": True,
            }
        )
        logger.info(
            "Queued immediate PAD scan for attendance_id=%s after photo attach",
            instance.id,
        )

    transaction.on_commit(_enqueue)


def _invalidate_lesson_attendance_cache(instance):
    staff_id, day = instance.staff_id, instance.date_at

    def _invalidate() -> None:
        invalidate_attendance_scope([staff_id], [day])
        bump_suspicious_location_patterns_epoch()
        _enqueue_shared_point_rebuild(day)

    transaction.on_commit(_invalidate)


def _enqueue_shared_point_rebuild(day) -> None:
    if not day or not django_cache.add(f"{SHARED_POINT_REBUILD_LOCK_PREFIX}_{day}", 1, 60):
        return
    from monitoring_app.tasks import rebuild_shared_point_chains_task

    cast(Any, rebuild_shared_point_chains_task).apply_async(kwargs={"day": str(day)}, countdown=60)


@receiver(post_save, sender=LessonAttendance)
def send_new_photo(sender, instance, created, **kwargs):
    _ = sender
    update_fields = kwargs.get("update_fields")
    state_code = _resolve_state_code(
        instance,
        created=created,
        update_fields=update_fields,
    )
    op = "created" if created else "updated"
    _invalidate_lesson_attendance_cache(instance)
    _send_photo_event(instance, op=op, state_code=state_code)
    if state_code == STATE_PHOTO_ATTACHED:
        _enqueue_immediate_photo_pad_scan(instance)


@receiver(post_delete, sender=LessonAttendance)
def send_deleted_photo(sender, instance, **kwargs):
    _ = sender
    _ = kwargs
    _invalidate_lesson_attendance_cache(instance)
    _send_photo_event(instance, op="deleted", state_code=STATE_DELETED)


@receiver(post_save, sender=AttendanceSettings)
@receiver(post_save, sender=FaceSettings)
@receiver(post_save, sender=SystemSettings)
def refresh_conf(sender, **kwargs):
    """Новые настройки видны этому процессу сразу, остальным — после commit."""
    _ = sender
    _ = kwargs
    conf.clear()
    transaction.on_commit(conf.publish)


@receiver(post_save, sender=AttendanceSettings)
def apply_attendance_settings(sender, instance, **kwargs):
    """Отчёты сразу считаются по новым правилам: сброс кэша, при нужде пересчёт вчера."""
    _ = sender
    _ = kwargs
    if not instance.changed_fields:
        return
    transaction.on_commit(invalidate_staff_attendance_caches)
    if instance.changed_fields & {
        "attendance_repeat_tap_seconds",
        "attendance_ambiguous_exit_grace_minutes",
    }:
        _schedule_recalc()


@receiver([post_save, post_delete], sender=SkudDevice)
def recalc_on_role_change(sender, instance, **kwargs):
    """Роль поменяли по одной или списком — один общий пересчёт вчерашнего дня."""
    _ = sender
    deleted = "created" not in kwargs
    if instance.role if deleted else instance.role_changed:
        _schedule_recalc()


def _schedule_recalc():
    from .tasks import schedule_attendance_recalc

    transaction.on_commit(schedule_attendance_recalc)


@receiver(post_save, sender=AttendanceSettings)
def rebuild_attendance_report_on_mode_change(sender, instance, **kwargs):
    """Смена режима «только турникеты» → фоновый пересчёт отчётных полей из report_variants."""
    _ = sender
    _ = kwargs
    if "turnstile_only" not in instance.changed_fields:
        return
    from .tasks import rebuild_staff_attendance_report

    mode = "turnstile" if instance.turnstile_only else "all"
    task = cast(Any, rebuild_staff_attendance_report)
    transaction.on_commit(lambda: task.delay(mode))


@receiver([post_save, post_delete], sender=StaffAttendance)
def invalidate_attendance_cache(sender, instance, **kwargs):
    """Сбрасывает кэши этого сотрудника за этот рабочий день (SA.date_at = день + 1)."""
    _ = sender
    _ = kwargs
    if instance.date_at:
        staff_id, day = instance.staff_id, attendance_day.event_day(instance.date_at)
        transaction.on_commit(lambda: invalidate_attendance_scope([staff_id], [day]))


@receiver(post_save, sender=Staff)
def invalidate_staff_cache_on_save(sender, instance, created, **kwargs):
    _ = sender
    _ = created
    _ = kwargs
    if hasattr(instance, "pin") and instance.pin:
        invalidate_cache_pattern("attendance_data_*")
        invalidate_cache(f"staff_{instance.pin}")
        invalidate_staff_detail_for_pin(instance.pin)
        if hasattr(instance, "department") and instance.department:
            invalidate_cache(f"child_department_detail_v2_{instance.department.id}")
        bump_suspicious_location_patterns_epoch()
        logger.info("Invalidated staff cache for PIN: %s", instance.pin)


@receiver(post_save, sender=LessonAttendanceCaptureMeta)
def invalidate_patterns_on_capture_meta_save(sender, instance, created, **kwargs):
    _ = sender
    _ = instance
    _ = created
    _ = kwargs
    bump_suspicious_location_patterns_epoch()


@receiver(post_delete, sender=Staff)
def invalidate_staff_cache_on_delete(sender, instance, **kwargs):
    _ = sender
    _ = kwargs
    if hasattr(instance, "pin") and instance.pin:
        invalidate_cache_pattern("attendance_data_*")
        invalidate_cache(f"staff_{instance.pin}")
        invalidate_staff_detail_for_pin(instance.pin)
        if hasattr(instance, "department") and instance.department:
            invalidate_cache(f"child_department_detail_v2_{instance.department.id}")
        invalidate_cache_pattern("staff_attendance_stats_*")
        bump_suspicious_location_patterns_epoch()
        logger.info("Invalidated staff cache for PIN: %s", instance.pin)


@receiver([post_save, post_delete], sender=ChildDepartment)
def invalidate_department_cache(sender, instance, **kwargs):
    """Инвалидирует кэш при изменении департаментов."""
    sender_name = getattr(sender, "__name__", str(sender))
    dept_id = str(instance.id)
    invalidate_cache(f"department_summary_v2_{dept_id}")
    invalidate_cache(f"child_department_detail_v2_{dept_id}")
    invalidate_staff_detail_for_department(dept_id)
    invalidate_cache("parent_department_ids")
    invalidate_cache("root_departments_batch")
    invalidate_cache("department_hierarchy_lookups")
    invalidate_cache("hierarchical_dept_filter_lookups")
    invalidate_cache_pattern("department_descendants_*")
    invalidate_cache_pattern("dept_descendants_*")
    logger.info(
        "Invalidated department cache for sender=%s id=%s",
        sender_name,
        dept_id,
    )


def invalidate_class_location_cache_impl():
    """Инвалидирует кэш ClassLocation, сразу прогревает список и шлёт задачу прогрева радиусов. TTL списка 1 ч."""
    invalidate_cache_pattern("attendance_data_*")
    invalidate_cache(CLASS_LOCATION_ACCEPTANCE_RADII_CACHE_KEY)
    invalidate_cache("lesson_admin_closest_locations")
    invalidate_cache(CLASS_LOCATION_LIST_CACHE_KEY)
    try:
        from monitoring_app.views import CLASS_LOCATION_CACHE

        CLASS_LOCATION_CACHE["expires_at"] = None
    except Exception:
        pass
    try:
        list_data = list(
            ClassLocation.objects.order_by("id").values(
                "id",
                "name",
                "address",
                "latitude",
                "longitude",
                "acceptance_radius_m",
            )
        )
        Cache.set(
            CLASS_LOCATION_LIST_CACHE_KEY,
            list_data,
            CLASS_LOCATION_LIST_CACHE_TTL,
        )
    except Exception as e:
        logger.warning("ClassLocation list cache warmup failed: %s", e)
    Cache.set(CLASS_LOCATION_CACHE_VERSION_KEY, uuid4().hex, timeout=None)
    try:
        from celery import current_app

        send_task = cast(Any, getattr(current_app, "send_task"))
        send_task("monitoring_app.tasks.invalidate_class_location_patterns")
        send_task("monitoring_app.tasks.warmup_class_location_buffers")
    except Exception as e:
        logger.warning("ClassLocation cache tasks send_task failed: %s", e)
    bump_suspicious_location_patterns_epoch()
    logger.info("Invalidated ClassLocation cache and warmed list + buffers task")


@receiver([post_save, post_delete], sender=ClassLocation)
def invalidate_class_location_cache(sender, instance, **kwargs):
    """Сигнал: инвалидирует кэш при изменении ClassLocation."""
    _ = sender
    _ = instance
    _ = kwargs
    invalidate_class_location_cache_impl()


def invalidate_public_holiday_cache_impl():
    """Инвалидирует кэш PublicHoliday (список API и ключи отчётов)."""
    invalidate_cache(PUBLIC_HOLIDAY_LIST_CACHE_KEY)
    invalidate_cache("public_holidays")
    invalidate_cache("public_holidays_for_excel")
    try:
        list_data = list(
            PublicHoliday.objects.order_by("date").values("id", "date", "name", "is_working_day")
        )
        Cache.set(
            PUBLIC_HOLIDAY_LIST_CACHE_KEY,
            list_data,
            PUBLIC_HOLIDAY_LIST_CACHE_TTL,
        )
    except Exception as e:
        logger.warning("PublicHoliday list cache warmup failed: %s", e)
    logger.info("Invalidated PublicHoliday cache and warmed list")


@receiver([post_save, post_delete], sender=PublicHoliday)
def invalidate_public_holiday_cache(sender, instance, **kwargs):
    """Сигнал: инвалидирует кэш при изменении PublicHoliday."""
    _ = sender
    _ = instance
    _ = kwargs
    invalidate_public_holiday_cache_impl()
