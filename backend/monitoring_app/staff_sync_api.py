"""Запись людей и отделов из Commander: только создание и обновление."""

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from monitoring_app.models import APIKey, ChildDepartment, Position, Staff
from monitoring_app.services.staff_csv_import import derive_position_name


class StaffSyncDepartmentSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=10)
    name = serializers.CharField(max_length=255)
    parent_code = serializers.CharField(max_length=10, allow_null=True, required=False)


class StaffSyncPersonSerializer(serializers.Serializer):
    pin = serializers.RegexField(r"^[ST][0-9]+[ST]$", max_length=100)
    name = serializers.CharField(max_length=255, allow_blank=True)
    surname = serializers.CharField(max_length=255, allow_blank=True)
    department_code = serializers.CharField(max_length=10)


class StaffSyncRequestSerializer(serializers.Serializer):
    departments = StaffSyncDepartmentSerializer(many=True, required=False, default=list)
    people = serializers.ListSerializer(
        child=StaffSyncPersonSerializer(), max_length=2000, required=False, default=list
    )
    archive = serializers.ListField(
        child=serializers.CharField(max_length=32), required=False, default=list, max_length=5000
    )


class StaffSyncKeyPermission(BasePermission):
    """Только активный ключ из ``STAFF_SYNC_API_KEY_NAMES``."""

    def has_permission(self, request, view):
        key = request.headers.get("X-API-KEY", "")
        names = getattr(settings, "STAFF_SYNC_API_KEY_NAMES", ())
        return (
            bool(key and names)
            and APIKey.objects.filter(key=key, is_active=True, key_name__in=names).exists()
        )


def _sync_departments(rows):
    created = updated = 0
    existing = {d.id: d for d in ChildDepartment.objects.filter(id__in=[r["code"] for r in rows])}
    known_parents = set(
        ChildDepartment.objects.filter(
            id__in=[r.get("parent_code") for r in rows if r.get("parent_code")]
        ).values_list("id", flat=True)
    ) | {r["code"] for r in rows}
    for row in rows:
        current = existing.get(row["code"])
        if current is None:
            parent = row.get("parent_code")
            ChildDepartment.objects.create(
                id=row["code"],
                name=row["name"],
                parent_id=parent if parent in known_parents else None,
            )
            created += 1
        elif current.name != row["name"]:
            ChildDepartment.objects.filter(id=row["code"]).update(name=row["name"])
            updated += 1
    return {"created": created, "updated": updated}


def _sync_people(rows):
    errors = []
    departments = set(
        ChildDepartment.objects.filter(id__in={r["department_code"] for r in rows}).values_list(
            "id", flat=True
        )
    )
    existing = {s.pin: s for s in Staff.all_objects.filter(pin__in=[r["pin"] for r in rows])}
    created = updated = unarchived = 0
    new_staff = []
    for row in rows:
        if row["department_code"] not in departments:
            errors.append({"pin": row["pin"], "reason": f"нет отдела {row['department_code']}"})
            continue
        staff = existing.get(row["pin"])
        if staff is None:
            new_staff.append(
                Staff(
                    pin=row["pin"],
                    name=row["name"],
                    surname=row["surname"] or "Нет фамилии",
                    department_id=row["department_code"],
                )
            )
            continue
        changes = {}
        if row["name"] and staff.name != row["name"]:
            changes["name"] = row["name"]
        if row["surname"] and staff.surname != row["surname"]:
            changes["surname"] = row["surname"]
        if staff.department_id != row["department_code"]:
            changes["department_id"] = row["department_code"]
        if staff.archived_at is not None:
            changes["archived_at"] = None
            unarchived += 1
        if changes:
            Staff.all_objects.filter(pk=staff.pk).update(**changes)
            updated += 1
    if new_staff:
        Staff.objects.bulk_create(new_staff)
        ids = dict(
            Staff.all_objects.filter(pin__in=[s.pin for s in new_staff]).values_list("pin", "id")
        )
        positions = {
            name: Position.objects.get_or_create(name=name)[0]
            for name in {derive_position_name(s.pin) for s in new_staff}
        }
        through = Staff.positions.through
        through.objects.bulk_create(
            [
                through(staff_id=ids[s.pin], position_id=positions[derive_position_name(s.pin)].pk)
                for s in new_staff
            ]
        )
        created = len(new_staff)
    return {"created": created, "updated": updated, "unarchived": unarchived}, errors


class StaffSyncView(APIView):
    authentication_classes = []
    permission_classes = [StaffSyncKeyPermission]

    @swagger_auto_schema(
        operation_summary="Создать или обновить сотрудников и отделы",
        operation_description=(
            "Для синхронизации из Commander. Отделы создаются по коду, у существующих "
            "меняется только название. Люди создаются по PIN, у существующих обновляются "
            "имя, фамилия, отдел; архивные возвращаются из архива. PIN из archive "
            "отправляются в архив (удалены из СКУД): строки и посещаемость остаются. "
            "Ничего не удаляет."
        ),
        request_body=StaffSyncRequestSerializer,
        responses={200: "Счётчики и ошибки", 400: "Неверный запрос", 403: "Ключ не разрешён"},
        tags=["Сотрудники"],
    )
    def post(self, request):
        serializer = StaffSyncRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        body = serializer.validated_data
        with transaction.atomic():
            departments = _sync_departments(body["departments"])
            people, errors = _sync_people(body["people"])
            archived = Staff.objects.filter(pin__in=body["archive"]).update(
                archived_at=timezone.now()
            )
        return Response(
            {"departments": departments, "people": people, "archived": archived, "errors": errors}
        )
