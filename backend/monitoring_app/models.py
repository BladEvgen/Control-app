import logging
import os
import shutil
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, cast

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Exists, OuterRef, Q
from django.db.models.fields.files import FieldFile
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.crypto import get_random_string
from django_admin_geomap import GeoItem
from rest_framework_simplejwt.tokens import RefreshToken

from django_settings.admin_theme import PALETTE_LABELS

User = get_user_model()

logger = logging.getLogger(__name__)


def boolean_field(default_value: bool, **kwargs: Any) -> models.BooleanField:
    field = models.BooleanField(**kwargs)
    field.default = default_value
    return field


class PasswordResetToken(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, verbose_name="Пользователь")
    token = models.CharField(max_length=64, unique=True, verbose_name="Токен")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    _used = boolean_field(False, verbose_name="Статус использования")

    @property
    def used(self):
        return self._used

    def is_valid(self):
        expiration_time = timezone.now() - timedelta(hours=1)
        return self.created_at > expiration_time and not self._used

    @used.setter
    def used(self, value: bool) -> None:
        self._used = value

    @staticmethod
    def generate_token(user):
        token = get_random_string(64)
        PasswordResetToken.objects.create(user=user, token=token)
        return token

    def save(self, *args, **kwargs):
        if self.pk:
            original = PasswordResetToken.objects.get(pk=self.pk)
            if original.token != self.token:
                self.token = original.token
        super().save(*args, **kwargs)

    class Meta:
        verbose_name = "Токен для сброса пароля"
        verbose_name_plural = "Токены для сброса паролей"


class PasswordResetRequestLog(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, verbose_name="Пользователь"
    )
    ip_address = models.GenericIPAddressField(verbose_name="IP-адрес")
    requested_at = models.DateTimeField(auto_now_add=True, verbose_name="Время запроса")

    @staticmethod
    def get_last_request_time(user, ip_address):
        last_request = (
            PasswordResetRequestLog.objects.filter(user=user, ip_address=ip_address)
            .order_by("-requested_at")
            .first()
        )
        return last_request.requested_at if last_request else None

    @staticmethod
    def log_request(user, ip_address):
        PasswordResetRequestLog.objects.create(user=user, ip_address=ip_address)

    @staticmethod
    def can_request_again(user, ip_address):
        last_request_time = PasswordResetRequestLog.get_last_request_time(user, ip_address)
        if not last_request_time:
            return True
        return timezone.now() >= last_request_time + timedelta(minutes=5)

    class Meta:
        verbose_name = "Лог запросов на сброс пароля"
        verbose_name_plural = "Логи запросов на сброс пароля"


class APIKey(models.Model):
    if TYPE_CHECKING:
        id: int

    key_name = models.CharField(
        max_length=100, null=False, blank=False, verbose_name="Название ключа"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        verbose_name="Создатель",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    key = models.CharField(max_length=256, editable=False, verbose_name="Ключ")
    is_active = boolean_field(True, editable=True, verbose_name="Статус активности")
    staff_sync_allowed = models.BooleanField(
        default=False,
        verbose_name="Синхронизация сотрудников",
        help_text="Ключ может добавлять, переводить и увольнять сотрудников через API.",
    )
    domain = models.CharField(
        max_length=63,
        blank=True,
        default="",
        verbose_name="Домен системы",
        help_text="Чей это ключ, например dot.medkrmu.kz. Пишется в «Источник» отметок.",
    )
    known_ips = models.CharField(
        max_length=255,
        blank=True,
        default="127.0.0.1",
        verbose_name="Известные IP",
        help_text="Через запятую. 127.0.0.1 — система на этом же сервере. "
        "Отметка с другого IP получит источник «IP …».",
    )

    def __str__(self):
        status = "Активен" if self.is_active else "Деактивирован"

        return f"Ключ: {self.key_name}  Статус активности: {status}"

    def save(self, *args, **kwargs):
        from monitoring_app import utils

        if not self.key:
            encrypted_key, _secret_key = utils.APIKeyUtility.generate_api_key(
                self.key_name, self.created_by
            )
            self.key = encrypted_key
        super(APIKey, self).save(*args, **kwargs)

    class Meta:
        verbose_name = "API Ключ"
        verbose_name_plural = "API Ключи"


class UserProfile(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
        verbose_name="Пользователь",
    )
    is_banned = boolean_field(False, verbose_name="Статус Блокировки")
    phonenumber = models.CharField(max_length=20, verbose_name="Номер телефона")
    last_login_ip = models.GenericIPAddressField(
        verbose_name="Последний IP-адрес входа", null=True, blank=True
    )

    def __str__(self):
        return f"{self.user.username} Profile"

    class Meta:
        verbose_name = "Профиль пользователя"
        verbose_name_plural = "Профили пользователей"


@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    _ = sender
    if created:
        UserProfile.objects.get_or_create(user=instance)


@receiver(post_save, sender=UserProfile)
def update_user_active_status(sender, instance, **kwargs):
    _ = sender
    if instance.is_banned:
        instance.user.is_active = False
    else:
        instance.user.is_active = True
    instance.user.save()


@receiver(post_delete, sender=UserProfile)
def delete_user_on_profile_delete(sender, instance, **kwargs):
    _ = sender
    user = instance.user
    user.delete()


@receiver(post_save, sender=UserProfile)
@receiver(post_delete, sender=UserProfile)
def update_jwt_token(sender, instance, **kwargs):
    _ = sender
    user = instance.user
    RefreshToken.for_user(user)


class FileCategory(models.Model):
    name = models.CharField(max_length=100, verbose_name="Название шаблона")
    slug = models.SlugField(unique=True, verbose_name="Ссылка")

    def __str__(self) -> str:
        return str(self.name)

    class Meta:
        verbose_name = "Категория файла"
        verbose_name_plural = "Категории файлов"


class ParentDepartment(models.Model):
    id = models.CharField(primary_key=True, verbose_name="Номер отдела", max_length=10)
    name = models.CharField(max_length=255, unique=True, verbose_name="Название отдела")
    date_of_creation = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")

    def __str__(self) -> str:
        return str(self.name)

    class Meta:
        verbose_name = "Родительский отдел"
        verbose_name_plural = "Родительские отделы"


class ChildDepartment(models.Model):
    if TYPE_CHECKING:
        parent_id: Optional[str]
        children: "models.Manager[ChildDepartment]"

    id = models.CharField(primary_key=True, verbose_name="Номер отдела", max_length=10)
    name = models.CharField(max_length=255, verbose_name="Название отдела")
    date_of_creation = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    parent = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="children",
        verbose_name="Родительский отдел",
    )

    def __str__(self) -> str:
        return str(self.name)

    def save(self, *args, **kwargs):
        if not self.id:
            existing_child_department = ChildDepartment.objects.filter(name=self.name).first()
            if existing_child_department:
                self.id = existing_child_department.id
                self.parent = existing_child_department.parent

        super().save(*args, **kwargs)

    def subtree_ids(self, include_self: bool = True) -> list:
        """Id всего поддерева одним запросом."""
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute(
                """
                WITH RECURSIVE subtree AS (
                    SELECT id FROM monitoring_app_childdepartment WHERE id = %s
                    UNION ALL
                    SELECT cd.id
                    FROM monitoring_app_childdepartment cd
                    JOIN subtree s ON cd.parent_id = s.id
                )
                SELECT id FROM subtree
                """,
                [self.pk],
            )
            ids = [row[0] for row in cursor.fetchall()]
        return ids if include_self else [i for i in ids if i != self.pk]

    def get_all_child_departments(self):
        descendant_ids = self.subtree_ids(include_self=False)
        if not descendant_ids:
            return []
        return list(ChildDepartment.objects.filter(id__in=descendant_ids))

    class Meta:
        verbose_name = "Подотдел"
        verbose_name_plural = "Подотделы"
        indexes = [
            models.Index(fields=["parent"]),
            models.Index(fields=["name"]),
        ]


class Position(models.Model):
    if TYPE_CHECKING:
        id: int

    name = models.CharField(
        max_length=255,
        blank=False,
        null=False,
        unique=True,
        verbose_name="Профессия",
        default="Сотрудник",
    )
    rate = models.DecimalField(
        max_digits=4, decimal_places=2, verbose_name="Ставка", default=Decimal("1")
    )

    def __str__(self):
        return f"{self.name} Ставка: {self.rate}"

    class Meta:
        verbose_name = "Должность"
        verbose_name_plural = "Должности"


def user_avatar_path(instance, filename):
    return f"user_images/{instance.pin}/{instance.pin}.{filename.split('.')[-1]}"


class StaffQuerySet(models.QuerySet):
    def active(self) -> "StaffQuerySet":
        return self.filter(archived_at__isnull=True)

    def archived(self) -> "StaffQuerySet":
        return self.filter(archived_at__isnull=False)


class StaffManager(models.Manager.from_queryset(StaffQuerySet)):  # type: ignore[misc]
    """Менеджер по умолчанию: отдаёт только неархивных сотрудников."""

    def get_queryset(self) -> StaffQuerySet:
        qs = cast(StaffQuerySet, super().get_queryset())
        return qs.filter(archived_at__isnull=True)


class Staff(models.Model):
    if TYPE_CHECKING:
        id: int
        department_id: Optional[str]
        user_id: Optional[int]

    pin = models.CharField(
        max_length=100,
        blank=False,
        null=False,
        unique=True,
        verbose_name="Id сотрудника",
        editable=False,
    )
    name = models.CharField(max_length=255, blank=False, null=False, verbose_name="Имя")
    surname = models.CharField(max_length=255, blank=False, null=False, verbose_name="Фамилия")
    department = models.ForeignKey(
        ChildDepartment, on_delete=models.SET_NULL, null=True, verbose_name="Отдел"
    )
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="staff_profile",
        verbose_name="Учётная запись в системе",
        help_text=(
            "Для дистанционщиков: работа в системе под этой учётной записью "
            "засчитывается как подтверждённое удалённое время (без кнопок и отчётов). "
            "Заполняется автоматически, если ФИО учётной записи однозначно совпадает."
        ),
    )
    date_of_creation = models.DateTimeField(
        default=timezone.now, editable=False, verbose_name="Дата добавления"
    )

    positions = models.ManyToManyField(Position, verbose_name="Должность")
    avatar = models.ImageField(
        upload_to=user_avatar_path,
        null=True,
        blank=True,
        verbose_name="Фото Пользователя",
        validators=[FileExtensionValidator(allowed_extensions=["jpg", "jpeg", "png"])],
    )
    FACE_PROFILE_STATE_READY = "ready"
    FACE_PROFILE_STATE_WEAK_GALLERY = "weak_gallery"
    FACE_PROFILE_STATE_BOOTSTRAP_REQUIRED = "bootstrap_required"
    FACE_PROFILE_STATE_CHOICES = [
        (FACE_PROFILE_STATE_READY, "Галерея для обычной верификации"),
        (FACE_PROFILE_STATE_WEAK_GALLERY, "Слабая галерея"),
        (FACE_PROFILE_STATE_BOOTSTRAP_REQUIRED, "Нужен базовый сбор углов"),
    ]
    face_profile_state = models.CharField(
        max_length=24,
        choices=FACE_PROFILE_STATE_CHOICES,
        default=FACE_PROFILE_STATE_READY,
        verbose_name="Состояние профиля Face ID",
        db_index=True,
    )
    archived_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name="Исключён из выгрузки",
        help_text=(
            "Дата, когда сотрудник перестал приходить во внешней выгрузке. "
            "Пока поле заполнено, запись заморожена: импорт её не обновляет, "
            "посещаемость не загружается, в API и отчёты она не попадает."
        ),
    )

    objects = StaffManager()
    all_objects = models.Manager()

    @property
    def is_active(self) -> bool:
        return self.archived_at is None

    def __str__(self):
        return f"{self.surname} {self.name}"

    def save(self, *args, **kwargs):
        if self.pk:
            old_avatar = Staff.all_objects.filter(pk=self.pk).values("avatar").first()
            avatar_field = cast(Optional[FieldFile], self.avatar)
            if (
                old_avatar
                and avatar_field is not None
                and avatar_field.name
                and old_avatar["avatar"] != avatar_field.name
            ):
                try:
                    old_avatar_path = os.path.join(settings.MEDIA_ROOT, old_avatar["avatar"])
                    if os.path.exists(old_avatar_path):
                        os.remove(old_avatar_path)
                except Exception as e:
                    logger.warning("Ошибка при удалении старой аватарки: %s", e)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        avatar_field = cast(Optional[FieldFile], self.avatar)
        if avatar_field is not None and avatar_field.name:
            avatar_path = getattr(avatar_field, "path", "")
            if avatar_path:
                avatar_dir = os.path.dirname(avatar_path)
                if os.path.exists(avatar_dir):
                    try:
                        shutil.rmtree(avatar_dir)
                    except Exception as e:
                        logger.warning("Ошибка при удалении директории с аватаркой: %s", e)
        return super().delete(*args, **kwargs)

    class Meta:
        verbose_name = "Сотрудник"
        verbose_name_plural = "Сотрудники"
        indexes = [
            models.Index(fields=["department"]),
            models.Index(fields=["pin"]),
            models.Index(fields=["department", "archived_at"]),
        ]


@receiver(post_delete, sender=Staff)
def delete_avatar_on_staff_delete(sender, instance, **kwargs):
    _ = sender
    avatar_field = cast(Optional[FieldFile], instance.avatar)
    if avatar_field is not None and avatar_field.name:
        avatar_path = getattr(avatar_field, "path", "")
        if avatar_path:
            avatar_dir = os.path.dirname(avatar_path)
            if os.path.exists(avatar_dir):
                try:
                    shutil.rmtree(avatar_dir)
                except Exception as e:
                    logger.warning(
                        "Ошибка при удалении директории с аватаркой после удаления сотрудника: %s",
                        e,
                    )
            return


def staff_face_sample_upload_to(instance: models.Model, filename: str) -> str:
    sample = cast("StaffFaceSample", instance)
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "jpg"
    if ext not in ("jpg", "jpeg", "png"):
        ext = "jpg"
    return f"user_images/{sample.staff.pin}/face_samples/{sample.staff.pin}_fs_{uuid.uuid4().hex[:12]}.{ext}"


class StaffFaceSample(models.Model):
    """Small set of trusted real-face captures for gallery_real.npy (not a photo archive)."""

    SOURCE_BOOTSTRAP_CAPTURE = "bootstrap_capture"
    SOURCE_ADMIN_CAPTURE = "admin_capture"
    SOURCE_SUCCESSFUL_VERIFY = "successful_verify_capture"
    SOURCE_LESSON_ATTENDANCE = "lesson_attendance"
    SOURCE_AVATAR = "avatar"
    SOURCE_CHOICES = [
        (SOURCE_BOOTSTRAP_CAPTURE, "Сбор Face Lab"),
        (SOURCE_ADMIN_CAPTURE, "Админ / карточка"),
        (SOURCE_SUCCESSFUL_VERIFY, "Успешная верификация"),
        (SOURCE_LESSON_ATTENDANCE, "Посещаемость"),
        (SOURCE_AVATAR, "Аватар"),
    ]
    ANGLE_FRONT = "front"
    ANGLE_LEFT = "left"
    ANGLE_RIGHT = "right"
    ANGLE_UNKNOWN = "unknown"
    ANGLE_CHOICES = [
        (ANGLE_FRONT, "Фронт"),
        (ANGLE_LEFT, "Чуть влево"),
        (ANGLE_RIGHT, "Чуть вправо"),
        (ANGLE_UNKNOWN, "Не указан"),
    ]

    staff = models.ForeignKey(
        Staff,
        on_delete=models.CASCADE,
        related_name="face_samples",
        verbose_name="Сотрудник",
    )
    image = models.ImageField(
        upload_to=staff_face_sample_upload_to,
        verbose_name="Кадр",
        validators=[FileExtensionValidator(allowed_extensions=["jpg", "jpeg", "png"])],
    )
    source = models.CharField(
        max_length=32,
        choices=SOURCE_CHOICES,
        default=SOURCE_BOOTSTRAP_CAPTURE,
        verbose_name="Источник",
    )
    angle = models.CharField(
        max_length=16,
        choices=ANGLE_CHOICES,
        default=ANGLE_UNKNOWN,
        verbose_name="Ракурс",
        db_index=True,
    )
    with_glasses = boolean_field(
        False,
        verbose_name="На кадре видны очки",
        help_text="Включите, если в этот момент сотрудник в очках — так эталон лучше совпадает с реальными проходами.",
    )
    pad_status = models.CharField(max_length=32, blank=True, default="", verbose_name="PAD статус")
    quality_passed = boolean_field(False, verbose_name="Качество пройдено")
    is_trusted = boolean_field(True, verbose_name="Доверенный")
    is_active = boolean_field(True, verbose_name="Активен", db_index=True)
    embedding_ready = boolean_field(
        False,
        verbose_name="Эмбеддинг учтён в gallery_real (после команды)",
    )
    probe_eyeglasses_likely = models.BooleanField(
        null=True,
        blank=True,
        verbose_name="Парсер: вероятны очки",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создано")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлено")

    class Meta:
        verbose_name = "Эталонный кадр лица"
        verbose_name_plural = "Эталонные кадры лица"
        indexes = [
            models.Index(fields=["staff", "is_active", "is_trusted"]),
            models.Index(fields=["staff", "angle", "is_active"]),
        ]

    def __str__(self) -> str:
        return f"{self.staff.pin} {self.angle} ({self.source})"


class StaffFaceMask(models.Model):
    staff = models.OneToOneField(Staff, on_delete=models.CASCADE, related_name="face_mask")
    mask_encoding = models.JSONField(verbose_name="Вектор лица", blank=False, null=False)
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Дата обновления")

    class Meta:
        verbose_name = "Маска лица сотрудника"
        verbose_name_plural = "Маски лиц сотрудников"

    def __str__(self):
        return f"Face mask for {self.staff.name} {self.staff.surname} {self.staff.pin}"


class AbsentReason(models.Model):
    if TYPE_CHECKING:
        id: int

        def get_reason_display(self) -> str: ...

    ABSENT_REASON_CHOICES = [
        ("business_trip", "Командировка"),
        ("sick_leave", "Болезнь"),
        ("other", "Другая причина"),
    ]

    staff = models.ForeignKey(
        Staff,
        on_delete=models.CASCADE,
        related_name="absences",
        verbose_name="Сотрудник",
    )
    reason = models.CharField(
        max_length=20, choices=ABSENT_REASON_CHOICES, verbose_name="Причина отсутствия"
    )
    start_date = models.DateField(verbose_name="Дата начала")
    end_date = models.DateField(verbose_name="Дата окончания")
    approved = boolean_field(False, verbose_name="Утверждено")
    document = models.FileField(
        upload_to="absence_documents/",
        null=True,
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=["pdf", "jpg", "jpeg", "png"])],
        verbose_name="Документ",
    )

    def save(self, *args, **kwargs):
        from monitoring_app import utils

        if self.reason == "business_trip":
            self.approved = True
        elif self.reason == "sick_leave" and self.document:
            self.approved = True

        if self.document:
            self.document.name = utils.transliterate(self.document.name)

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.staff} - {self.get_reason_display()} ({self.start_date} - {self.end_date})"

    class Meta:
        indexes = [
            models.Index(fields=["staff", "start_date", "end_date"]),
            models.Index(fields=["approved"]),
        ]
        verbose_name = "Уважительная причина отсутствия"
        verbose_name_plural = "Уважительные причины отсутствия"


class RemoteWork(models.Model):
    if TYPE_CHECKING:
        staff_id: int

    staff = models.ForeignKey(
        Staff,
        on_delete=models.CASCADE,
        related_name="remote_work",
        verbose_name="Сотрудник",
    )
    start_date = models.DateField(verbose_name="Дата начала", null=True, blank=True)
    end_date = models.DateField(verbose_name="Дата окончания", null=True, blank=True)
    permanent_remote = boolean_field(False, verbose_name="Постоянная дистанционная работа")
    credit_percent = models.PositiveSmallIntegerField(
        default=100,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name="Зачёт без подтверждения СКУД, % нормы",
        help_text=(
            "Сколько процентов дневной нормы засчитывать за работу из дома, которую "
            "терминалы не видят. Время, отмеченное терминалами, засчитывается всегда; "
            "удалённо добирается только недостающее до нормы, но не больше этой доли."
        ),
    )

    def covers(self, day: date) -> bool:
        if self.permanent_remote:
            return True
        return bool(self.start_date and self.end_date and self.start_date <= day <= self.end_date)

    def clean(self):
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValidationError("Дата начала не может быть больше даты окончания.")
        if self.permanent_remote and (self.start_date or self.end_date):
            raise ValidationError("Постоянная дистанционная работа не требует указания дат.")

    def __str__(self):
        return f"{self.staff} - {self.get_remote_status()}"

    def get_remote_status(self):
        return (
            "Постоянная дистанционная работа"
            if self.permanent_remote
            else f"Дистанционная работа ({self.start_date} - {self.end_date})"
        )

    class Meta:
        indexes = [
            models.Index(fields=["staff", "start_date", "end_date"]),
            models.Index(fields=["permanent_remote"]),
        ]
        verbose_name = "Дистанционная работа"
        verbose_name_plural = "Дистанционная работа"


class RemoteActivityDay(models.Model):
    """Цифровая явка: интервалы работы сотрудника в системе за календарный день.

    Пишется middleware автоматически. Запросы с разрывом ≤ ACTIVITY_SESSION_GAP
    продлевают текущий интервал, больший разрыв открывает новый.
    """

    staff = models.ForeignKey(
        Staff, on_delete=models.CASCADE, related_name="activity_days", verbose_name="Сотрудник"
    )
    day = models.DateField(verbose_name="День")
    intervals = models.JSONField(default=list, verbose_name="Интервалы активности (ISO)")
    active_seconds = models.PositiveIntegerField(default=0, verbose_name="Активность, сек")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["staff", "day"], name="uniq_activity_day")]
        verbose_name = "Активность в системе"
        verbose_name_plural = "Активность в системе"

    def __str__(self):
        return f"{self.staff} — {self.day}: {self.active_seconds // 60} мин"


def _int_setting(default: int, low: int, high: int, title: str, help_text: str = ""):
    return models.PositiveIntegerField(
        default=default,
        validators=[MinValueValidator(low), MaxValueValidator(high)],
        verbose_name=title,
        help_text=help_text,
    )


def _float_setting(default: float, low: float, high: float, title: str, help_text: str = ""):
    return models.FloatField(
        default=default,
        validators=[MinValueValidator(low), MaxValueValidator(high)],
        verbose_name=title,
        help_text=help_text,
    )


class SingletonSettings(models.Model):
    """Одна строка настроек (pk=1). Код читает её через monitoring_app.conf.conf."""

    class Meta:
        abstract = True

    changed_fields: frozenset = frozenset()

    def save(self, *args, **kwargs):
        self.pk = 1
        old = type(self).objects.filter(pk=1).values().first() or {}
        self.changed_fields = frozenset(k for k, v in old.items() if getattr(self, k) != v)
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self) -> str:
        return str(self._meta.verbose_name)


class AttendanceSettings(SingletonSettings):
    """Расчёт посещаемости: СКУД, занятия, промежутки между отметками."""

    turnstile_only = models.BooleanField(
        default=True,
        verbose_name="Отчёт только по турникетам",
        help_text=(
            "Вкл: приход/уход и время в здании считаются только по турникетам "
            "(какие устройства турникеты, указано в разделе «Устройства СКУД»); "
            "нет турникета — нет на работе. "
            "Выкл: берутся все устройства (лифты, ЦОС), последний в выгрузке — уход. "
            "История перемещений всегда содержит все устройства. "
            "После сохранения отчётные поля пересчитываются в фоне."
        ),
    )

    shared_point_radius_m = models.FloatField(
        default=1.0,
        validators=[MinValueValidator(0), MaxValueValidator(50)],
        verbose_name="Радиус «одной точки», м",
        help_text=(
            "Отметки разных студентов одного занятия ближе этого расстояния считаются одной "
            "точкой (цепочка «по очереди с одного телефона»). 0 — только полное совпадение "
            "координат. Последние две недели пересчитаются сами за 5 минут, более ранние — "
            "командой rebuild_shared_point_chains --date-from ГГГГ-ММ-ДД."
        ),
    )

    attendance_repeat_tap_seconds = _int_setting(
        120,
        0,
        3600,
        "Повторное прикладывание карты, с",
        "Второе касание того же устройства за это время не считается новым проходом. Например, человек приложил карту дважды подряд.",
    )
    attendance_ambiguous_exit_grace_minutes = _int_setting(
        45,
        0,
        720,
        "Переход через ЦОС, мин",
        "Человек вышел через ЦОС и за это время вошёл снова: это переход между зданиями, а не уход.",
    )
    attendance_write_hmac_ttl_seconds = _int_setting(
        300,
        1,
        86400,
        "Срок подписи ручной отметки, с",
        "Сколько действует подписанный запрос внешней системы на запись посещаемости.",
    )
    lesson_attendance_auto_close_default_minutes = _int_setting(
        5,
        1,
        720,
        "Закрывать занятие днём через, мин",
        "Через сколько минут после отметки занятие закроется само.",
    )
    lesson_attendance_auto_close_evening_start_hour = _int_setting(
        18, 0, 23, "Вечер начинается в, ч", "С этого часа действует вечерний срок."
    )
    lesson_attendance_auto_close_evening_minutes = _int_setting(
        5, 1, 720, "Закрывать занятие вечером через, мин", "Срок для занятий, начатых вечером."
    )
    lesson_attendance_auto_close_late_start_hour = _int_setting(
        20, 0, 23, "Поздний вечер начинается в, ч", "Не раньше начала вечера."
    )
    lesson_attendance_auto_close_late_minutes = _int_setting(
        5,
        1,
        720,
        "Закрывать занятие поздно вечером через, мин",
        "Срок для занятий, начатых поздно вечером.",
    )
    lesson_bridge_full_minutes = _int_setting(
        150,
        0,
        1440,
        "Промежуток засчитывается полностью до, мин",
        "Время между двумя подтверждёнными отметками занятий.",
    )
    lesson_bridge_limit_minutes = _int_setting(
        360,
        0,
        1440,
        "Промежуток засчитывается частично до, мин",
        "Всё, что дольше, не засчитывается.",
    )
    lesson_bridge_decay = _float_setting(
        0.5, 0, 1, "Доля частичного зачёта", "0.5 означает половину времени сверх полного зачёта."
    )
    lesson_bridge_radius_m = _int_setting(
        300,
        0,
        100000,
        "Другой корпус дальше, м",
        "Если отметки дальше друг от друга, из промежутка вычитается дорога.",
    )
    lesson_travel_base_minutes = _int_setting(
        15, 0, 600, "Дорога: ожидание, мин", "Сколько в среднем ждут транспорт."
    )
    lesson_travel_min_per_km = _float_setting(
        4.0,
        0,
        60,
        "Дорога: минут на километр",
        "4 минуты на километр примерно равны автобусу в пробках.",
    )
    lesson_travel_max_minutes = _int_setting(
        60, 0, 600, "Дорога: не больше, мин", "Дольше этого дорога не вычитается."
    )

    def clean(self):
        if self.lesson_bridge_limit_minutes < self.lesson_bridge_full_minutes:
            raise ValidationError(
                {"lesson_bridge_limit_minutes": "Не может быть меньше полного зачёта."}
            )
        if (
            self.lesson_attendance_auto_close_late_start_hour
            < self.lesson_attendance_auto_close_evening_start_hour
        ):
            raise ValidationError(
                {"lesson_attendance_auto_close_late_start_hour": "Не может быть раньше вечера."}
            )

    @classmethod
    def report_mode(cls) -> str:
        return "turnstile" if cls.load().turnstile_only else "all"

    class Meta:
        verbose_name = "Настройки посещаемости"
        verbose_name_plural = "Настройки посещаемости"


class SkudDevice(models.Model):
    """Устройство СКУД. Роль назначает человек, выгрузка пишет только подсказку."""

    ROLE_UNSET = ""
    ROLE_ENTRY = "entry"
    ROLE_EXIT = "exit"
    ROLE_INNER = "inner"
    ROLE_BRIDGE_EXIT = "bridge_exit"
    ROLE_BRIDGE_ENTRY = "bridge_entry"
    ROLE_CHOICES = (
        (ROLE_UNSET, "Не назначена"),
        (ROLE_ENTRY, "Турникет: вход"),
        (ROLE_EXIT, "Турникет: выход"),
        (ROLE_INNER, "Внутреннее: лифт, терминал"),
        (ROLE_BRIDGE_EXIT, "Переход: выход"),
        (ROLE_BRIDGE_ENTRY, "Переход: вход"),
    )

    serial = models.CharField(max_length=64, unique=True, verbose_name="Серийный номер")
    area = models.CharField(max_length=300, blank=True, verbose_name="Зона")
    role = models.CharField(
        max_length=16,
        blank=True,
        default=ROLE_UNSET,
        choices=ROLE_CHOICES,
        verbose_name="Роль",
        help_text=(
            "Приход и уход считаются по турникетам. Внутренние устройства и устройства без роли "
            "видны только в истории перемещений. «Переход» нужен для ЦОС: выход через него "
            "становится уходом, если человек вскоре не вернулся."
        ),
    )
    suggested_role = models.CharField(
        max_length=16,
        blank=True,
        default=ROLE_UNSET,
        editable=False,
        choices=ROLE_CHOICES,
        verbose_name="Подсказка",
    )
    manual_direction = models.CharField(
        max_length=8,
        blank=True,
        default="",
        choices=(("", "Не использовать"), ("entry", "Приход"), ("exit", "Уход")),
        verbose_name="Ручные отметки",
        help_text=(
            "Внешняя система записывает посещаемость без прохода. Здесь указано, может ли это "
            "устройство быть приходом или уходом в такой записи."
        ),
    )
    last_seen = models.DateField(
        null=True, blank=True, editable=False, verbose_name="Последние проходы"
    )
    initial_role = models.CharField(
        max_length=16, blank=True, default=ROLE_UNSET, editable=False, choices=ROLE_CHOICES
    )
    initial_direction = models.CharField(max_length=8, blank=True, default="", editable=False)

    role_changed = False

    def save(self, *args, **kwargs):
        fields = kwargs.get("update_fields")
        if fields is None or "role" in fields:
            old = SkudDevice.objects.filter(pk=self.pk).values_list("role", flat=True).first()
            self.role_changed = (old or self.ROLE_UNSET) != self.role
        else:
            self.role_changed = False
        super().save(*args, **kwargs)

    @property
    def has_hint(self) -> bool:
        """Подсказка расходится с ролью; роли перехода по проходам не угадываются."""
        return bool(self.suggested_role) and self.role not in (
            self.suggested_role,
            self.ROLE_BRIDGE_EXIT,
            self.ROLE_BRIDGE_ENTRY,
        )

    def __str__(self) -> str:
        return f"{self.serial} ({self.area or 'зона неизвестна'})"

    class Meta:
        verbose_name = "Устройство СКУД"
        verbose_name_plural = "Устройства СКУД"
        ordering = ("area", "serial")


class FaceSettings(SingletonSettings):
    """Распознавание лиц и проверка подлинности фото."""

    face_verify_threshold = _float_setting(
        0.5,
        0,
        1,
        "Порог проверки лица",
        "Насколько лицо должно совпасть с эталоном. Выше: строже, но больше отказов своим.",
    )
    face_verify_impostor_gap_enable = models.BooleanField(
        default=True,
        verbose_name="Сравнивать с похожими людьми",
        help_text="Отказывать, если лицо почти так же похоже на другого сотрудника.",
    )
    face_verify_impostor_gap_min = _float_setting(
        0.05,
        0,
        1,
        "Отрыв от похожего человека при проверке",
        "Насколько своё сходство должно быть выше, чем у самого похожего другого человека.",
    )
    face_recognition_threshold = _float_setting(
        0.5,
        0,
        1,
        "Порог поиска по фото",
        "Насколько лицо должно совпасть, чтобы найти человека среди всех.",
    )
    face_recognition_min_neighbor_gap = _float_setting(
        0.05,
        0,
        1,
        "Отрыв от второго кандидата при поиске",
        "Если двое похожи почти одинаково, система никого не назовёт.",
    )
    staff_login_replay_cosine = _float_setting(
        0.97,
        0,
        1,
        "Порог повтора кадра при входе",
        "Если новый кадр похож на прежний сильнее этого значения, вход считается повтором записи.",
    )
    face_verify_probe_det_score_min = _float_setting(
        0.35,
        0,
        1,
        "Минимальная уверенность, что в кадре лицо",
        "Ниже этого значения система считает, что лица в кадре нет.",
    )
    face_verify_probe_face_area_ratio_min = _float_setting(
        0.008,
        0,
        1,
        "Минимальная доля лица в кадре",
        "0.008 означает 0.8% площади кадра. Меньшие лица не проверяются.",
    )
    face_verify_probe_max_abs_yaw = _float_setting(
        40.0, 0, 90, "Поворот головы не больше, °", "0 отключает проверку."
    )
    face_verify_probe_max_abs_pitch = _float_setting(
        35.0, 0, 90, "Наклон головы не больше, °", "0 отключает проверку."
    )
    face_parsing_enable = models.BooleanField(
        default=True,
        verbose_name="Определять очки",
        help_text="Нужно, чтобы сравнивать фото в очках с фото в очках.",
    )
    face_parsing_use_for_api = models.BooleanField(
        default=True,
        verbose_name="Определять очки при проверке через API",
        help_text="Выключите, если проверка через API работает медленно.",
    )
    face_parsing_glasses_frac_min = _float_setting(
        0.00035, 0, 1, "Доля пикселей очков", "С какой доли считать, что человек в очках."
    )
    photo_pad_device = models.CharField(
        max_length=8,
        default="auto",
        choices=(("auto", "Автоматически"), ("cpu", "Процессор"), ("cuda", "Видеокарта")),
        verbose_name="На чём проверять фото",
        help_text="Оставьте «Автоматически», если не знаете точно, что есть видеокарта.",
    )
    photo_pad_hourly_batch_size = _int_setting(
        200, 1, 5000, "Фото в одной пачке", "Чем больше, тем реже система пишет о ходе проверки."
    )
    photo_pad_hourly_max_records = _int_setting(
        400, 1, 50000, "Фото за один почасовой запуск", "Остальные проверятся в следующий час."
    )
    photo_pad_ws_scan_enabled = models.BooleanField(
        default=True,
        verbose_name="Проверять фото сразу после загрузки",
        help_text="Если выключить, фото проверит только почасовой запуск.",
    )
    photo_pad_ws_scan_flush_delay = _float_setting(
        0.8,
        0.1,
        60,
        "Пауза перед проверкой, с",
        "Сколько ждать следующих фото, чтобы проверить их вместе.",
    )
    photo_pad_ws_scan_max_wait = _float_setting(
        2.5,
        0.1,
        300,
        "Ждать новых фото не дольше, с",
        "После этого проверка начнётся, даже если фото продолжают приходить.",
    )
    photo_pad_ws_scan_max_items = _int_setting(
        60, 1, 1000, "Фото в одной проверке не больше", "Остальные попадут в следующую проверку."
    )
    photo_pad_ws_scan_lock_ttl = _int_setting(
        180, 10, 3600, "Не проверять фото повторно, с", "Защита от двойной проверки одного фото."
    )
    face_bootstrap_max_active_samples = _int_setting(
        5,
        0,
        100,
        "Эталонных фото на человека",
        "Сколько снимков из регистрации лица участвует в сравнении.",
    )
    face_sample_dedupe_max_cos = _float_setting(
        0.992,
        0,
        1,
        "Эталон считается дубликатом от",
        "Слишком похожий снимок не добавляется: нового в нём нет.",
    )
    face_runtime_include_face_samples = models.BooleanField(
        default=True,
        verbose_name="Использовать эталонные фото при сравнении",
        help_text="Если выключить, останутся аватар и галерея.",
    )
    face_runtime_add_centroid_prototypes = models.BooleanField(
        default=True,
        verbose_name="Добавлять усреднённое лицо",
        help_text="Сглаживает случайные неудачные снимки.",
    )
    face_runtime_centroid_min_rows = _int_setting(
        2, 2, 100, "Фото для усреднения не меньше", "При меньшем числе фото лицо не усредняется."
    )
    face_training_include_lesson_attendance = models.BooleanField(
        default=True,
        verbose_name="Брать фото с занятий",
        help_text="Фото с занятий пополняют галерею человека.",
    )
    face_training_lesson_attendance_max = _int_setting(
        80, 0, 10000, "Фото с занятий на человека не больше", "0 означает не брать."
    )
    face_gallery_enrollment_pad_validate = models.BooleanField(
        default=True,
        verbose_name="Проверять подлинность фото",
        help_text="Фото с экрана и распечатки не попадут в галерею.",
    )
    face_gallery_enrollment_pad_max_risk = _float_setting(
        0.42, 0, 1, "Риск подделки не больше", "От 0 (точно настоящее) до 1 (точно подделка)."
    )
    face_gallery_enrollment_det_score_min = _float_setting(
        0.45, 0, 1, "Уверенность, что на фото лицо, не меньше"
    )
    face_gallery_enrollment_face_area_ratio_min = _float_setting(
        0.012, 0, 1, "Доля лица на фото не меньше"
    )
    face_gallery_enrollment_blur_min = _float_setting(
        18.0, 0, 10000, "Резкость не меньше", "0 отключает проверку."
    )
    face_gallery_enrollment_brightness_min = _float_setting(
        30.0, 0, 255, "Яркость не меньше", "От 0 (чёрный) до 255 (белый)."
    )
    face_gallery_enrollment_brightness_max = _float_setting(
        232.0, 0, 255, "Яркость не больше", "255 отключает проверку."
    )
    face_gallery_enrollment_max_abs_yaw = _float_setting(
        38.0, 0, 90, "Поворот головы на фото не больше, °"
    )
    face_gallery_enrollment_max_abs_pitch = _float_setting(
        32.0, 0, 90, "Наклон головы на фото не больше, °"
    )
    face_gallery_attendance_min_anchor_cos = _float_setting(
        0.54, 0, 1, "Сходство фото с занятия с эталоном не меньше"
    )
    face_gallery_attendance_min_no_anchor_count = _int_setting(
        3, 1, 100, "Фото с занятий без эталона не меньше"
    )
    face_gallery_enrollment_min_centroid_cos = _float_setting(
        0.46, 0, 1, "Сходство с усреднённым лицом не меньше"
    )
    face_gallery_real_dedupe_max_cos = _float_setting(0.9975, 0, 1, "Фото считается дубликатом от")
    face_gallery_real_max_prototypes = _int_setting(
        48, 1, 1000, "Фото в галерее на человека не больше"
    )
    face_gallery_real_meta_accepted_detail_limit = _int_setting(
        48, 0, 10000, "Принятых фото в отчёте"
    )
    face_gallery_real_meta_rejected_detail_limit = _int_setting(
        24, 0, 10000, "Отклонённых фото в отчёте"
    )

    class Meta:
        verbose_name = "Настройки лиц и фото"
        verbose_name_plural = "Настройки лиц и фото"


class SystemSettings(SingletonSettings):
    """Вход в систему, загрузка фото, озвучка, оформление админки."""

    jwt_session_max_hours = _int_setting(
        12, 1, 720, "Сеанс на сайте не дольше, ч", "После этого нужно войти заново."
    )
    staff_jwt_session_max_hours = _int_setting(
        10,
        1,
        720,
        "Сеанс сотрудника не дольше, ч",
        "После этого сотрудник снова подтверждает лицо.",
    )
    staff_jwt_access_minutes = _int_setting(
        15,
        1,
        1440,
        "Токен сотрудника обновляется каждые, мин",
        "Меньше: безопаснее, но больше запросов к серверу.",
    )
    staff_jwt_refresh_minutes = _int_setting(
        120, 1, 43200, "Сотрудника без активности отключать через, мин"
    )
    staff_avatar_upload_max_mb = _int_setting(
        12, 1, 50, "Фото профиля не больше, МБ", "Фото с телефона обычно 3–8 МБ."
    )
    staff_upload_max_megapixels = _int_setting(
        36, 1, 200, "Фото не больше, мегапикселей", "Камера на 12 Мп даёт снимок 4000 × 3000."
    )
    staff_upload_jpeg_quality = _int_setting(
        92,
        1,
        100,
        "Качество сохранённых фото, %",
        "Ниже 80 заметны искажения, и лицо распознаётся хуже.",
    )
    face_lab_edge_tts_voice_ru = models.CharField(
        max_length=100,
        default="ru-RU-SvetlanaNeural",
        choices=(
            ("ru-RU-SvetlanaNeural", "Светлана, женский"),
            ("ru-RU-DmitryNeural", "Дмитрий, мужской"),
        ),
        verbose_name="Голос: русский",
    )
    face_lab_edge_tts_voice_kk = models.CharField(
        max_length=100,
        default="kk-KZ-AigulNeural",
        choices=(
            ("kk-KZ-AigulNeural", "Айгуль, женский"),
            ("kk-KZ-DauletNeural", "Даулет, мужской"),
        ),
        verbose_name="Голос: казахский",
    )
    face_lab_edge_tts_voice_en = models.CharField(
        max_length=100,
        default="en-US-JennyNeural",
        choices=(
            ("en-US-JennyNeural", "Дженни, женский"),
            ("en-US-AriaNeural", "Ария, женский"),
            ("en-US-AvaNeural", "Ава, женский"),
            ("en-US-GuyNeural", "Гай, мужской"),
            ("en-US-AndrewNeural", "Эндрю, мужской"),
        ),
        verbose_name="Голос: английский",
    )
    admin_primary_color = models.CharField(
        max_length=20,
        default="teal",
        choices=tuple(PALETTE_LABELS.items()),
        verbose_name="Цвет админки",
        help_text="Для тех, кто не выбрал свой цвет.",
    )

    def clean(self):
        if self.staff_jwt_refresh_minutes < self.staff_jwt_access_minutes:
            raise ValidationError(
                {"staff_jwt_refresh_minutes": "Не может быть меньше срока обновления токена."}
            )

    class Meta:
        verbose_name = "Системные настройки"
        verbose_name_plural = "Системные настройки"


class StaffAttendance(models.Model):
    """
    Посещаемость по СКУД: одна запись на (сотрудник, дата выгрузки).

    date_at — дата выгрузки (день, когда задача в 04:00 сохранила данные).
    first_in / last_out — фактические время первого входа и последнего выхода
    за рабочий день (date_at - 1). Пример: запись с date_at=28.02 содержит
    first_in/last_out за 27.02 (например 09:00 и 18:00 27.02).
    """

    if TYPE_CHECKING:
        id: int
        staff_id: int

    staff = models.ForeignKey(
        Staff,
        on_delete=models.CASCADE,
        related_name="attendance",
        verbose_name="Сотрудник",
        editable=False,
    )
    date_at = models.DateField(
        verbose_name="Дата добавления записи в Таблицу",
        editable=False,
    )
    first_in = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Время первого входа",
        editable=True,
        default=None,
    )
    last_out = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Время последнего выхода",
        editable=True,
        default=None,
    )

    absence_reason = models.ForeignKey(
        AbsentReason,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        verbose_name="Причина отсутствия",
    )

    area_name_in = models.CharField(
        null=True, blank=True, max_length=300, verbose_name="Зона входа"
    )
    area_name_out = models.CharField(
        null=True, blank=True, max_length=300, verbose_name="Зона выхода"
    )
    effective_work_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name="Эффективное время в здании (сек)",
        help_text="Сумма интервалов «внутри» по устройствам выхода (с учётом режима отчёта).",
    )
    area_sequence = models.JSONField(
        null=True,
        blank=True,
        verbose_name="Цепочка зон (для карты перемещений)",
        help_text="Список {t, area} в хронологическом порядке.",
    )
    effective_work_intervals = models.JSONField(
        null=True,
        blank=True,
        verbose_name="Интервалы «в здании» (для объединения с LA)",
        help_text="Список {start, end} в ISO формате для вычитания пересечений с занятиями.",
    )
    report_variants = models.JSONField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="Варианты отчёта (все устройства / только турникеты)",
        help_text=(
            "{'all': {...}, 'turnstile': {...}} — отчётные поля по обоим режимам. "
            "first_in/last_out/area_name_*/effective_* = вариант активного режима "
            "AttendanceSettings.turnstile_only."
        ),
    )

    def __str__(self) -> str:
        attendance_value = self.date_at
        formatted_date = (
            attendance_value.strftime("%d-%m-%Y")
            if isinstance(attendance_value, date)
            else str(attendance_value)
        )
        return f"{self.staff} {formatted_date}"

    def save(self, *args, **kwargs):
        if "force_insert" in kwargs:
            kwargs.pop("force_insert")

        if self.pk and not self._state.adding:
            orig = StaffAttendance.objects.get(pk=self.pk)
            if (
                self.first_in != orig.first_in or self.last_out != orig.last_out
            ) and "admin" in kwargs:
                raise ValidationError("Нельзя изменять поля first_in и last_out через админку.")

        super().save(*args, **kwargs)

    class Meta:
        unique_together = [["staff", "date_at"]]
        indexes = [
            models.Index(fields=["staff", "date_at"]),
            models.Index(fields=["date_at", "staff"], name="stfatt_date_staff_idx"),
            models.Index(fields=["date_at"]),
            models.Index(
                fields=["date_at", "area_name_in", "area_name_out"],
                name="stfatt_date_area_idx",
            ),
            models.Index(fields=["first_in"]),
            models.Index(fields=["last_out"]),
            models.Index(
                fields=["date_at", "staff"],
                name="stfatt_date_staff_recent_idx",
                condition=Q(date_at__gte=date(2024, 9, 1)),
            ),
        ]
        verbose_name = "Посещаемость сотрудника"
        verbose_name_plural = "Посещаемость сотрудников"


class LessonAttendance(models.Model, GeoItem):
    if TYPE_CHECKING:
        id: int
        staff_id: int
        photo_manual_by_id: Optional[int]

    PHOTO_SPOOF_STATUS_PENDING = "pending"
    PHOTO_SPOOF_STATUS_CLEAN = "clean"
    PHOTO_SPOOF_STATUS_REVIEW = "review"
    PHOTO_SPOOF_STATUS_SUSPICIOUS = "suspicious"
    PHOTO_SPOOF_STATUS_ERROR = "error"

    PHOTO_SPOOF_STATUS_CHOICES = [
        (PHOTO_SPOOF_STATUS_PENDING, "Ожидает проверки"),
        (PHOTO_SPOOF_STATUS_CLEAN, "Нормальное"),
        (PHOTO_SPOOF_STATUS_REVIEW, "На ручную проверку"),
        (PHOTO_SPOOF_STATUS_SUSPICIOUS, "Подозрительное (авто)"),
        (PHOTO_SPOOF_STATUS_ERROR, "Ошибка проверки"),
    ]

    PHOTO_MANUAL_VERDICT_NONE = "none"
    PHOTO_MANUAL_VERDICT_CLEAN = "clean"
    PHOTO_MANUAL_VERDICT_SUSPICIOUS = "suspicious"

    PHOTO_MANUAL_VERDICT_CHOICES = [
        (PHOTO_MANUAL_VERDICT_NONE, "Нет ручного вердикта"),
        (PHOTO_MANUAL_VERDICT_CLEAN, "Нормальное"),
        (PHOTO_MANUAL_VERDICT_SUSPICIOUS, "Подозрительное (ручное)"),
    ]
    SOURCE_COMMANDER = "commander.medkrmu.kz"
    SOURCE_MAX_LENGTH = 63
    REPORT_FILTER_CACHE_VERSION = "lesson_day_ban_v1"

    PHOTO_SUSPICIOUS_FOR_REPORTS_Q = Q(photo_manual_verdict=PHOTO_MANUAL_VERDICT_SUSPICIOUS) | (
        Q(photo_manual_verdict=PHOTO_MANUAL_VERDICT_NONE)
        & Q(photo_spoof_status=PHOTO_SPOOF_STATUS_SUSPICIOUS)
    )

    @classmethod
    def suspicious_for_reports_day_subquery(cls):
        return cls.objects.filter(
            cls.PHOTO_SUSPICIOUS_FOR_REPORTS_Q,
            staff_id=OuterRef("staff_id"),
            date_at=OuterRef("date_at"),
        )

    @classmethod
    def exclude_report_invalid_days(cls, queryset=None):
        if queryset is None:
            queryset = cls.objects.all()
        return queryset.annotate(
            _report_has_invalid_lesson_day=Exists(cls.suspicious_for_reports_day_subquery())
        ).filter(_report_has_invalid_lesson_day=False)

    staff = models.ForeignKey(
        Staff,
        on_delete=models.CASCADE,
        related_name="lesson_attendance",
        verbose_name="Сотрудник",
    )
    subject_name = models.CharField(
        verbose_name="Название предмета",
        max_length=300,
    )
    tutor_id = models.IntegerField(verbose_name="Id преподавателя")
    tutor = models.CharField(verbose_name="ФИО преподавателя", max_length=300)
    first_in = models.DateTimeField(verbose_name="Время начала занятия", null=False)
    last_out = models.DateTimeField(verbose_name="Время окончания занятия", null=True, blank=True)
    latitude = models.FloatField(
        verbose_name="Широта",
        help_text="Примерные координаты в радиусе 300 метров",
    )
    longitude = models.FloatField(
        verbose_name="Долгота",
        help_text="Примерные координаты в радиусе 300 метров",
    )
    date_at = models.DateField(verbose_name="Дата занятия", default=timezone.now)
    duration_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name="Длительность занятия (сек)",
        help_text="last_out − first_in, заполняется при сохранении.",
    )
    staff_image_path = models.CharField(
        max_length=500,
        verbose_name="Путь к фотографии сотрудника",
        null=True,
        blank=True,
    )
    source = models.CharField(
        max_length=SOURCE_MAX_LENGTH,
        default="",
        blank=True,
        db_index=True,
        verbose_name="Источник",
        help_text="Домен системы по её API-ключу. «IP …» — запрос с незнакомого адреса. "
        "Пусто — источник не записан.",
    )
    photo_spoof_status = models.CharField(
        max_length=16,
        choices=PHOTO_SPOOF_STATUS_CHOICES,
        default=PHOTO_SPOOF_STATUS_PENDING,
        db_index=True,
        verbose_name="Статус антифрод проверки фото",
    )
    photo_spoof_score = models.FloatField(
        null=True,
        blank=True,
        verbose_name="Скор антифрод проверки",
    )
    photo_spoof_tags = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Теги антифрод проверки",
    )
    photo_spoof_checked_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name="Время последней антифрод проверки",
    )
    photo_spoof_model_version = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_index=True,
        verbose_name="Версия антифрод модели",
    )
    photo_trust_confirmed = models.BooleanField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name="Итог доверия фото (авто)",
    )
    photo_manual_verdict = models.CharField(
        max_length=16,
        choices=PHOTO_MANUAL_VERDICT_CHOICES,
        default=PHOTO_MANUAL_VERDICT_NONE,
        db_index=True,
        verbose_name="Ручной вердикт по фото",
    )
    photo_manual_comment = models.TextField(
        blank=True,
        default="",
        verbose_name="Комментарий ручного вердикта",
    )
    photo_manual_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="lesson_attendance_manual_verdicts",
        verbose_name="Кто выставил ручной вердикт",
    )
    photo_manual_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name="Когда выставлен ручной вердикт",
    )

    @property
    def image_url(self):
        if self.staff_image_path:
            path_value = Path(str(self.staff_image_path)).expanduser()

            try:
                attendance_relative = (
                    path_value.resolve(strict=False)
                    .relative_to(Path(settings.ATTENDANCE_ROOT).resolve())
                    .as_posix()
                )
            except (OSError, RuntimeError, ValueError):
                attendance_relative = ""

            if attendance_relative:
                return f"{settings.ATTENDANCE_URL.rstrip('/')}/{attendance_relative}"

            try:
                media_relative = (
                    path_value.resolve(strict=False)
                    .relative_to(Path(settings.MEDIA_ROOT).resolve())
                    .as_posix()
                )
                return f"{settings.MEDIA_URL.rstrip('/')}/{media_relative}"
            except (OSError, RuntimeError, ValueError):
                media_tail = str(path_value).replace("\\", "/").rsplit("media/", maxsplit=1)[-1]
                return f"{settings.MEDIA_URL.rstrip('/')}/{media_tail.lstrip('/')}"
        return "/static/media/images/no-avatar.png"

    @property
    def geomap_longitude(self):
        return str(self.longitude)

    @property
    def geomap_latitude(self):
        return str(self.latitude)

    @property
    def formatted_first_in(self):
        first_in_value = self.first_in
        if isinstance(first_in_value, datetime):
            return first_in_value.strftime("%Y-%m-%d %H:%M:%S")
        return "-"

    @property
    def formatted_last_out(self):
        last_out_value = self.last_out
        if isinstance(last_out_value, datetime):
            return last_out_value.strftime("%Y-%m-%d %H:%M:%S")
        return "Ongoing"

    @property
    def tutor_info(self):
        return f"{self.tutor} (TutorID: {self.tutor_id})"

    def __str__(self):
        return f"{self.subject_name} ({self.staff}) [{self.date_at}]"

    @property
    def photo_effective_status(self) -> str:
        if self.photo_manual_verdict == self.PHOTO_MANUAL_VERDICT_CLEAN:
            return self.PHOTO_SPOOF_STATUS_CLEAN
        if self.photo_manual_verdict == self.PHOTO_MANUAL_VERDICT_SUSPICIOUS:
            return self.PHOTO_SPOOF_STATUS_SUSPICIOUS
        value = self.photo_spoof_status
        return str(value) if value else self.PHOTO_SPOOF_STATUS_PENDING

    @property
    def photo_can_set_manual_verdict(self) -> bool:
        """Return whether the operator can set or change a manual photo verdict."""
        return bool(self.staff_image_path)

    @property
    def photo_effective_trust_confirmed(self) -> Optional[bool]:
        if self.photo_manual_verdict == self.PHOTO_MANUAL_VERDICT_CLEAN:
            return True
        if self.photo_manual_verdict == self.PHOTO_MANUAL_VERDICT_SUSPICIOUS:
            return False
        value = self.photo_trust_confirmed
        return None if value is None else bool(value)

    def reset_photo_verdict_state(self) -> None:
        self.photo_spoof_status = self.PHOTO_SPOOF_STATUS_PENDING
        self.photo_spoof_score = None
        self.photo_spoof_tags = []
        self.photo_spoof_checked_at = None
        self.photo_spoof_model_version = ""
        self.photo_trust_confirmed = None
        self.photo_manual_verdict = self.PHOTO_MANUAL_VERDICT_NONE
        self.photo_manual_comment = ""
        self.photo_manual_by = None
        self.photo_manual_at = None

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        update_fields_set = set(update_fields) if update_fields is not None else None

        photo_path_changed = False
        if self.pk and not self._state.adding:
            original = LessonAttendance.objects.filter(pk=self.pk).only("staff_image_path").first()
            photo_path_changed = bool(
                original and original.staff_image_path != self.staff_image_path
            )
            if photo_path_changed:
                self.reset_photo_verdict_state()
                if update_fields_set is not None:
                    update_fields_set.update(
                        {
                            "photo_spoof_status",
                            "photo_spoof_score",
                            "photo_spoof_tags",
                            "photo_spoof_checked_at",
                            "photo_spoof_model_version",
                            "photo_trust_confirmed",
                            "photo_manual_verdict",
                            "photo_manual_comment",
                            "photo_manual_by",
                            "photo_manual_at",
                        }
                    )

        if self.first_in is not None and self.last_out is not None:
            start = cast(datetime, self.first_in)
            end = cast(datetime, self.last_out)
            self.duration_seconds = int((end - start).total_seconds())
        else:
            self.duration_seconds = None

        if update_fields_set is not None:
            kwargs["update_fields"] = list(update_fields_set)

        super().save(*args, **kwargs)

    class Meta:
        indexes = [
            models.Index(fields=["staff", "date_at"]),
            models.Index(fields=["date_at", "first_in"], name="lsnatt_date_first_idx"),
            models.Index(fields=["staff", "first_in"], name="lsnatt_staff_first_idx"),
            models.Index(fields=["date_at"]),
            models.Index(fields=["first_in"]),
            models.Index(fields=["last_out"]),
            models.Index(fields=["tutor_id"]),
            models.Index(
                fields=["date_at", "staff"],
                name="lsnatt_date_staff_recent_idx",
                condition=Q(date_at__gte=date(2024, 9, 1)),
            ),
        ]
        verbose_name = "Посещаемость занятия"
        verbose_name_plural = "Посещаемость занятий"


class LessonAttendanceCaptureMeta(models.Model):
    if TYPE_CHECKING:
        attendance_id: int

    attendance = models.OneToOneField(
        LessonAttendance,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="capture_meta",
        verbose_name="Отметка",
    )
    send_ip = models.CharField(
        "IP при отправке фото", max_length=64, blank=True, default="", db_index=True
    )
    location_ip = models.CharField(
        "IP при выборе локации", max_length=64, blank=True, default="", db_index=True
    )
    device_id = models.CharField(
        "ID камеры в браузере", max_length=128, blank=True, default="", db_index=True
    )
    photo_sha256 = models.CharField(
        "SHA-256 фото", max_length=64, blank=True, default="", db_index=True
    )
    clock_skew_seconds = models.IntegerField(
        "Расхождение часов устройства, с", null=True, blank=True
    )
    signals = models.JSONField("Сигналы", default=list, blank=True)
    data = models.JSONField("Метаданные", default=dict, blank=True)
    created_at = models.DateTimeField("Создано", auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["device_id", "created_at"], name="lsnmeta_device_created_idx")
        ]
        verbose_name = "Метаданные отметки"
        verbose_name_plural = "Метаданные отметок"


class SharedPointChain(models.Model):
    if TYPE_CHECKING:
        id: int
        marks: "models.Manager[SharedPointChainMark]"

    date_at = models.DateField("День", db_index=True)
    tutor_id = models.IntegerField("Id преподавателя")
    signature = models.CharField("Точка", max_length=32)
    latitude = models.FloatField("Широта")
    longitude = models.FloatField("Долгота")
    people_count = models.PositiveSmallIntegerField("Студентов")
    marks_count = models.PositiveSmallIntegerField("Отметок")
    sequential = models.BooleanField("Отметки по очереди", default=False)
    min_gap_seconds = models.PositiveIntegerField(
        "Наименьший промежуток между разными людьми, с", null=True, blank=True
    )
    span_seconds = models.PositiveIntegerField("От первой до последней отметки, с", default=0)
    updated_at = models.DateTimeField("Пересчитано", auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["date_at", "tutor_id", "signature"], name="shared_point_chain_unique"
            )
        ]
        verbose_name = "Одна точка у разных людей"
        verbose_name_plural = "Одна точка у разных людей"


class SharedPointChainMark(models.Model):
    if TYPE_CHECKING:
        chain_id: int
        attendance_id: int
        staff_id: int

    chain = models.ForeignKey(
        SharedPointChain, on_delete=models.CASCADE, related_name="marks", verbose_name="Цепочка"
    )
    attendance = models.OneToOneField(
        LessonAttendance,
        on_delete=models.CASCADE,
        related_name="shared_point_mark",
        verbose_name="Отметка",
    )
    staff = models.ForeignKey(
        Staff, on_delete=models.CASCADE, related_name="shared_point_marks", verbose_name="Студент"
    )
    order = models.PositiveSmallIntegerField("Порядок")
    gap_seconds = models.PositiveIntegerField("После предыдущей отметки, с", null=True, blank=True)
    simultaneous = models.BooleanField("Рядом отметка другого человека", default=False)

    class Meta:
        ordering = ["chain_id", "order"]
        verbose_name = "Отметка в цепочке"
        verbose_name_plural = "Отметки в цепочках"


class ClassLocation(models.Model, GeoItem):
    if TYPE_CHECKING:
        id: int

    name = models.CharField(max_length=255, verbose_name="Название учебного места", editable=True)
    address = models.CharField(max_length=255, verbose_name="Адрес", editable=True)
    latitude = models.FloatField(
        verbose_name="Широта",
        help_text="Введите широту для отображения на карте",
        editable=True,
    )
    longitude = models.FloatField(
        verbose_name="Долгота",
        help_text="Введите долготу для отображения на карте",
        editable=True,
    )
    acceptance_radius_m = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name="Приёмный радиус (м)",
        help_text="Переопределение: если задано, используется вместо вычисленного по соседям. 20–30 м — кабинет, 50–100 м — здание/двор. Подберите по кругу на карте в админке.",
    )
    created_at = models.DateTimeField(
        auto_now_add=True, verbose_name="Дата создания", editable=False
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Дата обновления", editable=False)

    class Meta:
        verbose_name = "Локация для занятий"
        verbose_name_plural = "Локации для занятий"
        indexes = [
            models.Index(fields=["latitude", "longitude"], name="cloc_lat_lon_idx"),
            models.Index(fields=["acceptance_radius_m"], name="cloc_accept_r_idx"),
        ]

    def __str__(self):
        return f"{self.name}, {self.address} ({self.latitude}, {self.longitude})"

    @property
    def geomap_latitude(self):
        return str(self.latitude)

    @property
    def geomap_longitude(self):
        return str(self.longitude)


class PublicHoliday(models.Model):
    if TYPE_CHECKING:
        id: int

    date = models.DateField(unique=True, verbose_name="Дата праздника")
    name = models.CharField(max_length=255, verbose_name="Название праздника")
    is_working_day = boolean_field(False, verbose_name="Рабочий день")

    def __str__(self):
        return f"{self.name} ({self.date})"

    class Meta:
        verbose_name = "Праздничный день"
        verbose_name_plural = "Праздничные дни"


class PerformanceBonusRule(models.Model):
    min_days = models.PositiveIntegerField(verbose_name="Минимальное количество рабочих дней")
    max_days = models.PositiveIntegerField(verbose_name="Максимальное количество рабочих дней")
    min_attendance_percent = models.DecimalField(
        max_digits=5, decimal_places=2, verbose_name="Минимальный процент посещаемости"
    )
    max_attendance_percent = models.DecimalField(
        max_digits=5, decimal_places=2, verbose_name="Максимальный процент посещаемости"
    )
    bonus_percentage = models.DecimalField(
        max_digits=5, decimal_places=2, verbose_name="Бонус (в процентах)"
    )

    class Meta:
        verbose_name = "Правило бонуса"
        verbose_name_plural = "Правила бонуса"
        ordering = ["min_days"]

    def __str__(self):
        return (
            f"{self.min_days}-{self.max_days} дней, "
            f"{self.min_attendance_percent}-{self.max_attendance_percent}% -> "
            f"{self.bonus_percentage}%"
        )
