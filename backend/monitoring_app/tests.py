import asyncio
import base64
import hashlib
import hmac
import io
import json
import shutil
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Dict, Optional, cast
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from monitoring_app import ml, utils
from monitoring_app import signals as lesson_signals
from monitoring_app import tasks as monitoring_tasks
from monitoring_app.admin import (
    ClassLocationAdmin,
    PublicHolidayAdmin,
    StaffAdmin,
    UnfoldModelAdmin,
    _period_bounds,
    admin_site,
)
from monitoring_app.attendance_fetcher import (
    DayResult,
    DeviceRules,
    compute_day,
    record_devices,
    suggest_role,
    tally_devices,
)
from monitoring_app.cache_conf import Cache
from monitoring_app.capture_meta import build_signals, capture_meta_fields, normalize_capture_meta
from monitoring_app.conf import conf
from monitoring_app.consumers import (
    PHOTO_WS_PROTOCOL,
    STATE_CREATED_NO_PHOTO,
    STATE_DELETED,
    STATE_PHOTO_ATTACHED,
    STATE_UPDATED_META,
    PhotoConsumer,
)
from monitoring_app.models import (
    AbsentReason,
    APIKey,
    AttendanceSettings,
    ChildDepartment,
    ClassLocation,
    FaceSettings,
    LessonAttendance,
    LessonAttendanceCaptureMeta,
    PasswordResetToken,
    Position,
    PublicHoliday,
    RemoteWork,
    SharedPointChain,
    SkudDevice,
    Staff,
    StaffAttendance,
)
from monitoring_app.services import device_check
from monitoring_app.shared_points import rebuild_shared_point_chains
from monitoring_app.views import get_staff_detail

if TYPE_CHECKING:
    from django.contrib.auth.models import User
else:
    User = get_user_model()


class FaceRecognitionRuntimeScoringTest(TestCase):
    @patch.dict(
        vars(conf),
        FACE_RECOGNITION_THRESHOLD=0.70,
        FACE_RECOGNITION_MIN_NEIGHBOR_GAP=0.055,
    )
    def test_neighbor_gap_uses_nearest_other_staff_not_same_staff_proto(self):
        staff_a = SimpleNamespace(pk=1, pin="A1", name="Ann", surname="One", department=None)
        staff_b = SimpleNamespace(pk=2, pin="B1", name="Bob", surname="Two", department=None)
        face = SimpleNamespace(bbox=np.asarray([0, 0, 10, 10]))

        probe = np.asarray([[1.0, 0.0]], dtype=np.float64)
        gallery = np.asarray(
            [
                [0.810, (1.0 - 0.810**2) ** 0.5],
                [0.805, (1.0 - 0.805**2) ** 0.5],
                [0.780, (1.0 - 0.780**2) ** 0.5],
            ],
            dtype=np.float64,
        )

        recognized, unknown = ml._classify_runtime_gallery_matches(
            [face],
            probe,
            gallery,
            [staff_a, staff_a, staff_b],
        )

        self.assertEqual(recognized, [])
        self.assertEqual(len(unknown), 1)
        self.assertAlmostEqual(unknown[0]["neighbor_gap"], 0.03, places=6)

    def test_probe_loader_caps_phone_photos_and_keeps_small_ones(self):
        import cv2

        for h, w, expect in ((3000, 4000, (960, 1280)), (600, 800, (600, 800))):
            _, jpg = cv2.imencode(".jpg", np.zeros((h, w, 3), np.uint8))
            img = ml.load_image_from_memory(SimpleUploadedFile("p.jpg", jpg.tobytes()))
            self.assertEqual(img.shape[:2], expect)

    @patch.dict(vars(conf), FACE_VERIFY_PROBE_FACE_AREA_RATIO_MIN=0.008)
    def test_recognize_ignores_tiny_detector_fragments(self):
        fragment = SimpleNamespace(bbox=np.asarray([0, 0, 5, 5]), embedding=np.ones(4))
        with (
            patch.object(ml, "load_face_engine"),
            patch.object(ml, "load_image_from_memory", return_value=np.zeros((1000, 1000, 3))),
            patch.object(ml, "detect_faces", return_value=[fragment]),
        ):
            with self.assertRaisesMessage(ml.ValidationError, "Лица не найдены"):
                ml.recognize_faces_in_image(object())


class RemoteWorkAdminTest(TestCase):
    def setUp(self):
        self.staff = Staff.objects.create(name="John", surname="Doe")
        self.remote_work = RemoteWork.objects.create(staff=self.staff, permanent_remote=True)

    def test_get_remote_status(self):
        self.assertEqual(self.remote_work.get_remote_status(), "Постоянная дистанционная работа")


class StaffDetailTest(TestCase):
    def setUp(self):
        self.staff = Staff.objects.create(pin="S1000S", name="John", surname="Doe")

    def _create_lesson(
        self,
        event_dt,
        *,
        auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
        manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_NONE,
    ):
        return LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="Math",
            tutor_id=1,
            tutor="Tutor",
            first_in=event_dt,
            last_out=event_dt + timedelta(hours=1),
            latitude=43.2389,
            longitude=71.8897,
            date_at=event_dt.date(),
            photo_spoof_status=auto_status,
            photo_manual_verdict=manual_verdict,
        )

    def _create_staff_attendance(self, event_dt, area_name="цос"):
        return StaffAttendance.objects.create(
            staff=self.staff,
            date_at=event_dt.date() + timedelta(days=1),
            first_in=event_dt,
            last_out=event_dt + timedelta(hours=6),
            area_name_in=area_name,
            area_name_out=area_name,
        )

    def test_get_staff_detail(self):
        start_date = datetime(2023, 1, 1).date()
        end_date = datetime(2023, 1, 31).date()
        detail = get_staff_detail(self.staff, start_date, end_date)
        self.assertIn("lesson_attendance_audit", detail)
        self.assertIsInstance(detail["lesson_attendance_audit"], dict)

    def test_get_staff_detail_includes_review_but_excludes_suspicious_lesson(self):
        review_day = timezone.make_aware(datetime(2023, 1, 10, 9, 0))
        suspicious_day = timezone.make_aware(datetime(2023, 1, 11, 9, 0))
        clean_day = timezone.make_aware(datetime(2023, 1, 12, 9, 0))

        self._create_lesson(
            review_day,
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_REVIEW,
        )
        self._create_lesson(
            suspicious_day,
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS,
        )
        self._create_lesson(clean_day)

        detail = get_staff_detail(
            self.staff,
            datetime(2023, 1, 1).date(),
            datetime(2023, 1, 31).date(),
        )

        self.assertIn("10-01-2023", detail["attendance"])
        self.assertIn("12-01-2023", detail["attendance"])
        self.assertNotIn("11-01-2023", detail["attendance"])
        self.assertIn("10-01-2023", detail["lesson_attendance_audit"])
        day = detail["lesson_attendance_audit"]["10-01-2023"]
        self.assertEqual(day["lesson_day_status"], "pending_manual_review")
        self.assertTrue(day["awaiting_manual_review"])
        self.assertIn("lesson_attendance_day", detail["attendance"]["10-01-2023"])

    def test_get_staff_detail_excludes_entire_lesson_day_when_any_lesson_is_suspicious(
        self,
    ):
        mixed_day = timezone.make_aware(datetime(2023, 1, 13, 9, 0))

        self._create_lesson(mixed_day)
        self._create_lesson(
            mixed_day + timedelta(hours=2),
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS,
        )

        detail = get_staff_detail(
            self.staff,
            datetime(2023, 1, 1).date(),
            datetime(2023, 1, 31).date(),
        )

        self.assertNotIn("13-01-2023", detail["attendance"])
        self.assertIn("13-01-2023", detail["lesson_attendance_audit"])
        fraud_day = detail["lesson_attendance_audit"]["13-01-2023"]
        self.assertTrue(fraud_day["fraud_attempted"])
        self.assertEqual(fraud_day["lesson_day_status"], "rejected_fraud")

    def test_get_staff_detail_excludes_entire_day_for_manual_suspicious_lesson(self):
        mixed_day = timezone.make_aware(datetime(2023, 1, 14, 9, 0))

        self._create_lesson(mixed_day)
        self._create_lesson(
            mixed_day + timedelta(hours=2),
            manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_SUSPICIOUS,
        )

        detail = get_staff_detail(
            self.staff,
            datetime(2023, 1, 1).date(),
            datetime(2023, 1, 31).date(),
        )

        self.assertNotIn("14-01-2023", detail["attendance"])

    def test_get_staff_detail_keeps_staff_attendance_when_lesson_day_is_suspicious(
        self,
    ):
        mixed_day = timezone.make_aware(datetime(2023, 1, 15, 9, 0))

        self._create_staff_attendance(mixed_day)
        self._create_lesson(
            mixed_day + timedelta(hours=2),
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS,
        )

        detail = get_staff_detail(
            self.staff,
            datetime(2023, 1, 1).date(),
            datetime(2023, 1, 31).date(),
        )

        self.assertIn("15-01-2023", detail["attendance"])

    def test_get_staff_detail_keeps_day_when_lessons_are_not_suspicious(self):
        mixed_day = timezone.make_aware(datetime(2023, 1, 16, 9, 0))

        self._create_lesson(
            mixed_day,
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_PENDING,
        )
        self._create_lesson(
            mixed_day + timedelta(hours=2),
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_REVIEW,
        )
        self._create_lesson(
            mixed_day + timedelta(hours=4),
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_ERROR,
        )

        detail = get_staff_detail(
            self.staff,
            datetime(2023, 1, 1).date(),
            datetime(2023, 1, 31).date(),
        )

        self.assertIn("16-01-2023", detail["attendance"])

    def test_get_staff_detail_percent_for_period_uses_effective_work_seconds(self):
        """Регрессия: при наличии effective_work_seconds день должен входить в средний % периода.

        Раньше накопление шло только в ветке first_in/last_out, из‑за чего общий % был 0.
        """
        work_day = timezone.make_aware(datetime(2023, 1, 17, 9, 0))
        eight_hours = 8 * 3600
        StaffAttendance.objects.create(
            staff=self.staff,
            date_at=work_day.date() + timedelta(days=1),
            first_in=None,
            last_out=None,
            effective_work_seconds=eight_hours,
            area_name_in=None,
            area_name_out=None,
        )
        detail = get_staff_detail(
            self.staff,
            datetime(2023, 1, 1).date(),
            datetime(2023, 1, 31).date(),
        )
        self.assertGreater(
            detail["percent_for_period"],
            0,
            "percent_for_period must reflect days with effective_work_seconds only",
        )

    def test_one_sided_turnstile_day_is_zero_percent_without_penalty(self):
        """Only an entry on the turnstile: shown as missing exit, 0% day, no absence penalty."""
        full_day = timezone.make_aware(datetime(2023, 1, 17, 9, 0))
        one_sided = timezone.make_aware(datetime(2023, 1, 18, 9, 0))
        StaffAttendance.objects.create(
            staff=self.staff,
            date_at=full_day.date() + timedelta(days=1),
            first_in=full_day,
            last_out=full_day + timedelta(hours=8),
            effective_work_seconds=8 * 3600,
        )
        StaffAttendance.objects.create(
            staff=self.staff, date_at=one_sided.date() + timedelta(days=1), first_in=one_sided
        )
        detail = get_staff_detail(
            self.staff, datetime(2023, 1, 1).date(), datetime(2023, 1, 31).date()
        )
        day = detail["attendance"]["18-01-2023"]
        self.assertEqual(day["turnstile_missing"], "out")
        self.assertEqual(day["percent_day"], 0)
        self.assertIsNone(detail["attendance"]["17-01-2023"]["turnstile_missing"])
        full_percent = detail["attendance"]["17-01-2023"]["percent_day"]
        self.assertAlmostEqual(detail["percent_for_period"], full_percent / 2, places=1)

    def test_unconfirmed_absence_is_zero_day_without_extra_penalty(self):
        full_day = timezone.make_aware(datetime(2023, 1, 17, 9, 0))
        absent_day = full_day.date() + timedelta(days=1)
        StaffAttendance.objects.create(
            staff=self.staff,
            date_at=full_day.date() + timedelta(days=1),
            first_in=full_day,
            last_out=full_day + timedelta(hours=8),
            effective_work_seconds=8 * 3600,
        )
        AbsentReason.objects.create(
            staff=self.staff,
            reason="other",
            start_date=absent_day,
            end_date=absent_day,
            approved=False,
        )

        detail = get_staff_detail(
            self.staff, datetime(2023, 1, 1).date(), datetime(2023, 1, 31).date()
        )

        full_percent = detail["attendance"]["17-01-2023"]["percent_day"]
        self.assertAlmostEqual(detail["percent_for_period"], full_percent / 2, places=1)


class LessonAttendanceDayLevelApiFiltersTest(APITestCase):
    def setUp(self):
        super().setUp()
        Cache.clear()
        self.user = User.objects.create_user(
            username="lesson-day-api-user",
            password="12345",
        )
        self.api_key = APIKey.objects.create(
            key_name="Lesson Day API Key",
            created_by=self.user,
        )
        self.client.credentials(HTTP_X_API_KEY=self.api_key.key)

        self.department = ChildDepartment.objects.create(
            id="D-LESSON-DAY",
            name="Lesson Day Department",
        )
        self.student_position = Position.objects.create(name="Студент")
        self.staff = Staff.objects.create(
            pin="S5555S",
            name="Api",
            surname="Student",
            department=self.department,
        )
        self.staff.positions.add(self.student_position)
        ClassLocation.objects.create(
            name="Абылай",
            address="Проспект Абылай хана, 51/53",
            latitude=43.2389,
            longitude=71.8897,
        )
        self.target_day = datetime(2026, 3, 10).date()

    def _create_lesson(
        self,
        *,
        auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
        manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_NONE,
        hour=9,
    ):
        first_in = timezone.make_aware(
            datetime(
                self.target_day.year,
                self.target_day.month,
                self.target_day.day,
                hour,
                0,
            )
        )
        return LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="Math",
            tutor_id=1,
            tutor="Tutor",
            first_in=first_in,
            last_out=first_in + timedelta(hours=1),
            latitude=43.2389,
            longitude=71.8897,
            date_at=self.target_day,
            photo_spoof_status=auto_status,
            photo_manual_verdict=manual_verdict,
        )

    def _create_staff_attendance(self):
        first_in = timezone.make_aware(
            datetime(
                self.target_day.year,
                self.target_day.month,
                self.target_day.day,
                8,
                30,
            )
        )
        return StaffAttendance.objects.create(
            staff=self.staff,
            date_at=self.target_day + timedelta(days=1),
            first_in=first_in,
            last_out=first_in + timedelta(hours=6),
            area_name_in="цос",
            area_name_out="цос",
        )

    def test_map_location_excludes_all_lessons_for_suspicious_day(self):
        self._create_lesson(hour=9)
        self._create_lesson(
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS,
            hour=11,
        )

        response = self.client.get(
            reverse("locations"),
            {"employees": "true", "date_at": self.target_day.isoformat()},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_map_location_keeps_staff_attendance_when_lesson_day_is_suspicious(self):
        self._create_staff_attendance()
        self._create_lesson(
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS,
            hour=11,
        )

        response = self.client.get(
            reverse("locations"),
            {"employees": "true", "date_at": self.target_day.isoformat()},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["employees"], 1)

    def test_staff_attendance_stats_excludes_suspicious_lesson_day(self):
        self._create_lesson(hour=9)
        self._create_lesson(
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS,
            hour=11,
        )

        response = self.client.get(
            reverse("staff-attendance-stats"),
            {"date": self.target_day.isoformat(), "pin": self.department.id},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["present_staff_count"], 0)
        self.assertEqual(response.data["absent_staff_count"], 1)

    def test_staff_attendance_stats_keeps_staff_attendance_when_lesson_day_is_suspicious(
        self,
    ):
        self._create_staff_attendance()
        self._create_lesson(
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS,
            hour=11,
        )

        response = self.client.get(
            reverse("staff-attendance-stats"),
            {"date": self.target_day.isoformat(), "pin": self.department.id},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["present_staff_count"], 1)
        self.assertEqual(response.data["absent_staff_count"], 0)

    def test_department_stats_excludes_suspicious_lesson_day(self):
        self._create_lesson(hour=9)
        self._create_lesson(
            manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_SUSPICIOUS,
            hour=11,
        )

        response = self.client.get(
            reverse("department-stats", kwargs={"department_id": self.department.id}),
            {
                "start_date": self.target_day.isoformat(),
                "end_date": self.target_day.isoformat(),
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        attendance_entry = response.data["results"][0][self.target_day.isoformat()]["attendance"][0]
        self.assertIsNone(attendance_entry["first_in"])
        self.assertIsNone(attendance_entry["last_out"])


class LessonTaskStatusTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="testuser", password="12345")
        self.staff = Staff.objects.create(name="John", surname="Doe", pin="st1234")
        self.lesson_attendance = LessonAttendance.objects.create(
            staff=self.staff,
            tutor_id=1,
            first_in=timezone.now(),
            latitude=43.207674,
            longitude=71.851377,
        )
        self.task_id = "some-task-id"
        self.api_key = APIKey.objects.create(key_name="Test Key", created_by=self.user)
        self.token = Token.objects.create(user=self.user)

    def test_check_lesson_task_status(self):
        url = reverse("check_lesson_task_status", args=[self.task_id])
        self.client.credentials(HTTP_X_API_KEY=self.api_key.key)
        response = self.client.get(url)
        self.assertIn(response.status_code, [status.HTTP_200_OK, status.HTTP_202_ACCEPTED])
        if response.status_code == status.HTTP_200_OK:
            self.assertIn("status", response.data)
        elif response.status_code == status.HTTP_202_ACCEPTED:
            self.assertIn("message", response.data)


class LessonAttendanceBatchTaskTest(TestCase):
    def test_matches_staff_pin_case_insensitively(self):
        staff = Staff.objects.create(pin="S91001S", name="Test", surname="Staff")
        first_in = timezone.now()

        result = monitoring_tasks.process_lesson_attendance_batch(
            [
                {
                    "staff_pin": "s91001s",
                    "subject_name": "Subject",
                    "tutor_id": 1067,
                    "tutor": "Tutor",
                    "first_in": first_in,
                    "latitude": 43.2,
                    "longitude": 71.8,
                }
            ],
            None,
            None,
        )

        self.assertEqual(result["error_records"], [])
        self.assertEqual(LessonAttendance.objects.get().staff, staff)

    def test_uses_local_first_in_date(self):
        staff = Staff.objects.create(pin="S91002S", name="Test", surname="Staff")

        monitoring_tasks.process_lesson_attendance_batch(
            [
                {
                    "staff_pin": staff.pin,
                    "subject_name": None,
                    "tutor_id": 185,
                    "tutor": "Tutor",
                    "first_in": "2026-10-16T03:00:41+05:00",
                    "latitude": 43.2,
                    "longitude": 71.8,
                }
            ],
            None,
            None,
        )

        self.assertEqual(LessonAttendance.objects.get().date_at, date(2026, 10, 16))

    def _record(self, staff, capture_meta):
        return {
            "staff_pin": staff.pin,
            "subject_name": "Subject",
            "tutor_id": 1,
            "tutor": "Tutor",
            "first_in": "2026-11-26T09:02:36+05:00",
            "latitude": 43.209539,
            "longitude": 71.898852,
            "capture_meta": capture_meta,
        }

    def test_virtual_camera_is_suspicious_and_survives_nightly_rescore(self):
        staff = Staff.objects.create(pin="S91263S", name="Test", surname="Staff")
        meta = {"client": {"camera_label": "OBS Virtual Camera", "camera_device_id": "obs"}}
        monitoring_tasks.process_lesson_attendance_batch([self._record(staff, meta)], None, None)

        record = LessonAttendance.objects.get()
        self.assertEqual(record.photo_spoof_status, LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS)
        self.assertEqual(record.photo_spoof_tags, ["capture:virtual_camera"])

        from monitoring_app.management.commands import train_photo_pad

        with patch.object(train_photo_pad, "load_head", return_value={}):
            self.assertEqual(train_photo_pad.rescore_cached({record.id: None}), 0)

    def test_clean_marks_from_spoofing_phone_go_to_review(self):
        def mark(number, device, spoof_status):
            staff = Staff.objects.create(pin=f"S9127{number}S", name="Test", surname="Staff")
            monitoring_tasks.process_lesson_attendance_batch(
                [self._record(staff, {"client": {"camera_device_id": device}})], None, None
            )
            record = LessonAttendance.objects.get(staff=staff)
            LessonAttendance.objects.filter(pk=record.pk).update(photo_spoof_status=spoof_status)
            return record

        clean = LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN
        suspicious = LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS
        owner, _, spoof = mark(1, "a", clean), mark(2, "a", clean), mark(3, "a", suspicious)
        borrowed = [mark(n, "b", clean) for n in (4, 5, 6)]
        pair = [mark(7, "c", clean), mark(8, "c", suspicious)]
        updated = {owner.date_at: [spoof.id, borrowed[0].id, pair[1].id]}
        monitoring_tasks.flag_shared_device_marks(updated)

        def state(record):
            return LessonAttendance.objects.get(pk=record.pk).photo_spoof_status

        self.assertEqual(state(owner), LessonAttendance.PHOTO_SPOOF_STATUS_REVIEW)
        self.assertEqual(state(spoof), suspicious)
        self.assertEqual([state(r) for r in borrowed], [clean] * 3)
        self.assertEqual(state(pair[0]), clean)
        self.assertIn(owner.id, updated[owner.date_at])

    def test_saves_capture_meta_with_signals(self):
        staff = Staff.objects.create(pin="S91262S", name="Test", surname="Staff")
        meta = {
            "server": {"received_at": "2026-11-26T09:02:36+05:00", "ip": "95.56.1.1"},
            "location": {"logged_at": "2026-11-26T09:01:10+05:00", "ip": "10.0.0.5"},
            "client": {"sent_at": "2026-11-26T08:40:00+05:00", "tz_offset_min": -300},
        }

        result = monitoring_tasks.process_lesson_attendance_batch(
            [self._record(staff, meta)], None, None
        )

        self.assertEqual(result["error_records"], [])
        capture = LessonAttendanceCaptureMeta.objects.get()
        self.assertEqual(capture.attendance, LessonAttendance.objects.get())
        self.assertEqual(capture.send_ip, "95.56.1.1")
        self.assertEqual(capture.location_ip, "10.0.0.5")
        self.assertEqual(capture.clock_skew_seconds, -1356)
        self.assertEqual(capture.signals, ["device_clock_off"])

    def test_broken_capture_meta_does_not_block_attendance(self):
        staff = Staff.objects.create(pin="S91263S", name="Test", surname="Staff")

        result = monitoring_tasks.process_lesson_attendance_batch(
            [self._record(staff, "not-an-object")], None, None
        )

        self.assertEqual(result["error_records"], [])
        self.assertEqual(LessonAttendance.objects.count(), 1)
        self.assertFalse(LessonAttendanceCaptureMeta.objects.exists())

    def _create_with_photo(self, staff, image, capture_meta=None):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        target = (folder, str(Path(folder) / f"{staff.pin}_{LessonAttendance.objects.count()}.jpg"))
        with patch.object(
            monitoring_tasks.utils, "get_lesson_attendance_photo_path", return_value=target
        ):
            monitoring_tasks.process_lesson_attendance_batch(
                [self._record(staff, capture_meta)], None, image
            )
        return LessonAttendanceCaptureMeta.objects.get(
            attendance=LessonAttendance.objects.latest("id")
        )

    def test_photo_is_analyzed_without_client_meta(self):
        staff = Staff.objects.create(pin="S91264S", name="Test", surname="Staff")
        image = _jpeg_bytes((10, 20, 30))

        capture = self._create_with_photo(staff, image)

        self.assertEqual(capture.photo_sha256, hashlib.sha256(image).hexdigest())
        self.assertEqual(capture.data["analysis"]["width"], 4)
        self.assertEqual(capture.signals, [])

    def test_same_photo_and_device_across_people(self):
        first = Staff.objects.create(pin="S91265S", name="A", surname="A")
        second = Staff.objects.create(pin="S91266S", name="B", surname="B")
        image = _jpeg_bytes((90, 90, 90))
        device = {"client": {"camera_device_id": "a1b2c3"}}

        self._create_with_photo(first, image, device)
        again = self._create_with_photo(first, image, device)
        other = self._create_with_photo(second, image, device)

        self.assertEqual(again.signals, ["photo_reused"])
        self.assertEqual(other.signals, ["photo_shared", "shared_device"])

    def test_logs_recovery_record_without_photo_on_failure(self):
        first_in = timezone.make_aware(datetime(2026, 10, 20, 9, 15))
        record = {
            "staff_pin": "s404s",
            "subject_name": "Физиология",
            "tutor_id": 1067,
            "tutor": "Иванов И. И.",
            "first_in": first_in,
            "latitude": 43.2389,
            "longitude": 71.8897,
        }

        with self.assertLogs("monitoring_app.tasks", level="WARNING") as captured:
            monitoring_tasks.process_lesson_attendance_batch(
                [record], None, b"photo-must-not-be-logged"
            )

        recovery_log = next(line for line in captured.output if "recovery_record=" in line)
        recovery_record = json.loads(recovery_log.split("recovery_record=", 1)[1])
        self.assertEqual(recovery_record, {**record, "first_in": str(first_in)})
        self.assertNotIn("photo-must-not-be-logged", recovery_log)


def _capture_fields(raw: Any, **kwargs: Any) -> dict[str, Any]:
    fields = capture_meta_fields(raw, **kwargs)
    assert fields is not None
    return fields


def _jpeg_bytes(color: tuple[int, int, int]) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (4, 6), color).save(buffer, "JPEG")
    return buffer.getvalue()


class CaptureMetaSignalsTest(SimpleTestCase):
    def test_normalize_keeps_known_fields_only(self):
        meta = normalize_capture_meta(
            {
                "server": {"ip": " 1.2.3.4 ", "secret": "x", "received_at": "garbage"},
                "client": {"touch_points": "5", "webdriver": "true", "pixel_ratio": "nan"},
                "extra": {"a": 1},
            }
        )

        self.assertEqual(
            meta,
            {"server": {"ip": "1.2.3.4"}, "client": {"touch_points": 5, "webdriver": True}},
        )

    def test_normalize_rejects_non_objects(self):
        self.assertEqual(normalize_capture_meta("x"), {})
        self.assertEqual(normalize_capture_meta({"server": "x"}), {})
        self.assertIsNone(capture_meta_fields([]))

    def test_honest_phone_has_no_signals(self):
        meta = normalize_capture_meta(
            {
                "server": {
                    "received_at": "2026-11-26T09:02:36+05:00",
                    "ip": "95.56.1.1",
                    "user_agent": "Mozilla/5.0 (Linux; Android 14) Mobile",
                },
                "location": {
                    "logged_at": "2026-11-26T09:01:10+05:00",
                    "position_time": "2026-11-26T09:01:08+05:00",
                    "ip": "95.56.1.1",
                    "user_agent": "Mozilla/5.0 (Linux; Android 14) Mobile",
                    "accuracy": 12,
                },
                "client": {
                    "sent_at": "2026-11-26T09:02:35+05:00",
                    "tz_offset_min": -180,
                    "touch_points": 5,
                    "platform": "Linux armv81",
                    "camera_label": "camera2 1, facing front",
                    "gpu_renderer": "Adreno (TM) 642L",
                    "devtools_gap_px": 0,
                    "geo_samples": 4,
                    "geo_distinct": 4,
                    "geo_accuracy_min": 8,
                    "geo_accuracy_max": 14,
                    "geo_latitude": 43.20955,
                    "geo_longitude": 71.89886,
                },
            }
        )

        self.assertEqual(build_signals(meta, latitude=43.209539, longitude=71.898852), [])

    def test_desktop_cheater_collects_every_signal(self):
        meta = normalize_capture_meta(
            {
                "server": {
                    "received_at": "2026-11-26T09:30:00+05:00",
                    "ip": "95.56.1.2",
                    "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                },
                "location": {
                    "logged_at": "2026-11-26T09:00:00+05:00",
                    "position_time": "2026-11-26T08:00:00+05:00",
                    "ip": "95.56.1.1",
                    "user_agent": "Mozilla/5.0 (Windows NT 10.0) Other",
                    "accuracy": 900,
                    "test_mode": True,
                },
                "client": {
                    "sent_at": "2026-11-26T09:20:00+05:00",
                    "touch_points": 0,
                    "platform": "Win32",
                    "webdriver": True,
                    "camera_label": "OBS Virtual Camera",
                    "gpu_renderer": "ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device))",
                    "devtools_gap_px": 400,
                    "visibility_changes": 2,
                    "frame_samples": 6,
                    "frame_identical": 5,
                    "geo_samples": 5,
                    "geo_distinct": 1,
                    "geo_accuracy_min": 5,
                    "geo_accuracy_max": 5,
                    "geo_latitude": 43.30,
                    "geo_longitude": 71.90,
                },
            }
        )

        self.assertEqual(
            build_signals(meta, latitude=43.209539, longitude=71.898852),
            [
                "virtual_camera",
                "automation",
                "device_clock_off",
                "frozen_gps",
                "test_mode",
                "static_frames",
                "emulator_gpu",
                "devtools_open",
                "position_time_off",
                "geo_jump",
                "ua_changed",
                "low_geo_accuracy",
                "desktop_device",
            ],
        )

    def test_mobile_user_agent_on_desktop_is_emulated(self):
        meta = normalize_capture_meta(
            {
                "server": {"user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0) Mobile"},
                "client": {
                    "platform": "Win32",
                    "touch_points": 1,
                    "video_input_labels": "ManyCam; HD Camera",
                },
            }
        )

        self.assertEqual(build_signals(meta), ["emulated_mobile", "virtual_camera_installed"])

    def test_real_gps_with_wifi_accuracy_is_not_frozen(self):
        meta = normalize_capture_meta(
            {
                "client": {
                    "geo_samples": 5,
                    "geo_distinct": 1,
                    "geo_accuracy_min": 40,
                    "geo_accuracy_max": 40,
                }
            }
        )

        self.assertEqual(build_signals(meta), [])

    def test_ipad_toolbar_is_not_devtools(self):
        meta = normalize_capture_meta(
            {
                "server": {
                    "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Version/17.4 Safari"
                },
                "client": {"platform": "MacIntel", "touch_points": 5, "devtools_gap_px": 220},
            }
        )

        self.assertEqual(build_signals(meta), [])

    def test_live_camera_frames_are_not_static(self):
        live = normalize_capture_meta(
            {"client": {"frame_samples": 6, "frame_identical": 1, "frame_diff_mean": 0.8}}
        )
        short = normalize_capture_meta({"client": {"frame_samples": 2, "frame_identical": 1}})

        self.assertEqual(build_signals(live), [])
        self.assertEqual(build_signals(short), [])

    def test_camera_exif_is_parsed_on_server(self):
        from PIL import Image

        exif = Image.Exif()
        exif[0x010F] = "samsung"
        exif[0x0110] = "SM-A546E"
        exif[0x8769] = {0x9003: "2026:11:26 09:02:31", 0x9011: "+05:00", 0x8827: 400}
        raw = base64.b64encode(exif.tobytes()).decode()

        fields = _capture_fields({"exif": raw, "client": {"ua_model": "SM-A546E"}})
        stranger = _capture_fields({"exif": raw, "client": {"ua_model": "Pixel 7"}})

        self.assertEqual(fields["data"]["exif"]["model"], "SM-A546E")
        self.assertEqual(fields["data"]["exif"]["iso"], 400)
        self.assertEqual(fields["signals"], [])
        self.assertEqual(stranger["signals"], ["exif_model_mismatch"])
        self.assertIsNone(capture_meta_fields({"exif": base64.b64encode(b"not exif").decode()}))
        self.assertIsNone(capture_meta_fields({"exif": "%%%"}))

    def test_image_analysis(self):
        image = _jpeg_bytes((200, 200, 200))
        fields = _capture_fields(None, image_content=image)

        analysis = fields["data"]["analysis"]
        self.assertEqual(fields["photo_sha256"], hashlib.sha256(image).hexdigest())
        self.assertEqual(
            (analysis["width"], analysis["height"], analysis["format"]), (4, 6, "JPEG")
        )
        self.assertGreater(analysis["luma_mean"], 150)
        self.assertEqual(fields["signals"], [])


class SharedPointsDashboardTest(TestCase):
    def setUp(self):
        department = ChildDepartment.objects.create(id="D-DASH", name="Группа 01-01")
        self.people = [
            Staff.objects.create(
                pin=f"S{4100 + index}S",
                name=f"N{index}",
                surname=f"S{index}",
                department=department,
            )
            for index in range(3)
        ]
        self.user = User.objects.create_user(username="dash-user", password="x")
        for day, minutes in ((date(2026, 3, 17), (0, 3, 7)), (date(2026, 3, 18), (0, 4))):
            for person, minute in zip(self.people, minutes):
                LessonAttendance.objects.create(
                    staff=person,
                    subject_name="Math",
                    tutor_id=5,
                    tutor="Tutor",
                    first_in=timezone.make_aware(datetime(day.year, day.month, day.day, 9, minute)),
                    latitude=43.2238235,
                    longitude=71.7840958,
                    date_at=day,
                    staff_image_path=f"/p/{person.pin}_{day}.jpg",
                )
            rebuild_shared_point_chains(day)

    def _snapshot(self, **kwargs):
        from monitoring_app.shared_points import chains_snapshot

        return chains_snapshot(date_from=date(2026, 3, 16), date_to=date(2026, 3, 22), **kwargs)

    def test_snapshot_ranks_people_and_partners(self):
        snapshot = self._snapshot()

        self.assertEqual(
            snapshot["summary"], {"chains": 2, "shown": 2, "critical": 1, "people": 3, "days": 2}
        )
        self.assertEqual(
            [chain["date"] for chain in snapshot["chains"]], ["2026-03-18", "2026-03-17"]
        )
        top = snapshot["people"][0]
        self.assertEqual((top["pin"], top["chainDays"], top["group"]), ("4100", 2, "Группа 01-01"))
        self.assertEqual(top["partners"][0], {"pin": "4101", "fio": "S1 N1", "chains": 2})
        self.assertEqual(self._snapshot(min_people=3)["summary"]["chains"], 1)

    def _communicator(self, user):
        from channels.testing import WebsocketCommunicator

        from monitoring_app.ws_shared_points import SharedPointsConsumer

        consumer = SharedPointsConsumer.as_asgi()

        async def app(scope, receive, send):
            return await consumer(cast(Any, {**scope, "user": user}), receive, send)

        return WebsocketCommunicator(app, "/ws/shared-points/")

    async def test_anonymous_socket_is_closed(self):
        from django.contrib.auth.models import AnonymousUser

        communicator = self._communicator(AnonymousUser())
        connected, code = await communicator.connect()
        self.assertFalse(connected)
        self.assertEqual(code, 4004)

    async def test_subscribe_sends_snapshot_and_live_update(self):
        from channels.layers import get_channel_layer

        from monitoring_app.shared_points import SHARED_POINTS_GROUP

        communicator = self._communicator(self.user)
        connected, _code = await communicator.connect()
        self.assertTrue(connected)

        await communicator.send_json_to({"type": "ping"})
        self.assertEqual((await communicator.receive_json_from())["type"], "pong")
        await communicator.send_json_to(
            {"action": "subscribe", "dateFrom": "2026-03-20", "dateTo": "2026-03-01"}
        )
        self.assertEqual(
            await communicator.receive_json_from(), {"type": "error", "error": "invalid_filters"}
        )

        await communicator.send_json_to(
            {"action": "subscribe", "dateFrom": "2026-03-16", "dateTo": "2026-03-22"}
        )
        snapshot = await communicator.receive_json_from(timeout=5)
        self.assertEqual((snapshot["type"], snapshot["summary"]["chains"]), ("snapshot", 2))

        layer = get_channel_layer()
        assert layer is not None
        await layer.group_send(
            SHARED_POINTS_GROUP, {"type": "chains.changed", "days": ["2026-04-01"]}
        )
        self.assertTrue(await communicator.receive_nothing(timeout=1.5))
        await layer.group_send(
            SHARED_POINTS_GROUP, {"type": "chains.changed", "days": ["2026-03-17"]}
        )
        self.assertEqual((await communicator.receive_json_from(timeout=5))["type"], "changed")
        self.assertEqual((await communicator.receive_json_from(timeout=5))["type"], "snapshot")
        await communicator.disconnect()


class LessonAttendanceAutoCloseTaskTest(TestCase):
    def setUp(self):
        self.staff = Staff.objects.create(
            pin="S7000S",
            name="Late",
            surname="Lesson",
        )

    def _create_lesson(self, first_in, *, date_at=None):
        return LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="Duty",
            tutor_id=1,
            tutor="Tutor",
            first_in=first_in,
            last_out=None,
            latitude=43.2389,
            longitude=71.8897,
            date_at=date_at or first_in.date(),
        )

    @patch.dict(
        vars(conf),
        LESSON_ATTENDANCE_AUTO_CLOSE_DEFAULT_MINUTES=120,
        LESSON_ATTENDANCE_AUTO_CLOSE_EVENING_START_HOUR=18,
        LESSON_ATTENDANCE_AUTO_CLOSE_EVENING_MINUTES=90,
        LESSON_ATTENDANCE_AUTO_CLOSE_LATE_START_HOUR=20,
        LESSON_ATTENDANCE_AUTO_CLOSE_LATE_MINUTES=60,
    )
    def test_update_lesson_attendance_last_out_uses_time_bands_and_caps_day_end(self):
        target_day = timezone.localdate() - timedelta(days=1)
        day_lesson = self._create_lesson(
            timezone.make_aware(datetime.combine(target_day, datetime.min.time())).replace(
                hour=14,
                minute=0,
            )
        )
        evening_lesson = self._create_lesson(
            timezone.make_aware(datetime.combine(target_day, datetime.min.time())).replace(
                hour=18,
                minute=0,
            )
        )
        late_lesson = self._create_lesson(
            timezone.make_aware(datetime.combine(target_day, datetime.min.time())).replace(
                hour=20,
                minute=30,
            )
        )
        end_of_day_lesson = self._create_lesson(
            timezone.make_aware(datetime.combine(target_day, datetime.min.time())).replace(
                hour=23,
                minute=30,
            )
        )

        monitoring_tasks.update_lesson_attendance_last_out()

        day_lesson.refresh_from_db()
        evening_lesson.refresh_from_db()
        late_lesson.refresh_from_db()
        end_of_day_lesson.refresh_from_db()

        self.assertEqual(
            timezone.localtime(day_lesson.last_out),
            timezone.localtime(day_lesson.first_in) + timedelta(minutes=120),
        )
        self.assertEqual(
            timezone.localtime(evening_lesson.last_out),
            timezone.localtime(evening_lesson.first_in) + timedelta(minutes=90),
        )
        self.assertEqual(
            timezone.localtime(late_lesson.last_out),
            timezone.localtime(late_lesson.first_in) + timedelta(minutes=60),
        )
        self.assertEqual(
            timezone.localtime(end_of_day_lesson.last_out),
            timezone.make_aware(
                datetime.combine(target_day, datetime.max.time()),
                timezone.get_current_timezone(),
            ),
        )

    @patch.dict(
        vars(conf),
        LESSON_ATTENDANCE_AUTO_CLOSE_DEFAULT_MINUTES=120,
        LESSON_ATTENDANCE_AUTO_CLOSE_EVENING_START_HOUR=18,
        LESSON_ATTENDANCE_AUTO_CLOSE_EVENING_MINUTES=90,
        LESSON_ATTENDANCE_AUTO_CLOSE_LATE_START_HOUR=20,
        LESSON_ATTENDANCE_AUTO_CLOSE_LATE_MINUTES=60,
    )
    def test_update_lesson_attendance_last_out_does_not_close_day_lesson_too_early(
        self,
    ):
        fixed_now = timezone.make_aware(datetime(2026, 3, 20, 15, 0))
        lesson = self._create_lesson(
            fixed_now - timedelta(minutes=70),
            date_at=fixed_now.date(),
        )

        with patch("monitoring_app.tasks.timezone.now", return_value=fixed_now):
            monitoring_tasks.update_lesson_attendance_last_out()

        lesson.refresh_from_db()
        self.assertIsNone(lesson.last_out)

    def test_update_lesson_attendance_last_out_closes_every_batch(self):
        first_in = timezone.make_aware(
            datetime.combine(timezone.localdate() - timedelta(days=1), datetime.min.time())
        ).replace(hour=10)
        LessonAttendance.objects.bulk_create(
            LessonAttendance(
                staff=self.staff,
                subject_name="Duty",
                tutor_id=1,
                tutor="Tutor",
                first_in=first_in,
                latitude=43.2389,
                longitude=71.8897,
                date_at=first_in.date(),
            )
            for _ in range(2500)
        )

        monitoring_tasks.update_lesson_attendance_last_out()

        self.assertFalse(LessonAttendance.objects.filter(last_out__isnull=True).exists())


class RemoteWorkCreditTest(TestCase):
    """Удалёнка: время СКУД — как есть, недостающее до нормы — зачёт без подтверждения."""

    def setUp(self):
        Cache.clear()
        self.staff = Staff.objects.create(pin="T0001T", name="И. И.", surname="Иванов")

    def _office(self, day, hours):
        first_in = timezone.make_aware(datetime.combine(day, datetime.min.time())).replace(hour=9)
        StaffAttendance.objects.create(
            staff=self.staff,
            date_at=day + timedelta(days=1),
            first_in=first_in,
            last_out=first_in + timedelta(hours=hours),
            effective_work_seconds=hours * 3600,
        )

    def test_half_day_in_office_rest_from_home(self):
        RemoteWork.objects.create(staff=self.staff, permanent_remote=True)
        self._office(date(2026, 3, 10), 4)

        detail = get_staff_detail(self.staff, date(2026, 3, 10), date(2026, 3, 11))

        came, stayed_home = detail["attendance"]["10-03-2026"], detail["attendance"]["11-03-2026"]
        self.assertEqual(
            (came["total_minutes"], came["remote_credited_minutes"], came["percent_day"]),
            (240, 240, 100),
        )

        self.assertEqual(
            (stayed_home["total_minutes"], stayed_home["remote_credited_minutes"]), (0, 480)
        )

    def test_credit_share_caps_unverified_time(self):
        RemoteWork.objects.create(staff=self.staff, permanent_remote=True, credit_percent=50)

        detail = get_staff_detail(self.staff, date(2026, 3, 11), date(2026, 3, 11))

        self.assertEqual(detail["attendance"]["11-03-2026"]["percent_day"], 50)

    def _digital(self, day, *spans):
        from monitoring_app.models import RemoteActivityDay

        def aware(hour):
            return timezone.make_aware(datetime.combine(day, datetime.min.time())).replace(
                hour=hour
            )

        RemoteActivityDay.objects.create(
            staff=self.staff,
            day=day,
            intervals=[[aware(a).isoformat(), aware(b).isoformat()] for a, b in spans],
        )

    def test_sunday_work_from_home_counts_without_any_button(self):
        RemoteWork.objects.create(staff=self.staff, permanent_remote=True)
        self._digital(date(2026, 3, 15), (10, 12))

        day = get_staff_detail(self.staff, date(2026, 3, 15), date(2026, 3, 15))["attendance"][
            "15-03-2026"
        ]

        self.assertEqual((day["is_weekend"], day["remote_activity_minutes"]), (True, 120))
        self.assertEqual(day["total_minutes"], 120)

    def test_weekday_office_plus_home_not_double_counted(self):
        RemoteWork.objects.create(staff=self.staff, permanent_remote=True)
        self._office(date(2026, 3, 10), 4)
        self._digital(date(2026, 3, 10), (10, 11), (14, 16))

        day = get_staff_detail(self.staff, date(2026, 3, 10), date(2026, 3, 10))["attendance"][
            "10-03-2026"
        ]

        self.assertEqual(
            (day["total_minutes"], day["remote_activity_minutes"], day["remote_credited_minutes"]),
            (360, 120, 120),
        )

    def test_activity_sessions_merge_short_gaps(self):
        from monitoring_app.models import RemoteActivityDay
        from monitoring_app.services.attendance_day import record_activity

        start = timezone.make_aware(datetime(2026, 3, 10, 10))
        for minutes in (0, 5, 10, 40):
            record_activity(self.staff.id, start + timedelta(minutes=minutes))

        row = RemoteActivityDay.objects.get(staff=self.staff)
        self.assertEqual((len(row.intervals), row.active_seconds), (2, 600))

    def test_middleware_records_linked_user(self):
        from monitoring_app.models import RemoteActivityDay

        user = User.objects.create_user("ivanov", password="pass12345")
        self.staff.user = user
        self.staff.save(update_fields=["user"])
        Cache.clear()
        self.client.force_login(user)

        self.client.get("/api/app-version/")
        self.assertFalse(RemoteActivityDay.objects.filter(staff=self.staff).exists())

        self.assertEqual(self.client.post("/api/activity/heartbeat/").status_code, 204)
        self.assertTrue(RemoteActivityDay.objects.filter(staff=self.staff).exists())

    def test_excel_remote_day_without_presence_shows_credit(self):
        RemoteWork.objects.create(staff=self.staff, permanent_remote=True)

        rows = utils.collect_attendance_data([self.staff], date(2026, 3, 11), date(2026, 3, 11))

        self.assertIn("Зачтено удалённо: 8 ч 00 мин", rows[0][3])

    def test_sunday_end_to_end_without_manual_link(self):
        """Иванов И. И. на удалёнке работает в воскресенье: ни кнопок, ни ручной привязки."""
        from monitoring_app.models import RemoteActivityDay

        RemoteWork.objects.create(staff=self.staff, permanent_remote=True)
        user = User.objects.create_user(
            "ivanov", password="pass12345", last_name="Ivanov", first_name="I. I."
        )
        self.client.force_login(user)
        sunday = timezone.make_aware(datetime(2026, 3, 15, 10))
        for minutes in (0, 10):
            Cache.delete(f"activity_tick:{user.pk}")
            with patch(
                "django.utils.timezone.now", return_value=sunday + timedelta(minutes=minutes)
            ):
                self.assertEqual(self.client.post("/api/activity/heartbeat/").status_code, 204)

        self.staff.refresh_from_db()
        self.assertEqual(self.staff.user_id, user.pk)
        self.assertEqual(RemoteActivityDay.objects.get(staff=self.staff).active_seconds, 600)
        day = get_staff_detail(self.staff, date(2026, 3, 15), date(2026, 3, 15))["attendance"][
            "15-03-2026"
        ]
        self.assertEqual((day["is_weekend"], day["remote_activity_minutes"]), (True, 10))

    def test_ambiguous_account_is_not_linked(self):
        from monitoring_app.services.attendance_day import staff_id_for_user

        twin = Staff.objects.create(pin="T0003T", name="И. И.", surname="Иванов")
        for person in (self.staff, twin):
            RemoteWork.objects.create(staff=person, permanent_remote=True)
        user = User.objects.create_user("ivanov2", last_name="Ivanov", first_name="I. I.")

        self.assertEqual(staff_id_for_user(user), 0)

    def test_kazakh_name_is_linked_by_latin_login(self):
        from monitoring_app.services.attendance_day import staff_id_for_user

        kazakh = Staff.objects.create(pin="T0004T", name="Ұлан", surname="Несіпбеков")
        RemoteWork.objects.create(staff=kazakh, permanent_remote=True)
        user = User.objects.create_user("ulan.nesipbekov")

        self.assertEqual(staff_id_for_user(user), kazakh.id)

    def test_full_office_day_gets_no_credit(self):
        from monitoring_app.services import attendance_day

        self.assertEqual(attendance_day.remote_credit_minutes(9 * 60, 100), 0)
        self.assertEqual(attendance_day.remote_credit_minutes(2 * 60, 50), 240)


class AdminPagesSmokeTest(TestCase):
    def test_touched_admin_pages_render(self):
        user = User.objects.create_superuser("admin-smoke", "a@example.com", "pass12345")
        self.client.force_login(user)
        staff = Staff.objects.create(pin="S9100S", name="И. И.", surname="Иванов")
        StaffAttendance.objects.create(staff=staff, date_at=date(2026, 3, 11))
        editable = ("apikey", "classlocation", "staff", "remotework", "childdepartment")
        pages = [
            "/admin/",
            "/admin/monitoring_app/staffattendance/",
            "/admin/monitoring_app/lessonattendance/",
        ] + [f"/admin/monitoring_app/{m}/{suffix}" for m in editable for suffix in ("", "add/")]
        statuses = {url: self.client.get(url).status_code for url in pages}
        self.assertEqual(statuses, dict.fromkeys(pages, 200))
        index = self.client.get("/admin/").content.decode()
        self.assertIn("Фото на проверке", index)
        self.assertIn("Персонал и отделы", index)

    def test_lesson_attendance_filters_combine_in_one_submit(self):
        self.client.force_login(User.objects.create_superuser("a", "a@example.com", "pass12345"))
        root = ChildDepartment.objects.create(id="ROOT-F", name="Факультет")
        group = ChildDepartment.objects.create(id="GROUP-F", name="СФ24 311", parent=root)
        staff = Staff.objects.create(pin="S1S", name="A", surname="B", department=group)
        today = timezone.localdate()
        for source, day in (
            ("dot.medkrmu.kz", today),
            ("commander.medkrmu.kz", today),
            ("", today - timedelta(days=40)),
        ):
            LessonAttendance.objects.create(
                staff=staff,
                tutor_id=1,
                tutor="T",
                first_in=timezone.now(),
                latitude=1,
                longitude=1,
                date_at=day,
                source=source,
            )
        old = date_format(today - timedelta(days=40), "SHORT_DATE_FORMAT")
        empty = {"date_range": "", "photo_effective_status": "", "staff_department": ""}
        cases = [
            (empty, 3),
            ({"source": "-"}, 1),
            ({"source": "dot.medkrmu.kz", "date_range": "today"}, 1),
            ({"staff_department": "ROOT-F", "date_range": "today"}, 2),
            ({"date_at_from": old, "date_at_to": old}, 1),
            ({"photo_effective_status": "suspicious"}, 0),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                page = self.client.get("/admin/monitoring_app/lessonattendance/", params)
                self.assertEqual(page.context["cl"].result_count, expected)


class AdminFiltersTest(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_superuser("admin-filters", "a@example.com", "pass12345")
        self.client.force_login(self.user)
        self.root = ChildDepartment.objects.create(id="ROOT-F", name="Факультет")
        group = ChildDepartment.objects.create(id="GROUP-F", name="Группа", parent=self.root)
        self.staff = Staff.objects.create(pin="S1S", name="A", surname="B", department=group)

    def _count(self, model, **params):
        page = self.client.get(f"/admin/monitoring_app/{model}/", params)
        self.assertEqual(page.status_code, 200, params)
        return page.context["cl"].result_count

    def test_every_filter_of_every_section_accepts_its_own_values(self):
        PublicHoliday.objects.create(date=timezone.localdate(), name="Праздник")
        SkudDevice.objects.create(serial="T1", area="Зона 1")
        checked = 0
        for model, model_admin in admin_site._registry.items():
            if not (model_admin.list_filter and isinstance(model_admin, UnfoldModelAdmin)):
                continue
            url = reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist")
            page = self.client.get(url)
            self.assertContains(page, 'id="filter-form"', msg_prefix=url)
            for spec in page.context["cl"].filter_specs:
                form = next(iter(spec.choices(page.context["cl"])))["form"]
                for name, field in form.fields.items():
                    values = [str(value) for value, _label in getattr(field, "choices", []) if value]
                    if name == "photo_effective_status":
                        # Поиск по JSON-тегам SQLite не умеет
                        values = [v for v in values if "review" not in v]
                    for value in values or ["31.12.2026" if "Date" in type(field).__name__ else "1"]:
                        with self.subTest(url=url, name=name, value=value):
                            response = self.client.get(url, {name: value})
                            self.assertEqual(response.status_code, 200)
                            checked += 1
        self.assertGreater(checked, 80)

    def test_date_range_includes_whole_last_day(self):
        token = PasswordResetToken.objects.create(user=self.user)
        late = timezone.make_aware(datetime(2026, 12, 10, 23, 30))
        PasswordResetToken.objects.filter(pk=token.pk).update(created_at=late)
        name = "passwordresettoken"
        self.assertEqual(self._count(name, created_at_from="10.12.2026", created_at_to="10.12.2026"), 1)
        self.assertEqual(self._count(name, created_at_from="11.12.2026"), 0)
        self.assertEqual(self._count(name, created_at_to="09.12.2026"), 0)

    def test_skud_dates_mean_shift_day_and_override_default_period(self):
        # Смена 10.03 лежит в базе строкой за 11.03
        StaffAttendance.objects.create(
            staff=self.staff,
            date_at=date(2026, 3, 11),
            first_in=timezone.make_aware(datetime(2026, 3, 10, 9)),
            area_name_in="A",
            area_name_out="A",
        )
        self.assertEqual(self._count("staffattendance"), 0)
        self.assertEqual(self._count("staffattendance", date_range="all"), 1)
        day = {"date_at_from": "10.03.2026", "date_at_to": "10.03.2026"}
        self.assertEqual(self._count("staffattendance", **day), 1)
        self.assertEqual(self._count("staffattendance", date_range="today", **day), 1)
        self.assertEqual(self._count("staffattendance", date_at_from="11.03.2026"), 0)

    def test_department_filter_includes_nested(self):
        self.assertEqual(self._count("staff", department_hierarchy=self.root.pk), 1)
        self.assertEqual(self._count("staff", department_hierarchy="NO-SUCH"), 0)

    def test_filter_form_keeps_search_but_not_page_number(self):
        page = self.client.get("/admin/monitoring_app/staff/", {"q": "B", "p": "1"})
        self.assertContains(page, '<input type="hidden" name="q" value="B">', html=True)
        self.assertNotContains(page, 'type="hidden" name="p"')

    def test_period_bounds(self):
        today = date(2026, 12, 31)
        self.assertEqual(
            _period_bounds("last_month", today), (date(2026, 11, 1), date(2026, 11, 30))
        )
        self.assertEqual(
            _period_bounds("this_quarter", today), (date(2026, 10, 1), date(2026, 12, 31))
        )
        self.assertEqual(
            _period_bounds("last_week", today), (date(2026, 12, 21), date(2026, 12, 27))
        )
        self.assertEqual(
            _period_bounds("last_month", date(2027, 1, 5)), (date(2026, 12, 1), date(2026, 12, 31))
        )
        self.assertIsNone(_period_bounds("all", today))


class AttendanceCacheScopeTest(TestCase):
    def test_drops_only_keys_touching_changed_staff_day(self):
        from monitoring_app.cache_conf import (
            invalidate_attendance_scope,
            staff_detail_cache_version,
        )

        Cache.clear()
        root = ChildDepartment.objects.create(id="ROOT-C", name="Root")
        dept = ChildDepartment.objects.create(id="LEAF-C", name="Leaf", parent=root)
        staff = Staff.objects.create(pin="S9001S", name="A", surname="B", department=dept)
        v = staff_detail_cache_version()
        keys = {
            f"staff_detail_{v}_S9001S_2026-03-01_2026-03-31": False,
            f"staff_detail_{v}_S9001S_2026-04-01_2026-04-30": True,
            f"staff_detail_{v}_S9002S_2026-03-01_2026-03-31": True,
            f"staff_detail_{v}_ROOT-C_2026-03-01_2026-03-31": False,
            f"map_location_{v}_2026-03-10_True": False,
            f"map_location_{v}_2026-03-11_True": True,
            f"staff_attendance_stats_{v}_2026-03-10_S9001S": False,
            f"staff_attendance_stats_{v}_2026-03-10_None": False,
            f"staff_attendance_stats_{v}_2026-03-10_S9002S": True,
            f"staff_attendance_stats_{v}_2026-03-11_S9001S": True,
            "attendance_today_S9001S_2026-03-10": False,
            "attendance_today_S9002S_2026-03-10": True,
        }
        for key in keys:
            Cache.set(key, 1)

        invalidate_attendance_scope([staff.id], [date(2026, 3, 10)])

        self.assertEqual({key: Cache.get(key) is not None for key in keys}, keys)


class AttendanceCacheRedisIndexTest(TestCase):
    """Точечная инвалидация на Redis читает индекс set_tracked, а не весь keyspace."""

    def test_index_drives_deletion_and_prunes_expired(self):
        from django.core.cache.backends.redis import RedisCache

        from monitoring_app.cache_conf import (
            invalidate_attendance_scope,
            set_tracked,
            staff_detail_cache_version,
        )

        redis = RedisCache("redis://127.0.0.1:6379/15", {"KEY_PREFIX": "idx-test"})
        try:
            redis.clear()
        except Exception as exc:
            self.skipTest(f"Redis недоступен: {exc}")
        staff = Staff.objects.create(pin="S9300S", name="И. И.", surname="Иванов")
        v = staff_detail_cache_version()
        march, april = (
            f"staff_detail_{v}_S9300S_2026-03-01_2026-03-31",
            f"staff_detail_{v}_S9300S_2026-04-01_2026-04-30",
        )
        set_tracked(march, 1, 60, cache=redis)
        set_tracked(april, 1, 60, cache=redis)
        set_tracked(f"map_location_{v}_2026-03-01_x", 1, 60, cache=redis)
        redis.delete(f"map_location_{v}_2026-03-01_x")
        redis.set("unrelated_key", 1, 60)

        invalidate_attendance_scope([staff.id], [date(2026, 3, 10)], cache=redis)

        client = cast(Any, redis)._cache.get_client(write=True)
        self.assertEqual(
            (redis.get(march), redis.get(april), redis.get("unrelated_key")), (None, 1, 1)
        )
        self.assertEqual(
            client.smembers(redis.make_key("attendance_cache_index")),
            {redis.make_key(april).encode()},
        )
        redis.clear()


class DepartmentStatsPaginationTest(APITestCase):
    def setUp(self):
        Cache.clear()
        department = ChildDepartment.objects.create(id="D-PAGES", name="Pages")
        Staff.objects.create(pin="S7001S", name="A", surname="B", department=department)
        user = User.objects.create_user(username="pages-api", password="12345")
        key = APIKey.objects.create(key_name="Pages", created_by=user)
        self.client.credentials(HTTP_X_API_KEY=key.key)

    def test_requires_auth(self):
        self.client.credentials()
        url = "/api/department/stats/D-PAGES/?start_date=2026-03-09&end_date=2026-03-10"
        self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)

    def test_pages_slice_one_cached_result(self):
        url = "/api/department/stats/D-PAGES/?start_date=2026-03-09&end_date=2026-03-10"
        first = self.client.get(url + "&page_size=1&page=1").json()
        second = self.client.get(url + "&page_size=1&page=2").json()
        whole = self.client.get(url).json()

        self.assertEqual((first["count"], second["count"], whole["count"]), (2, 2, 2))
        self.assertEqual(
            [*first["results"], *second["results"]],
            whole["results"],
        )


class StaffAdminAttendanceHistoryTest(TestCase):
    def setUp(self):
        Cache.clear()
        self.staff_admin = StaffAdmin(Staff, admin_site)
        self.staff = Staff.objects.create(
            pin="S8123S",
            name="Admin",
            surname="History",
        )

    def test_attendance_history_uses_staff_event_day_not_save_day(self):
        event_in = timezone.make_aware(datetime(2026, 3, 10, 9, 5))
        StaffAttendance.objects.create(
            staff=self.staff,
            date_at=datetime(2026, 3, 11).date(),
            first_in=event_in,
            last_out=event_in + timedelta(hours=8),
            area_name_in="цос",
            area_name_out="цос",
        )

        with patch(
            "monitoring_app.admin.timezone.localdate",
            return_value=datetime(2026, 3, 12).date(),
        ):
            html = str(self.staff_admin.attendance_history(self.staff))

        self.assertRegex(
            html,
            r'(?s)data-attendance-day="2026-03-10".*?09:05.*?Запись СКУД.*?11\.03\.2026',
        )


class StaffAdminRemoteHistoryTest(TestCase):
    def test_history_shows_same_remote_split_as_reports(self):
        staff = Staff.objects.create(pin="T0004T", name="И. И.", surname="Иванов")
        RemoteWork.objects.create(staff=staff, permanent_remote=True)
        first_in = timezone.make_aware(datetime(2026, 3, 10, 9))
        StaffAttendance.objects.create(
            staff=staff,
            date_at=date(2026, 3, 11),
            first_in=first_in,
            last_out=first_in + timedelta(hours=4),
            effective_work_seconds=4 * 3600,
        )
        with patch("monitoring_app.admin.timezone.localdate", return_value=date(2026, 3, 11)):
            html = StaffAdmin(Staff, admin_site).attendance_history(staff)

        self.assertRegex(
            html,
            r'(?s)data-attendance-day="2026-03-10" data-attendance-source="remote".*?'
            r"100%.*?В здании.*?4 ч 00 мин.*?Зачтено.*?4 ч 00 мин",
        )


class ClassLocationAdminAttendanceStatsTest(TestCase):
    def setUp(self):
        Cache.clear()
        self.factory = RequestFactory()
        self.location_admin = ClassLocationAdmin(ClassLocation, admin_site)
        self.staff = Staff.objects.create(
            pin="S9001S",
            name="Geo",
            surname="Case",
        )
        self.location = ClassLocation.objects.create(
            name="Точка А",
            address="Адрес А",
            latitude=43.2389,
            longitude=71.8897,
            acceptance_radius_m=90,
        )

    def test_attendance_stats_uses_configured_location_radius(self):
        lesson_time = timezone.make_aware(datetime(2026, 3, 5, 9, 0))
        LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="Math",
            tutor_id=1,
            tutor="Tutor",
            first_in=lesson_time,
            last_out=lesson_time + timedelta(hours=1),
            latitude=self.location.latitude,
            longitude=self.location.longitude + 0.0011,
            date_at=lesson_time.date(),
        )
        LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="Math",
            tutor_id=1,
            tutor="Tutor",
            first_in=lesson_time + timedelta(days=1),
            last_out=lesson_time + timedelta(days=1, hours=1),
            latitude=self.location.latitude,
            longitude=self.location.longitude + 0.0020,
            date_at=(lesson_time + timedelta(days=1)).date(),
        )

        fixed_now = timezone.make_aware(datetime(2026, 3, 20, 12, 0))
        with (
            patch("monitoring_app.admin.timezone.now", return_value=fixed_now),
            patch(
                "monitoring_app.admin.timezone.localdate",
                return_value=fixed_now.date(),
            ),
        ):
            html = str(self.location_admin.attendance_stats(self.location))

        self.assertIn("Всего отметок 1", html)
        self.assertIn("аналитический радиус 90 м", html)

    def test_changelist_queryset_annotates_counts_for_sorting_and_filtering(self):
        busy_location = ClassLocation.objects.create(
            name="Точка B",
            address="Адрес B",
            latitude=43.24,
            longitude=71.89,
            acceptance_radius_m=120,
        )
        quiet_location = ClassLocation.objects.create(
            name="Точка C",
            address="Адрес C",
            latitude=43.25,
            longitude=71.90,
            acceptance_radius_m=80,
        )
        lesson_time = timezone.now() - timedelta(days=10)
        for offset in range(3):
            LessonAttendance.objects.create(
                staff=self.staff,
                subject_name=f"Busy {offset}",
                tutor_id=1,
                tutor="Tutor",
                first_in=lesson_time + timedelta(days=offset),
                last_out=lesson_time + timedelta(days=offset, hours=1),
                latitude=busy_location.latitude,
                longitude=busy_location.longitude + 0.0004,
                date_at=(lesson_time + timedelta(days=offset)).date(),
            )
        request = self.factory.get(
            "/admin/monitoring_app/classlocation/",
            {"attendance_period": "180"},
        )

        queryset = self.location_admin.get_queryset(request).order_by(
            "-_attendance_hits_period",
            "id",
        )
        counts_by_id = {
            item.id: getattr(item, "_attendance_hits_period")
            for item in queryset
            if item.id in {busy_location.id, quiet_location.id}
        }

        self.assertEqual(counts_by_id[busy_location.id], 3)
        self.assertEqual(counts_by_id[quiet_location.id], 0)

        zero_qs = queryset.filter(_attendance_hits_period=0)
        self.assertIn(quiet_location.id, list(zero_qs.values_list("id", flat=True)))
        self.assertNotIn(busy_location.id, list(zero_qs.values_list("id", flat=True)))

    def test_changelist_default_period_uses_calendar_month_window(self):
        lesson_in_old_partial_month = timezone.make_aware(datetime(2025, 9, 25, 9, 0))
        lesson_in_default_window = timezone.make_aware(datetime(2025, 10, 5, 9, 0))
        for lesson_time in (lesson_in_old_partial_month, lesson_in_default_window):
            LessonAttendance.objects.create(
                staff=self.staff,
                subject_name=f"Window {lesson_time.date()}",
                tutor_id=1,
                tutor="Tutor",
                first_in=lesson_time,
                last_out=lesson_time + timedelta(hours=1),
                latitude=self.location.latitude,
                longitude=self.location.longitude,
                date_at=lesson_time.date(),
            )

        fixed_now = timezone.make_aware(datetime(2026, 3, 20, 12, 0))
        request = self.factory.get(
            "/admin/monitoring_app/classlocation/",
            {"attendance_period": "6m"},
        )
        with (
            patch("monitoring_app.admin.timezone.now", return_value=fixed_now),
            patch(
                "monitoring_app.admin.timezone.localdate",
                return_value=fixed_now.date(),
            ),
        ):
            queryset = self.location_admin.get_queryset(request)
            location = queryset.get(pk=self.location.pk)

        self.assertEqual(getattr(location, "_attendance_hits_period"), 1)

        reset_request = self.factory.get("/admin/monitoring_app/classlocation/")
        reset_location = self.location_admin.get_queryset(reset_request).get(pk=self.location.pk)
        self.assertEqual(getattr(reset_location, "_attendance_hits_period"), 0)

    def test_changelist_assigns_overlapping_visit_to_nearest_location(self):
        near_location = ClassLocation.objects.create(
            name="Точка B",
            address="Адрес B",
            latitude=43.2389,
            longitude=71.8910,
            acceptance_radius_m=250,
        )
        lesson_time = timezone.now() - timedelta(days=10)
        LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="Nearest",
            tutor_id=1,
            tutor="Tutor",
            first_in=lesson_time,
            last_out=lesson_time + timedelta(hours=1),
            latitude=43.2389,
            longitude=71.8901,
            date_at=lesson_time.date(),
        )
        request = self.factory.get(
            "/admin/monitoring_app/classlocation/",
            {"attendance_period": "180"},
        )

        queryset = self.location_admin.get_queryset(request)
        counts_by_id = {
            item.id: getattr(item, "_attendance_hits_period")
            for item in queryset
            if item.id in {self.location.id, near_location.id}
        }

        self.assertEqual(counts_by_id[self.location.id], 1)
        self.assertEqual(counts_by_id[near_location.id], 0)

    def test_export_attendance_uses_geo_counts_for_selected_period(self):
        from io import BytesIO

        from openpyxl import load_workbook

        near_location = ClassLocation.objects.create(
            name="Точка B",
            address="Адрес B",
            latitude=43.2389,
            longitude=71.8910,
            acceptance_radius_m=250,
        )
        empty_location = ClassLocation.objects.create(
            name="Альфа",
            address="Адрес C",
            latitude=43.25,
            longitude=71.90,
            acceptance_radius_m=80,
        )
        lesson_time = timezone.make_aware(datetime(2026, 3, 10, 9, 0))
        LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="Nearest",
            tutor_id=1,
            tutor="Tutor",
            first_in=lesson_time,
            last_out=lesson_time + timedelta(hours=1),
            latitude=43.2389,
            longitude=71.8901,
            date_at=lesson_time.date(),
        )
        fixed_now = timezone.make_aware(datetime(2026, 3, 20, 12, 0))
        request = self.factory.post(
            "/admin/monitoring_app/classlocation/"
            "?attendance_from=2025-09-01&attendance_to=2026-07-31"
        )
        queryset = ClassLocation.objects.filter(
            pk__in=[self.location.pk, near_location.pk, empty_location.pk]
        )
        with (
            patch("monitoring_app.admin.timezone.now", return_value=fixed_now),
            patch(
                "monitoring_app.admin.timezone.localdate",
                return_value=fixed_now.date(),
            ),
        ):
            response = self.location_admin.export_attendance(request, queryset)

        wb = load_workbook(BytesIO(response.content))
        ws = wb.active
        assert ws is not None
        data_rows = [row for row in ws.iter_rows(min_row=3, values_only=True) if row[0]]
        self.assertEqual([row[0] for row in data_rows], ["Точка А", "Альфа", "Точка B"])
        self.assertEqual([row[3] for row in data_rows], [1, 0, 0])
        created_cell = ws.cell(row=3, column=3)
        self.assertIsInstance(created_cell.value, datetime)
        self.assertEqual(created_cell.number_format, "m/d/yy h:mm")
        header_font = ws.cell(row=2, column=1).font
        self.assertEqual(header_font.color.rgb[-6:], "FFFFFF")
        self.assertIn("Attendance", ws.tables)
        self.assertGreaterEqual(ws.column_dimensions["A"].width, 16)
        self.assertEqual(ws.column_dimensions["C"].width, 20)

    def test_custom_and_academic_period_windows(self):
        lesson_in = timezone.make_aware(datetime(2025, 9, 1, 9, 0))
        lesson_out = timezone.make_aware(datetime(2026, 8, 1, 9, 0))
        for lesson_time in (lesson_in, lesson_out):
            LessonAttendance.objects.create(
                staff=self.staff,
                subject_name=f"Range {lesson_time.date()}",
                tutor_id=1,
                tutor="Tutor",
                first_in=lesson_time,
                last_out=lesson_time + timedelta(hours=1),
                latitude=self.location.latitude,
                longitude=self.location.longitude,
                date_at=lesson_time.date(),
            )
        fixed_now = timezone.make_aware(datetime(2026, 8, 18, 12, 0))
        request = self.factory.get(
            "/admin/monitoring_app/classlocation/",
            {"attendance_from": "2025-09-01", "attendance_to": "2026-07-31"},
        )
        with (
            patch("monitoring_app.admin.timezone.now", return_value=fixed_now),
            patch(
                "monitoring_app.admin.timezone.localdate",
                return_value=fixed_now.date(),
            ),
        ):
            custom_qs = self.location_admin.get_queryset(request)
            academic_request = self.factory.get(
                "/admin/monitoring_app/classlocation/",
                {"attendance_period": "academic"},
            )
            academic_qs = self.location_admin.get_queryset(academic_request)

        self.assertEqual(
            getattr(custom_qs.get(pk=self.location.pk), "_attendance_hits_period"),
            1,
        )
        self.assertEqual(
            getattr(academic_qs.get(pk=self.location.pk), "_attendance_hits_period"),
            1,
        )


class PublicHolidayAdminInitialDataTest(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.admin = PublicHolidayAdmin(PublicHoliday, admin_site)

    def test_get_changeform_initial_data_sets_typed_defaults(self):
        request = self.factory.get("/admin/monitoring_app/publicholiday/add/")

        with patch(
            "monitoring_app.admin.timezone.localdate",
            return_value=datetime(2026, 3, 20).date(),
        ):
            initial = self.admin.get_changeform_initial_data(request)

        self.assertEqual(initial["date"], datetime(2026, 3, 20).date())
        self.assertIs(initial["is_working_day"], False)


class PublicHolidayAPITest(APITestCase):
    def setUp(self):
        super().setUp()
        Cache.clear()
        self.user = User.objects.create_user(
            username="public-holiday-api-user",
            password="12345",
        )
        self.api_key = APIKey.objects.create(
            key_name="Public Holiday API Key",
            created_by=self.user,
        )
        self.client.credentials(HTTP_X_API_KEY=self.api_key.key)
        self.list_url = reverse("public_holiday_list_create")
        self.bulk_url = reverse("public_holiday_bulk_update")

    def test_public_holiday_crud_and_bulk(self):
        create_resp = self.client.post(
            self.list_url,
            [{"date": "2026-01-01", "name": "Новый год"}],
            format="json",
        )
        self.assertEqual(create_resp.status_code, status.HTTP_201_CREATED)
        holiday_id = create_resp.data["results"][0]["id"]

        list_resp = self.client.get(self.list_url)
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(list_resp.data["results"]), 1)

        detail_url = reverse("public_holiday_detail", kwargs={"pk": holiday_id})
        patch_resp = self.client.patch(
            detail_url,
            {"name": "Новый год (обновлено)"},
            format="json",
        )
        self.assertEqual(patch_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_resp.data["name"], "Новый год (обновлено)")

        bulk_resp = self.client.patch(
            self.bulk_url,
            [{"id": holiday_id, "is_working_day": True}],
            format="json",
        )
        self.assertEqual(bulk_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(bulk_resp.data["results"][0]["is_working_day"])

        delete_resp = self.client.delete(
            self.list_url,
            {"ids": [holiday_id]},
            format="json",
        )
        self.assertEqual(delete_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(PublicHoliday.objects.filter(id=holiday_id).count(), 0)


class FetcherViewTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="fetcher_user", password="12345")
        self.api_key = APIKey.objects.create(
            key_name="Fetcher Test Key",
            created_by=self.user,
        )
        self.url = reverse("fetcher")
        self.client.credentials(HTTP_X_API_KEY=self.api_key.key)

    @patch(
        "monitoring_app.views.attendance_fetcher.AsyncAttendanceFetcher.get_all_attendance",
        new_callable=AsyncMock,
    )
    def test_fetcher_success_response_contains_summary_and_duration(self, mock_get_all_attendance):
        mock_get_all_attendance.return_value = {
            "days": 2,
            "source_date": "2026-02-06",
            "save_date": "2026-02-07",
            "total_pins": 10,
            "successful_requests": 10,
            "failed_requests": 0,
            "pins_with_events": 8,
            "pins_without_events": 2,
            "created_records": 5,
            "updated_records": 5,
            "event_time_parse_errors": 0,
            "failed_pins": [],
            "errors": [],
        }

        response = self.client.get(self.url, {"days": 2})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data.get("message"), "Done")
        self.assertIn("duration_seconds", response.data)
        self.assertIn("duration_human_readable", response.data)
        self.assertIn("fetch_summary", response.data)
        self.assertEqual(response.data.get("status"), "success")
        self.assertEqual(response.data["fetch_summary"]["failed_requests"], 0)
        mock_get_all_attendance.assert_awaited_once_with(days=2)

    @patch(
        "monitoring_app.views.attendance_fetcher.AsyncAttendanceFetcher.get_all_attendance",
        new_callable=AsyncMock,
    )
    def test_fetcher_partial_errors_returns_207(self, mock_get_all_attendance):
        mock_get_all_attendance.return_value = {
            "days": 2,
            "source_date": "2026-02-06",
            "save_date": "2026-02-07",
            "total_pins": 10,
            "successful_requests": 7,
            "failed_requests": 3,
            "pins_with_events": 6,
            "pins_without_events": 1,
            "created_records": 4,
            "updated_records": 3,
            "event_time_parse_errors": 0,
            "failed_pins": ["T111", "T222", "T333"],
            "errors": [{"pin": "T111", "status": 401}],
        }

        response = self.client.get(self.url, {"days": 2})

        self.assertEqual(response.status_code, status.HTTP_207_MULTI_STATUS)
        self.assertEqual(response.data.get("status"), "partial_error")
        self.assertEqual(response.data.get("message"), "Done with errors.")
        self.assertEqual(response.data["fetch_summary"]["failed_requests"], 3)
        self.assertNotIn("errors", response.data["fetch_summary"])
        self.assertIn("error_statuses", response.data["fetch_summary"])

    @patch(
        "monitoring_app.views.attendance_fetcher.AsyncAttendanceFetcher.get_all_attendance",
        new_callable=AsyncMock,
    )
    def test_fetcher_all_failed_returns_502(self, mock_get_all_attendance):
        mock_get_all_attendance.return_value = {
            "days": 2,
            "source_date": "2026-02-06",
            "save_date": "2026-02-07",
            "total_pins": 10,
            "successful_requests": 0,
            "failed_requests": 10,
            "pins_with_events": 0,
            "pins_without_events": 0,
            "created_records": 0,
            "updated_records": 0,
            "event_time_parse_errors": 0,
            "failed_pins": ["T111"],
            "errors": [{"pin": "T111", "status": 401}],
        }

        response = self.client.get(self.url, {"days": 2})

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(response.data.get("status"), "failed")
        self.assertEqual(response.data.get("message"), "Fetcher failed.")

    def test_fetcher_invalid_days_returns_400(self):
        response = self.client.get(self.url, {"days": "invalid"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("error", response.data)

    @patch("monitoring_app.views.cache.add", return_value=False)
    def test_fetcher_returns_429_when_run_is_already_in_progress(self, _mock_cache_add):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.data.get("status"), "busy")

    @patch(
        "monitoring_app.views.attendance_fetcher.AsyncAttendanceFetcher.get_all_attendance",
        new_callable=AsyncMock,
    )
    def test_fetcher_response_includes_ambiguous_exit_counters(self, mock_get_all_attendance):
        mock_get_all_attendance.return_value = {
            "days": 1,
            "source_date": "2026-03-01",
            "save_date": "2026-03-02",
            "total_pins": 4,
            "successful_requests": 4,
            "failed_requests": 0,
            "pins_with_events": 4,
            "pins_without_events": 0,
            "created_records": 2,
            "updated_records": 2,
            "event_time_parse_errors": 0,
            "ambiguous_exit_candidates": 3,
            "ambiguous_resolved_as_exit": 2,
            "ambiguous_resolved_as_transfer": 1,
            "failed_pins": [],
            "errors": [],
        }

        response = self.client.get(self.url, {"days": 1})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        summary = response.data["fetch_summary"]
        self.assertEqual(summary["ambiguous_exit_candidates"], 3)
        self.assertEqual(summary["ambiguous_resolved_as_exit"], 2)
        self.assertEqual(summary["ambiguous_resolved_as_transfer"], 1)


class AppVersionEndpointTest(SimpleTestCase):
    def test_frontend_public_asset_serves_mediapipe_model(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            frontend_dir = Path(temp_dir) / "frontend"
            model_path = frontend_dir / "dist" / "mediapipe-models" / "face.task"
            model_path.parent.mkdir(parents=True, exist_ok=True)
            model_path.write_bytes(b"face-model")

            with override_settings(FRONTEND_DIR=frontend_dir):
                response = self.client.get("/mediapipe-models/face.task")
                head_response = self.client.head("/mediapipe-models/face.task")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(b"".join(cast(Any, response).streaming_content), b"face-model")
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertIn("public", response["Cache-Control"])
        self.assertEqual(head_response.status_code, status.HTTP_200_OK)
        self.assertEqual(head_response["Content-Type"], "application/octet-stream")

    def test_frontend_public_asset_serves_mediapipe_wasm(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            frontend_dir = Path(temp_dir) / "frontend"
            wasm_path = (
                frontend_dir
                / "dist"
                / "mediapipe"
                / "tasks-vision"
                / "wasm"
                / "vision_wasm_internal.wasm"
            )
            wasm_path.parent.mkdir(parents=True, exist_ok=True)
            wasm_path.write_bytes(b"wasm")

            with override_settings(FRONTEND_DIR=frontend_dir):
                response = self.client.get("/mediapipe/tasks-vision/wasm/vision_wasm_internal.wasm")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(b"".join(cast(Any, response).streaming_content), b"wasm")
        self.assertEqual(response["Content-Type"], "application/wasm")

    def test_frontend_public_asset_rejects_missing_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            frontend_dir = Path(temp_dir) / "frontend"
            (frontend_dir / "dist" / "mediapipe-models").mkdir(parents=True)

            with override_settings(FRONTEND_DIR=frontend_dir):
                response = self.client.get("/mediapipe-models/missing.task")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_app_version_returns_live_frontend_metadata_with_no_store_headers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            frontend_dir = Path(temp_dir) / "frontend"
            dist_dir = frontend_dir / "dist"
            dist_dir.mkdir(parents=True, exist_ok=True)
            expected_payload = {
                "buildId": "2026-04-01_12-30-45_123",
                "builtAtIso": "2026-04-01T12:30:45.123Z",
                "buildEpochMs": 1775046645123,
            }
            (dist_dir / "app-version.json").write_text(
                json.dumps(expected_payload),
                encoding="utf-8",
            )

            with override_settings(FRONTEND_DIR=frontend_dir):
                response = self.client.get(reverse("app-version"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), expected_payload)
        cache_control = response.get("Cache-Control", "")
        self.assertIn("no-store", cache_control)
        self.assertIn("no-cache", cache_control)
        self.assertIn("must-revalidate", cache_control)
        self.assertIn("max-age=0", cache_control)
        self.assertEqual(response.get("Pragma"), "no-cache")
        self.assertEqual(response.get("Expires"), "0")

    def test_app_version_returns_503_when_metadata_file_is_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            frontend_dir = Path(temp_dir) / "frontend"
            (frontend_dir / "dist").mkdir(parents=True, exist_ok=True)

            with override_settings(FRONTEND_DIR=frontend_dir):
                response = self.client.get(reverse("app-version"))

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(
            response.json(),
            {"error": "Build version metadata is unavailable."},
        )


class SuspiciousLocationPatternsApiTest(APITestCase):
    def setUp(self):
        super().setUp()
        Cache.clear()
        self.user = User.objects.create_user(
            username="suspicious-location-user",
            password="12345",
        )
        self.api_key = APIKey.objects.create(
            key_name="Suspicious Location API Key",
            created_by=self.user,
        )
        self.client.credentials(HTTP_X_API_KEY=self.api_key.key)
        self.url = reverse("suspicious-location-patterns")

    def _create_department(self, dept_id: str, name: str = "Test Group") -> ChildDepartment:
        return ChildDepartment.objects.create(id=dept_id, name=name)

    def _create_staff(self, pin_short: str, department: ChildDepartment) -> Staff:
        return Staff.objects.create(
            pin=f"S{pin_short}S",
            name=f"Name{pin_short}",
            surname=f"Surname{pin_short}",
            department=department,
        )

    def _create_lesson(
        self,
        staff: Staff,
        date_value: date,
        *,
        latitude: float,
        longitude: float,
        hour: int,
        minute: int = 0,
        second: int = 0,
        tutor_id: int = 1,
    ) -> LessonAttendance:
        first_in = timezone.make_aware(
            datetime(
                date_value.year,
                date_value.month,
                date_value.day,
                hour,
                minute,
                second,
            )
        )
        return LessonAttendance.objects.create(
            staff=staff,
            subject_name="Math",
            tutor_id=tutor_id,
            tutor="Tutor",
            first_in=first_in,
            last_out=first_in + timedelta(hours=1),
            latitude=latitude,
            longitude=longitude,
            date_at=date_value,
            staff_image_path=f"/photos/{staff.pin}_{date_value}_{hour}.jpg",
        )

    def _users_index(self, response) -> dict[str, dict[str, Any]]:
        return response.data["usersByPin"]

    def _dates_index(self, response) -> dict[str, dict[str, dict[str, Any]]]:
        return {
            date_value: item["usersByPin"]
            for date_value, item in response.data["datesByDate"].items()
        }

    def _get(self, department, date_from="2026-03-16", date_to="2026-03-31"):
        response = self.client.get(
            self.url,
            {"child_department_id": department.id, "date_from": date_from, "date_to": date_to},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response

    def test_group_sitting_together_is_not_flagged(self):
        department = self._create_department("D-CLASSROOM")
        for index in range(6):
            staff = self._create_staff(str(6100 + index), department)
            for day in (16, 17, 18, 19):
                self._create_lesson(
                    staff,
                    date(2026, 3, day),
                    latitude=43.2400000 + index * 0.00002 + day * 0.0000013,
                    longitude=71.9100000 + index * 0.00002 + day * 0.0000017,
                    hour=9,
                )

        response = self._get(department)

        self.assertEqual(response.data["summary"]["staffAnalyzed"], 6)
        self.assertEqual(response.data["usersByPin"], {})

    def test_marks_carry_capture_meta(self):
        department = self._create_department("D-META")
        staff = self._create_staff("6301", department)
        lessons = [
            self._create_lesson(
                staff, date(2026, 3, day), latitude=43.2095390, longitude=71.8988520, hour=9
            )
            for day in (16, 17, 18)
        ]
        self.assertEqual(
            self._get(department).data["usersByPin"]["6301"]["datesByDate"]["2026-03-16"]["marks"][
                0
            ]["meta"],
            None,
        )
        LessonAttendanceCaptureMeta.objects.create(
            attendance=lessons[0],
            **_capture_fields({"client": {"webdriver": True}, "server": {"ip": "1.1.1.1"}}),
        )

        mark = self._get(department).data["usersByPin"]["6301"]["datesByDate"]["2026-03-16"][
            "marks"
        ][0]

        self.assertEqual(mark["meta"]["signals"], ["automation"])
        self.assertEqual(mark["meta"]["sendIp"], "1.1.1.1")

    def test_jitter_without_identical_point_is_not_flagged(self):
        department = self._create_department("D-JITTER")
        staff = self._create_staff("6201", department)
        for index in range(10):
            self._create_lesson(
                staff,
                date(2026, 3, 16 + index),
                latitude=43.2700000 + index * 0.0000010,
                longitude=71.9500000 + index * 0.0000010,
                hour=8,
            )

        self.assertEqual(self._get(department).data["usersByPin"], {})

    def test_exact_point_on_three_days_returns_evidence(self):
        department = self._create_department("D-EXACT-REPEAT")
        other_department = self._create_department("D-OTHER")
        ClassLocation.objects.create(
            name="Clinic",
            address="Clinic street 1",
            latitude=43.2712000,
            longitude=71.9512000,
            acceptance_radius_m=100,
        )
        repeater = self._create_staff("3101", department)
        twice = self._create_staff("3102", department)
        accomplice = self._create_staff("3103", other_department)
        lessons = {
            day: self._create_lesson(
                repeater, date(2026, 3, day), latitude=43.2712345, longitude=71.9512345, hour=8
            )
            for day in (20, 23, 25)
        }
        other_point = self._create_lesson(
            repeater, date(2026, 3, 23), latitude=43.2712399, longitude=71.9512399, hour=11
        )
        self._create_lesson(
            repeater, date(2026, 3, 24), latitude=43.2712401, longitude=71.9512401, hour=8
        )
        for day in (20, 23):
            self._create_lesson(
                twice, date(2026, 3, day), latitude=43.2812345, longitude=71.9612345, hour=8
            )
        self._create_lesson(
            twice, date(2026, 3, 25), latitude=43.2812346, longitude=71.9612345, hour=8
        )
        self._create_lesson(
            accomplice, date(2026, 3, 21), latitude=43.2712345, longitude=71.9512345, hour=8
        )

        response = self._get(department)

        users = response.data["usersByPin"]
        self.assertEqual(set(users), {"3101"})
        user = users["3101"]
        self.assertEqual(user["highestSeverity"], "high")
        self.assertEqual((user["activeDays"], user["repeatDays"], user["repeatPct"]), (4, 3, 75.0))
        self.assertEqual(len(user["evidence"]), 1)
        evidence = user["evidence"][0]
        self.assertEqual((evidence["lat"], evidence["lon"]), (43.2712345, 71.9512345))
        self.assertEqual(evidence["dates"], ["2026-03-20", "2026-03-23", "2026-03-25"])
        self.assertEqual(evidence["locationName"], "Clinic")
        self.assertEqual(evidence["locationRadiusM"], 100)
        self.assertTrue(evidence["insideKnownLocation"])
        self.assertLess(evidence["distanceM"], 10)
        self.assertEqual(
            evidence["sharedWith"],
            [{"pin": "3103", "fio": "Surname3103 Name3103", "days": 1}],
        )
        self.assertEqual(sorted(user["datesByDate"]), ["2026-03-20", "2026-03-23", "2026-03-25"])
        day = user["datesByDate"]["2026-03-23"]
        self.assertEqual(day["reason"], ["exact_repeat"])
        self.assertEqual(
            [(mark["id"], mark["repeated"]) for mark in day["marks"]],
            [(lessons[23].id, True), (other_point.id, False)],
        )
        self.assertIn("exact_repeat", response.data["reasonLegend"])
        self.assertEqual(set(response.data["datesByDate"]["2026-03-23"]["usersByPin"]), {"3101"})

    def test_point_rounded_to_six_decimals_is_the_same_point(self):
        department = self._create_department("D-ROUNDED")
        other_department = self._create_department("D-ROUNDED-OTHER")
        full = self._create_staff("3201", department)
        rounded = self._create_staff("3202", department)
        neighbour = self._create_staff("3203", other_department)
        coarse = self._create_staff("3204", other_department)
        for day in (16, 17, 18):
            self._create_lesson(
                full, date(2026, 3, day), latitude=43.2327417, longitude=71.9092366, hour=8
            )
        rounded_lessons = [
            self._create_lesson(
                rounded, date(2026, 3, day), latitude=43.232742, longitude=71.909237, hour=8
            )
            for day in (19, 20, 23)
        ]
        self._create_lesson(
            neighbour, date(2026, 3, 16), latitude=43.2327426, longitude=71.9092366, hour=8
        )
        self._create_lesson(
            coarse, date(2026, 3, 17), latitude=43.23274, longitude=71.90924, hour=8
        )

        users = self._get(department).data["usersByPin"]

        self.assertEqual(set(users), {"3201", "3202"})
        self.assertEqual(
            users["3201"]["evidence"][0]["sharedWith"],
            [{"pin": "3202", "fio": "Surname3202 Name3202", "days": 3}],
        )
        evidence = users["3202"]["evidence"][0]
        self.assertEqual(
            (evidence["lat"], evidence["lon"], evidence["days"]), (43.2327417, 71.9092366, 3)
        )
        self.assertEqual(
            evidence["sharedWith"],
            [{"pin": "3201", "fio": "Surname3201 Name3201", "days": 3}],
        )
        mark = users["3202"]["datesByDate"]["2026-03-19"]["marks"][0]
        self.assertEqual(
            (mark["id"], mark["lat"], mark["repeated"]), (rounded_lessons[0].id, 43.232742, True)
        )

    def test_sequential_chain_flags_students_without_repeat(self):
        department = self._create_department("D-CHAIN")
        people = [self._create_staff(str(3300 + index), department) for index in range(3)]
        day = date(2026, 3, 17)
        lessons = [
            self._create_lesson(
                person,
                day,
                latitude=43.2238235,
                longitude=71.7840958,
                hour=9,
                minute=minute,
                tutor_id=7,
            )
            for person, minute in zip(people, (0, 3, 7))
        ]
        self._create_lesson(
            people[0], date(2026, 3, 18), latitude=43.25, longitude=71.95, hour=9, tutor_id=7
        )
        classmate = self._create_lesson(
            self._create_staff("3303", department),
            day,
            latitude=43.25,
            longitude=71.95,
            hour=11,
            tutor_id=7,
        )
        stranger = self._create_lesson(
            self._create_staff("3304", self._create_department("D-OTHER-GROUP")),
            day,
            latitude=43.26,
            longitude=71.96,
            hour=13,
            tutor_id=7,
        )
        self.assertTrue(rebuild_shared_point_chains(day))

        users = self._get(department).data["usersByPin"]

        self.assertEqual(set(users), {"3300", "3301", "3302"})
        user = users["3300"]
        self.assertEqual(
            (user["highestSeverity"], user["chainDays"], user["repeatDays"], user["evidence"]),
            ("critical", 1, 0, []),
        )
        chain = user["chains"][0]
        self.assertEqual((chain["peopleCount"], chain["severity"]), (3, "critical"))
        self.assertEqual(chain["members"][0]["group"], "Test Group")
        self.assertLessEqual(
            {"locationAddress", "locationLat", "locationLon", "locationRadiusM", "distanceM"},
            set(chain),
        )
        lesson = {mark["attendanceId"]: mark for mark in chain["lessonMarks"]}
        member_marks = [lesson[member["attendanceId"]] for member in chain["members"]]
        self.assertEqual({(m["samePoint"], m["distanceM"]) for m in member_marks}, {(True, 0.0)})
        self.assertIn(classmate.id, lesson)
        self.assertNotIn(stranger.id, lesson)
        self.assertEqual(
            [(m["pin"], m["gapSeconds"], m["isSelf"]) for m in chain["members"]],
            [("3300", None, True), ("3301", 180, False), ("3302", 240, False)],
        )
        day_entry = user["datesByDate"]["2026-03-17"]
        self.assertEqual(day_entry["reason"], ["shared_point_day"])
        self.assertEqual(day_entry["chainIds"], [chain["id"]])
        self.assertEqual(
            [(mark["id"], mark["chained"]) for mark in day_entry["marks"]], [(lessons[0].id, True)]
        )
        self.assertEqual(sorted(user["datesByDate"]), ["2026-03-17"])

    def test_simultaneous_marks_are_stored_but_not_flagged(self):
        department = self._create_department("D-TOGETHER")
        first = self._create_staff("3401", department)
        second = self._create_staff("3402", department)
        day = date(2026, 3, 17)
        self._create_lesson(first, day, latitude=43.2103, longitude=71.9494, hour=9)
        self._create_lesson(second, day, latitude=43.2103, longitude=71.9494, hour=9, second=10)

        rebuild_shared_point_chains(day)

        chain = SharedPointChain.objects.get()
        self.assertFalse(chain.sequential)
        self.assertEqual(chain.min_gap_seconds, 10)
        self.assertTrue(all(mark.simultaneous for mark in chain.marks.all()))
        self.assertEqual(self._get(department).data["usersByPin"], {})

    def test_one_close_pair_does_not_hide_the_rest_of_the_chain(self):
        department = self._create_department("D-MIXED")
        people = [self._create_staff(str(3500 + index), department) for index in range(4)]
        day = date(2026, 3, 17)
        for person, (minute, second) in zip(people, ((0, 0), (0, 5), (4, 0), (9, 0))):
            self._create_lesson(
                person,
                day,
                latitude=43.2238235,
                longitude=71.7840958,
                hour=9,
                minute=minute,
                second=second,
            )

        rebuild_shared_point_chains(day)

        chain = SharedPointChain.objects.get()
        self.assertTrue(chain.sequential)
        self.assertEqual(
            [mark.simultaneous for mark in chain.marks.all()], [True, True, False, False]
        )
        self.assertEqual(set(self._get(department).data["usersByPin"]), {"3502", "3503"})

    def test_marks_within_the_radius_form_one_chain(self):
        department = self._create_department("D-RADIUS")
        first = self._create_staff("3901", department)
        second = self._create_staff("3902", department)
        far = self._create_staff("3903", department)
        day = date(2026, 3, 17)
        self._create_lesson(first, day, hour=9, latitude=43.2103386, longitude=71.9496918)
        self._create_lesson(
            second, day, hour=9, minute=5, latitude=43.2103436, longitude=71.9496968
        )
        self._create_lesson(far, day, hour=9, minute=8, latitude=43.2103686, longitude=71.9496918)

        rebuild_shared_point_chains(day)

        chain = SharedPointChain.objects.get()
        self.assertEqual({mark.staff_id for mark in chain.marks.all()}, {first.id, second.id})
        lesson = {
            mark["pin"]: (mark["samePoint"], mark["nearby"])
            for mark in self._get(department).data["usersByPin"]["3901"]["chains"][0]["lessonMarks"]
        }
        self.assertEqual(
            lesson, {"3901": (True, True), "3902": (False, True), "3903": (False, False)}
        )

        AttendanceSettings.objects.update_or_create(pk=1, defaults={"shared_point_radius_m": 0})
        rebuild_shared_point_chains(day)
        self.assertFalse(SharedPointChain.objects.exists())

    def test_retake_within_a_minute_is_not_a_second_member(self):
        department = self._create_department("D-RETAKE")
        first = self._create_staff("3801", department)
        second = self._create_staff("3802", department)
        day = date(2026, 3, 17)
        point: Dict[str, Any] = {"latitude": 43.2103386, "longitude": 71.9496918}
        kept = self._create_lesson(first, day, hour=9, **point)
        self._create_lesson(first, day, hour=9, second=25, **point)
        self._create_lesson(first, day, hour=9, second=50, **point)
        self._create_lesson(second, day, hour=9, minute=6, **point)
        self._create_lesson(second, day, hour=9, minute=6, second=30, **point)

        rebuild_shared_point_chains(day)

        chain = SharedPointChain.objects.get()
        self.assertEqual((chain.people_count, chain.marks_count), (2, 2))
        marks = list(chain.marks.all())
        self.assertEqual(
            [(mark.attendance_id, mark.gap_seconds) for mark in marks],
            [(kept.id, None), (marks[-1].attendance_id, 360)],
        )

    def test_long_break_starts_a_new_chain(self):
        department = self._create_department("D-BREAK")
        people = [self._create_staff(str(3900 + index), department) for index in range(5)]
        day = date(2026, 3, 17)
        point: Dict[str, Any] = {"latitude": 43.2431221, "longitude": 71.932869}
        for person, (hour, minute) in zip(people, ((9, 0), (9, 5), (11, 0), (11, 4), (13, 0))):
            self._create_lesson(person, day, hour=hour, minute=minute, **point)

        rebuild_shared_point_chains(day)

        self.assertEqual(
            [
                (chain.people_count, chain.span_seconds)
                for chain in SharedPointChain.objects.order_by("signature")
            ],
            [(2, 300), (2, 240)],
        )
        self.assertEqual(
            sorted(
                [mark.staff.pin for mark in chain.marks.select_related("staff")]
                for chain in SharedPointChain.objects.all()
            ),
            [["S3900S", "S3901S"], ["S3902S", "S3903S"]],
        )

    def test_rebuild_splits_by_lesson_merges_rounding_and_is_idempotent(self):
        department = self._create_department("D-REBUILD")
        people = [self._create_staff(str(3600 + index), department) for index in range(3)]
        day = date(2026, 3, 17)
        self._create_lesson(
            people[0], day, latitude=43.2327417, longitude=71.9092366, hour=9, tutor_id=1
        )
        moved = self._create_lesson(
            people[1], day, latitude=43.232742, longitude=71.909237, hour=9, minute=5, tutor_id=1
        )
        self._create_lesson(
            people[2], day, latitude=43.2327417, longitude=71.9092366, hour=9, tutor_id=2
        )

        self.assertTrue(rebuild_shared_point_chains(day))
        chain = SharedPointChain.objects.get()
        self.assertEqual((chain.tutor_id, chain.latitude, chain.people_count), (1, 43.2327417, 2))
        self.assertFalse(rebuild_shared_point_chains(day))

        LessonAttendance.objects.filter(pk=moved.pk).update(latitude=43.3)
        self.assertTrue(rebuild_shared_point_chains(day))
        self.assertFalse(SharedPointChain.objects.exists())

    def test_task_rebuilds_window_and_bumps_epoch(self):
        department = self._create_department("D-TASK")
        first = self._create_staff("3701", department)
        second = self._create_staff("3702", department)
        for person, minute in ((first, 0), (second, 5)):
            self._create_lesson(
                person, date(2026, 3, 17), latitude=43.2, longitude=71.9, hour=9, minute=minute
            )
        Cache.delete(lesson_signals.SUSPICIOUS_LOCATION_PATTERNS_EPOCH_CACHE_KEY)

        self.assertEqual(monitoring_tasks.rebuild_shared_point_chains_task(day="2026-03-17"), 1)
        self.assertIsNotNone(Cache.get(lesson_signals.SUSPICIOUS_LOCATION_PATTERNS_EPOCH_CACHE_KEY))
        self.assertEqual(monitoring_tasks.rebuild_shared_point_chains_task(day="2026-03-17"), 0)
        window = monitoring_tasks.shared_point_rebuild_days(date(2026, 12, 3))
        self.assertEqual(
            (window[0], window[-1], len(window)), (date(2026, 11, 23), date(2026, 12, 3), 11)
        )

    def test_exact_point_on_most_days_is_critical(self):
        department = self._create_department("D-CRITICAL")
        staff = self._create_staff("3401", department)
        for day in (16, 17, 18, 19, 20):
            self._create_lesson(
                staff, date(2026, 3, day), latitude=43.2439606, longitude=71.918002, hour=8
            )
        self._create_lesson(
            staff, date(2026, 3, 23), latitude=43.2439999, longitude=71.918111, hour=8
        )

        user = self._get(department).data["usersByPin"]["3401"]

        self.assertEqual(user["highestSeverity"], "critical")
        self.assertEqual((user["repeatDays"], user["activeDays"]), (5, 6))

    def test_days_with_suspicious_photo_stay_in_evidence(self):
        department = self._create_department("D-SUSPICIOUS-PHOTO")
        staff = self._create_staff("3501", department)
        lessons = [
            self._create_lesson(staff, date(2026, 3, day), latitude=43.25, longitude=71.93, hour=8)
            for day in (16, 17, 18)
        ]
        LessonAttendance.objects.filter(pk=lessons[0].pk).update(
            photo_spoof_status=LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS,
            photo_manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_SUSPICIOUS,
        )

        user = self._get(department).data["usersByPin"]["3501"]

        self.assertEqual(user["repeatDays"], 3)

    def test_rows_without_photo_are_not_gps_evidence(self):
        department = self._create_department("D-NO-PHOTO")
        staff = self._create_staff("3201", department)
        for day in (20, 23, 25):
            lesson = self._create_lesson(
                staff, date(2026, 3, day), latitude=43.2712345, longitude=71.9512345, hour=8
            )
            LessonAttendance.objects.filter(pk=lesson.pk).update(staff_image_path="")

        self.assertEqual(self._get(department).data["usersByPin"], {})

    def test_lesson_save_busts_cached_response(self):
        department = self._create_department("D-EPOCH-LESSON")
        staff = self._create_staff("4001", department)
        for day in (16, 17):
            self._create_lesson(staff, date(2026, 3, day), latitude=43.28, longitude=71.96, hour=8)
        self.assertEqual(self._get(department).data["usersByPin"], {})

        with self.captureOnCommitCallbacks(execute=True):
            self._create_lesson(staff, date(2026, 3, 18), latitude=43.28, longitude=71.96, hour=8)

        self.assertEqual(self._get(department).data["summary"]["staffFlagged"], 1)

    def test_class_location_change_busts_cached_response(self):
        department = self._create_department("D-EPOCH-LOCATION")
        ClassLocation.objects.create(
            name="Far Campus", address="Far", latitude=43.2, longitude=71.8, acceptance_radius_m=120
        )
        staff = self._create_staff("5001", department)
        for day in (16, 17, 18):
            self._create_lesson(staff, date(2026, 3, day), latitude=43.29, longitude=71.97, hour=8)
        first = self._get(department).data["usersByPin"]["5001"]
        self.assertFalse(first["evidence"][0]["insideKnownLocation"])

        ClassLocation.objects.create(
            name="Now Known",
            address="Near",
            latitude=43.29,
            longitude=71.97,
            acceptance_radius_m=200,
        )

        refreshed = self._get(department).data["usersByPin"]["5001"]
        self.assertEqual(refreshed["evidence"][0]["locationName"], "Now Known")
        self.assertEqual(refreshed["datesByDate"]["2026-03-16"]["locationName"], "Now Known")


class AttendanceMediaAccessTest(APITestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="media-user", password="12345")
        self.api_key = APIKey.objects.create(key_name="Media key", created_by=self.user)
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        photo_dir = Path(self.root.name) / "S1S" / "2026-03-20"
        photo_dir.mkdir(parents=True)
        self.photo = photo_dir / "S1S_1.jpg"
        self.photo.write_bytes(b"jpeg-bytes")
        department = ChildDepartment.objects.create(id="D-MEDIA", name="Media")
        staff = Staff.objects.create(pin="S1S", name="N", surname="S", department=department)
        first_in = timezone.make_aware(datetime(2026, 3, 20, 8, 0))
        self.lesson = LessonAttendance.objects.create(
            staff=staff,
            subject_name="Math",
            tutor_id=1,
            tutor="Tutor",
            first_in=first_in,
            last_out=first_in + timedelta(hours=1),
            latitude=43.27,
            longitude=71.95,
            date_at=date(2026, 3, 20),
            staff_image_path=str(self.photo),
        )
        self.media_url = reverse("attendance-media", args=["S1S/2026-03-20/S1S_1.jpg"])
        self.photo_url = reverse("lesson_attendance_photo", args=[self.lesson.pk])
        settings_override = self.settings(
            ATTENDANCE_ROOT=self.root.name, ATTENDANCE_MEDIA_ACCEL_PREFIX=""
        )
        settings_override.enable()
        self.addCleanup(settings_override.disable)

    def _body(self, response):
        content = b"".join(response.streaming_content)
        response.close()
        return content

    def test_anonymous_request_is_rejected(self):
        self.assertIn(self.client.get(self.media_url).status_code, (401, 403))
        self.assertIn(self.client.get(self.photo_url).status_code, (401, 403))

    def test_capture_meta_endpoint(self):
        url = reverse("lesson_attendance_capture_meta", args=[self.lesson.pk])
        self.assertIn(self.client.get(url).status_code, (401, 403))

        self.client.credentials(HTTP_X_API_KEY=self.api_key.key)
        empty = self.client.get(url)
        self.assertEqual(empty.status_code, 200)
        self.assertIsNone(empty.data["meta"])
        self.assertIn("virtual_camera", empty.data["signalLegend"])
        self.assertEqual(empty.data["signalLevels"]["virtual_camera"], "high")

        LessonAttendanceCaptureMeta.objects.create(
            attendance=self.lesson,
            **_capture_fields({"client": {"camera_label": "OBS Virtual Camera"}}),
        )
        filled = self.client.get(url)
        self.assertEqual(filled.data["meta"]["signals"], ["virtual_camera"])
        self.assertEqual(filled.data["meta"]["cameraLabel"], "OBS Virtual Camera")
        self.assertEqual(filled.data["data"], {"client": {"camera_label": "OBS Virtual Camera"}})

        LessonAttendanceCaptureMeta.objects.filter(attendance=self.lesson).update(
            data={"analysis": {"width": 337, "height": 600}}
        )
        self.assertIsNone(self.client.get(url).data["meta"])

        missing = reverse("lesson_attendance_capture_meta", args=[self.lesson.pk + 999])
        self.assertEqual(self.client.get(missing).status_code, 404)

    def test_api_key_reads_media_and_lesson_photo(self):
        self.client.credentials(HTTP_X_API_KEY=self.api_key.key)

        media = self.client.get(self.media_url)
        photo = self.client.get(self.photo_url)

        self.assertEqual(media.status_code, status.HTTP_200_OK)
        self.assertEqual(media["Content-Type"], "image/jpeg")
        self.assertEqual(media["Cache-Control"], "private, max-age=300")
        self.assertEqual(self._body(media), b"jpeg-bytes")
        self.assertEqual(photo.status_code, status.HTTP_200_OK)
        self.assertEqual(self._body(photo), b"jpeg-bytes")

    def test_bearer_jwt_reads_media(self):
        token = AccessToken.for_user(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        response = self.client.get(self.media_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._body(response), b"jpeg-bytes")

    def test_access_token_cookie_reads_media_for_img_tags(self):
        self.client.cookies["access_token"] = str(AccessToken.for_user(self.user))

        response = self.client.get(self.media_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._body(response), b"jpeg-bytes")

    def test_broken_cookie_is_rejected(self):
        self.client.cookies["access_token"] = "not-a-jwt"

        self.assertIn(self.client.get(self.media_url).status_code, (401, 403))

    def test_missing_photo_returns_404(self):
        self.client.credentials(HTTP_X_API_KEY=self.api_key.key)

        response = self.client.get(reverse("attendance-media", args=["S1S/missing.jpg"]))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_path_outside_root_is_not_served(self):
        self.client.credentials(HTTP_X_API_KEY=self.api_key.key)

        response = self.client.get(reverse("attendance-media", args=["../outside.jpg"]))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_accel_prefix_hands_file_to_nginx(self):
        self.client.credentials(HTTP_X_API_KEY=self.api_key.key)

        with self.settings(ATTENDANCE_MEDIA_ACCEL_PREFIX="/_protected_attendance_media/"):
            response = self.client.get(self.media_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response["X-Accel-Redirect"],
            "/_protected_attendance_media/S1S/2026-03-20/S1S_1.jpg",
        )
        self.assertEqual(response.content, b"")


@patch.dict(vars(conf), ATTENDANCE_AMBIGUOUS_EXIT_GRACE_MINUTES=45)
class AttendanceFetcherExitResolutionTest(TestCase):
    def setUp(self):
        roles: Dict[str, str] = dict.fromkeys(
            ("DEV-GATE-10", "DEV-GATE-02", "DEV-GATE-03"), "entry"
        )
        roles.update(dict.fromkeys(("DEV-GATE-01", "DEV-EXIT-02"), "exit"))
        roles.update({"DEV-EXIT-AMB": "bridge_exit", "DEV-REENTRY-01": "bridge_entry"})
        SkudDevice.objects.bulk_create(SkudDevice(serial=sn, role=r) for sn, r in roles.items())

    def _event(self, hh: int, mm: int, dev_sn: str, area: str) -> Dict[str, str]:
        return {
            "eventTime": f"2026-03-01T{hh:02d}:{mm:02d}:00",
            "devSn": dev_sn,
            "areaName": area,
        }

    def _item(self, day: DayResult, dev_sn: str) -> Dict[str, str]:
        item = next((i for i in day.area_sequence or [] if i.get("devSn") == dev_sn), None)
        if item is None:
            self.fail(f"{dev_sn} not in area_sequence")
        return item

    @staticmethod
    def _hhmm(value) -> Optional[str]:
        return value.strftime("%H:%M") if value else None

    def test_qjt_with_reentry_in_10_minutes_is_bridge_transfer(self):
        day = compute_day(
            [
                self._event(9, 0, "DEV-GATE-10", "Главный вход"),
                self._event(12, 0, "DEV-EXIT-AMB", "Переход в пристройку"),
                self._event(12, 10, "DEV-REENTRY-01", "Мост из пристройки"),
            ]
        )
        qjt = self._item(day, "DEV-EXIT-AMB")
        self.assertEqual(qjt.get("exit_resolution"), "bridge_transfer")
        self.assertEqual(qjt.get("exit_candidate"), "1")
        self.assertNotIn("is_exit", qjt)
        self.assertEqual(
            day.stats,
            {
                "ambiguous_exit_candidates": 1,
                "ambiguous_resolved_as_exit": 0,
                "ambiguous_resolved_as_transfer": 1,
            },
        )

    def test_qjt_without_reentry_in_45_minutes_is_exit(self):
        day = compute_day(
            [
                self._event(9, 0, "DEV-GATE-10", "Главный вход"),
                self._event(12, 0, "DEV-EXIT-AMB", "Переход в пристройку"),
            ]
        )
        self.assertEqual(self._item(day, "DEV-EXIT-AMB").get("is_exit"), "1")
        self.assertEqual(day.variants["all"]["effective_work_seconds"], 3 * 3600)
        self.assertEqual(len(day.variants["all"]["effective_work_intervals"]), 1)
        self.assertEqual(day.stats["ambiguous_resolved_as_exit"], 1)

    def test_qjt_with_reentry_after_50_minutes_is_exit(self):
        day = compute_day(
            [
                self._event(9, 0, "DEV-GATE-10", "Главный вход"),
                self._event(12, 0, "DEV-EXIT-AMB", "Переход в пристройку"),
                self._event(12, 50, "DEV-REENTRY-01", "Мост из пристройки"),
            ]
        )
        self.assertEqual(self._item(day, "DEV-EXIT-AMB").get("is_exit"), "1")
        self.assertEqual(day.stats["ambiguous_resolved_as_transfer"], 0)

    def test_regular_exit_device_still_works_as_exit(self):
        day = compute_day(
            [
                self._event(9, 0, "DEV-GATE-10", "Главный вход"),
                self._event(18, 0, "DEV-EXIT-02", "Выход турникет"),
            ]
        )
        item = self._item(day, "DEV-EXIT-02")
        self.assertEqual(item.get("is_exit"), "1")
        self.assertEqual(item.get("exit_candidate"), "1")

    def test_first_event_on_exit_device_is_not_exit(self):
        day = compute_day([self._event(9, 0, "DEV-EXIT-AMB", "Переход в пристройку")])
        item = self._item(day, "DEV-EXIT-AMB")
        self.assertNotIn("is_exit", item)
        self.assertNotIn("exit_candidate", item)
        self.assertEqual(day.stats["ambiguous_exit_candidates"], 0)

    def test_mixed_intervals_total_seconds_is_merged_correctly(self):
        day = compute_day(
            [
                self._event(9, 0, "DEV-GATE-10", "Главный вход"),
                self._event(12, 0, "DEV-EXIT-AMB", "Переход в пристройку"),
                self._event(12, 10, "DEV-REENTRY-01", "Мост из пристройки"),
                self._event(13, 0, "DEV-EXIT-02", "Выход турникет"),
                self._event(14, 0, "DEV-GATE-03", "Главный вход"),
                self._event(18, 0, "DEV-EXIT-AMB", "Переход в пристройку"),
            ]
        )
        self.assertEqual(day.variants["all"]["effective_work_seconds"], 8 * 3600)
        self.assertEqual(len(day.variants["all"]["effective_work_intervals"]), 2)

    def test_qjt_followed_by_hard_exit_is_bridge_transfer_and_last_out(self):
        day = compute_day(
            [
                self._event(7, 5, "DEV-GATE-10", "БОКОВОЙ ВХОД"),
                self._event(15, 42, "CJKT220360027", "лифт4"),
                self._event(15, 43, "DEV-EXIT-AMB", "ЦОС"),
                self._event(17, 7, "DEV-GATE-01", "БОКОВОЙ ВХОД"),
            ]
        )
        for mode in ("all", "turnstile"):
            report = day.variants[mode]
            self.assertEqual(self._hhmm(report["first_in"]), "07:05", mode)
            self.assertEqual(self._hhmm(report["last_out"]), "17:07", mode)
            self.assertEqual(report["effective_work_seconds"], 10 * 3600 + 2 * 60, mode)
        self.assertEqual(self._item(day, "DEV-EXIT-AMB").get("exit_resolution"), "bridge_transfer")

    def test_exit_after_closed_interval_still_moves_last_out(self):
        day = compute_day(
            [
                self._event(9, 0, "DEV-GATE-10", "Главный вход"),
                self._event(13, 0, "DEV-EXIT-02", "Выход турникет"),
                self._event(13, 5, "DEV-EXIT-02", "Выход турникет"),
            ]
        )
        self.assertEqual(self._hhmm(day.variants["all"]["last_out"]), "13:05")
        self.assertEqual(day.variants["all"]["effective_work_seconds"], 4 * 3600)

    def test_turnstile_mode_ignores_lift_and_cos_at_day_edges(self):
        day = compute_day(
            [
                self._event(8, 30, "CJKT220360027", "лифт4"),
                self._event(9, 0, "DEV-GATE-02", "БОКОВОЙ ВХОД"),
                self._event(18, 0, "DEV-GATE-01", "БОКОВОЙ ВХОД"),
                self._event(19, 30, "CJKT220360027", "лифт4"),
            ]
        )
        self.assertEqual(self._hhmm(day.variants["all"]["first_in"]), "08:30")
        self.assertEqual(self._hhmm(day.variants["all"]["last_out"]), "19:30")
        turnstile = day.variants["turnstile"]
        self.assertEqual(self._hhmm(turnstile["first_in"]), "09:00")
        self.assertEqual(self._hhmm(turnstile["last_out"]), "18:00")
        self.assertEqual(turnstile["effective_work_seconds"], 9 * 3600)
        self.assertEqual(turnstile["area_name_out"], "БОКОВОЙ ВХОД")
        self.assertEqual(len(day.area_sequence or []), 4)

    def test_turnstile_mode_without_turnstile_is_absent(self):
        day = compute_day(
            [
                self._event(9, 0, "DEV-REENTRY-01", "ЦОС"),
                self._event(18, 0, "CJKT220360027", "лифт4"),
            ]
        )
        self.assertIsNotNone(day.variants["all"]["first_in"])
        turnstile = day.variants["turnstile"]
        self.assertIsNone(turnstile["first_in"])
        self.assertIsNone(turnstile["last_out"])
        self.assertIsNone(turnstile["effective_work_seconds"])

    def test_repeat_tap_on_same_turnstile_is_not_an_exit(self):
        day = compute_day(
            [
                self._event(7, 5, "DEV-GATE-01", "БОКОВОЙ ВХОД"),
                self._event(7, 6, "DEV-GATE-01", "БОКОВОЙ ВХОД"),
                self._event(9, 31, "CJKT214260032", "лифт2"),
                self._event(18, 15, "DEV-GATE-01", "БОКОВОЙ ВХОД"),
            ]
        )
        turnstile = day.variants["turnstile"]
        self.assertEqual(self._hhmm(turnstile["first_in"]), "07:05")
        self.assertEqual(self._hhmm(turnstile["last_out"]), "18:15")
        self.assertEqual(turnstile["effective_work_seconds"], 11 * 3600 + 10 * 60)
        self.assertEqual(len(day.area_sequence or []), 4)
        self.assertNotIn("is_exit", (day.area_sequence or [])[1])

    def test_repeat_exit_tap_keeps_exit_flag_in_history(self):
        day = compute_day(
            [
                self._event(9, 0, "DEV-GATE-02", "БОКОВОЙ ВХОД"),
                self._event(18, 15, "DEV-GATE-01", "БОКОВОЙ ВХОД"),
                self._event(18, 15, "DEV-GATE-01", "БОКОВОЙ ВХОД"),
            ]
        )
        self.assertEqual([i.get("is_exit") for i in day.area_sequence or []], [None, "1", "1"])

    def test_single_turnstile_exit_is_departure_only(self):
        day = compute_day(
            [
                self._event(9, 52, "DEV-REENTRY-01", "ЦОС"),
                self._event(16, 51, "DEV-GATE-01", "БОКОВОЙ ВХОД"),
            ]
        )
        turnstile = day.variants["turnstile"]
        self.assertIsNone(turnstile["first_in"])
        self.assertEqual(self._hhmm(turnstile["last_out"]), "16:51")
        self.assertIsNone(turnstile["effective_work_seconds"])

    def test_single_turnstile_entry_is_arrival_only(self):
        day = compute_day(
            [
                self._event(9, 0, "DEV-GATE-02", "БОКОВОЙ ВХОД"),
                self._event(18, 0, "DEV-EXIT-AMB", "ЦОС"),
            ]
        )
        turnstile = day.variants["turnstile"]
        self.assertEqual(self._hhmm(turnstile["first_in"]), "09:00")
        self.assertIsNone(turnstile["last_out"])

    def test_unparseable_events_are_counted_and_skipped(self):
        day = compute_day([{"eventTime": "bad"}, self._event(9, 0, "DEV-GATE-10", "Вход")])
        self.assertEqual(day.parse_errors, 1)
        self.assertEqual(self._hhmm(day.variants["all"]["first_in"]), "09:00")


_FIXTURE_PHOTO = Path(__file__).resolve().parent / "fixtures" / "test_photo.jpg"
_MINIMAL_JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t\x08\n\x0c"
    b"\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a\x1f\x1e\x1d\x1a\x1c"
    b"\x1c \x24.' \",#\x1c\x1c(7),0144\x1f';=82<.32"
    b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00\xff\xc4\x00\x1f\x00"
    b"\x00\x01\x05\x01\x01\x01\x01\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b\xff\xda\x00\x08\x01\x01\x00\x00?"
    b"\x00{\x1f+\x0f\xf0\xff\xd9"
)


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    CELERY_TASK_STORE_EAGER_RESULT=True,
    DEBUG=True,
    MEDIA_ROOT=tempfile.gettempdir(),
)
class LessonAttendanceCreateThenPutPhotoTest(APITestCase):
    """
    Интеграционный сценарий "POST создать -> GET task_status -> PUT добавить фото".
    Для теста берём существующие данные БД:
    - первый активный staff-пользователь;
    - первый активный APIKey;
    - Staff с pin=T9001T и его фото.
    Запуск одного теста: ...LessonAttendanceCreateThenPutPhotoTest.test_create_then_put_photo_base64
    или ...LessonAttendanceCreateThenPutPhotoTest.test_create_then_put_photo_file
    """

    LAT = 43.26498756460276
    LON = 71.93992733955383

    def setUp(self):
        self.user = User.objects.filter(is_staff=True, is_active=True).order_by("id").first()
        if self.user is None:
            self.user = User.objects.create_user(
                username="lesson-photo-admin",
                password="test-pass-123",
            )
            self.user.is_staff = True
            self.user.is_active = True
            self.user.save(update_fields=["is_staff", "is_active"])
        self.api_key = (
            APIKey.objects.filter(is_active=True, created_by=self.user).order_by("id").first()
            or APIKey.objects.filter(is_active=True).order_by("id").first()
        )
        if self.api_key is None:
            self.api_key = APIKey.objects.create(
                key_name="Lesson Photo Test Key",
                created_by=self.user,
            )
        staff = Staff.objects.filter(pin__iexact="T9001T").first()
        if staff is None:
            staff = Staff.objects.create(
                pin="T9001T",
                name="Matrix",
                surname="Student",
            )
        self.staff = staff
        if self.staff.avatar:
            with self.staff.avatar.open("rb") as f:
                self._photo_bytes = f.read()
        elif _FIXTURE_PHOTO.exists():
            self._photo_bytes = _FIXTURE_PHOTO.read_bytes()
        else:
            self._photo_bytes = _MINIMAL_JPEG
        self.assertTrue(self._photo_bytes, "Не удалось прочитать фото для теста")
        self.client.credentials(HTTP_X_API_KEY=self.api_key.key)

    def _post_attendance_get_lesson_id(self):
        first_in = timezone.now().isoformat()
        payload = {
            "attendance_data": [
                {
                    "staff_pin": self.staff.pin,
                    "subject_name": "Matrix 101: Красная таблетка",
                    "tutor_id": 101,
                    "tutor": "Морфеус",
                    "first_in": first_in,
                    "latitude": self.LAT,
                    "longitude": self.LON,
                }
            ]
        }
        url = reverse("create_lesson_attendance_json")
        without_photo = self.client.post(url, payload, format="json")
        self.assertEqual(without_photo.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(without_photo.data["missing"], ["image"])
        payload["image"] = base64.b64encode(self._photo_bytes).decode("ascii")
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        task_id = response.data["task_id"]
        task_status_url = reverse("check_lesson_task_status", kwargs={"task_id": task_id})
        for _ in range(10):
            response = self.client.get(task_status_url)
            if (
                response.status_code == status.HTTP_200_OK
                and response.data.get("status") == "Success"
            ):
                break
            if response.status_code == status.HTTP_202_ACCEPTED:
                time.sleep(0.2)
                continue
            self.fail(
                f"Неожиданный ответ check_lesson_task_status: "
                f"{response.status_code} {response.data}"
            )
        else:
            if getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
                lesson = (
                    LessonAttendance.objects.filter(
                        staff=self.staff,
                        subject_name="Matrix 101: Красная таблетка",
                    )
                    .order_by("-id")
                    .first()
                )
                assert lesson is not None
                return lesson.id
            self.fail(f"task_id={task_id} не перешёл в Success за отведённое время")

        lesson_ids = response.data.get("lesson_ids") or []
        self.assertGreaterEqual(len(lesson_ids), 1, response.data)
        self.assertIn("id", lesson_ids[0], response.data)
        return lesson_ids[0]["id"]

    def test_create_then_put_photo_base64(self):
        lesson_id = self._post_attendance_get_lesson_id()
        image_b64 = base64.b64encode(self._photo_bytes).decode("ascii")
        payload: Any = {"image": image_b64}
        response = self.client.put(
            reverse("update_lesson_attendance", kwargs={"id": lesson_id}),
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data.get("lesson_id"), lesson_id)
        record = LessonAttendance.objects.get(id=lesson_id)
        self.assertTrue(bool(record.staff_image_path))

    def test_create_then_put_photo_file(self):
        lesson_id = self._post_attendance_get_lesson_id()
        photo_file = SimpleUploadedFile(
            "photo.jpg",
            self._photo_bytes,
            content_type="image/jpeg",
        )
        payload_multipart: Any = {"image": photo_file}
        response = self.client.put(
            reverse("update_lesson_attendance", kwargs={"id": lesson_id}),
            payload_multipart,
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data.get("lesson_id"), lesson_id)
        record = LessonAttendance.objects.get(id=lesson_id)
        self.assertTrue(bool(record.staff_image_path))


class TestablePhotoConsumer(PhotoConsumer):
    async def send_batched_events_for_test(self, *, message_type, events):
        await self._send_batched_events(message_type=message_type, events=events)

    def set_update_buffer_for_test(self, buffer_payload):
        self._photo_update_buffer = buffer_payload

    def get_update_buffer_keys_for_test(self):
        return sorted(getattr(self, "_photo_update_buffer", {}).keys())

    def queue_photo_event_for_test(self, event):
        self._queue_photo_event(event)

    def set_risk_only_for_test(self, enabled: bool):
        self._risk_only = enabled

    async def flush_photo_updates_for_test(self):
        await self._flush_photo_updates()

    async def send_initial_snapshot_for_test(self):
        await self._send_initial_snapshot()


class PhotoConsumerProtocolTest(TestCase):
    @patch("monitoring_app.consumers.cache")
    @patch("monitoring_app.tasks.release_lesson_attendance_pad_lock")
    @patch("monitoring_app.tasks.acquire_lesson_attendance_pad_lock", return_value=True)
    @patch("monitoring_app.photo_pad.check_photo")
    def test_ws_pad_scan_broadcasts_from_worker_thread(
        self, mock_check_photo, _acquire, _release, mock_cache
    ):
        """Scan result is broadcast inside the sync scan, so a cancelled task can't drop it."""
        lesson_date = timezone.localdate()
        record = Mock(
            id=77,
            date_at=lesson_date,
            staff_image_path="/tmp/ws77.jpg",
            photo_manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_NONE,
            photo_spoof_status=LessonAttendance.PHOTO_SPOOF_STATUS_PENDING,
            photo_spoof_checked_at=None,
        )
        mock_check_photo.return_value.to_update_kwargs.return_value = {
            "photo_spoof_status": "clean"
        }
        consumer = TestablePhotoConsumer()
        consumer.channel_layer = Mock(group_send=AsyncMock())
        with patch.object(LessonAttendance, "objects") as mock_objects:
            mock_objects.filter.return_value.only.return_value = [record]
            mock_objects.filter.return_value.update.return_value = 1
            changed = consumer._scan_and_update_attendance_ids([77])

        self.assertEqual(changed, [77])
        mock_cache.delete_many.assert_called_once_with([f"photos_for_{lesson_date}"])
        group, payload = consumer.channel_layer.group_send.await_args.args
        self.assertEqual(group, f"photos_{lesson_date.isoformat()}")
        self.assertEqual(payload["attendance_ids"], [77])
        self.assertEqual(payload["stateCode"], STATE_UPDATED_META)

    def test_broadcast_group_name_matches_consumer_group(self):
        """Server broadcasts must reach the group the consumer joined (f"photos_{date}")."""
        from monitoring_app.photo_ws_broadcast import sanitize_photo_group_name

        day = timezone.localdate()
        self.assertEqual(sanitize_photo_group_name(f"photos_{day.isoformat()}"), f"photos_{day}")

    def test_flush_upsert_uses_fetch_time_as_version(self):
        """A row re-read from DB must outrank an older-stamped snapshot on the client."""
        consumer = TestablePhotoConsumer()
        consumer.send_json = AsyncMock()
        consumer.date = timezone.localdate()
        consumer.get_photo_data_bulk = AsyncMock(
            return_value=[{"id": 5, "hasPhoto": True, "photoSpoofStatus": "clean"}]
        )
        consumer._queue_pad_scan_ids = Mock()
        consumer.set_update_buffer_for_test(
            {
                5: {
                    "id": 5,
                    "op": "updated",
                    "stateCode": STATE_UPDATED_META,
                    "versionTs": "2000-01-01T00:00:00+00:00",
                }
            }
        )
        asyncio.run(consumer.flush_photo_updates_for_test())
        sent = consumer.send_json.await_args_list[-1].args[0]
        self.assertNotEqual(sent["events"][0]["versionTs"], "2000-01-01T00:00:00+00:00")

    def test_batched_events_are_chunked_and_versioned(self):
        consumer = TestablePhotoConsumer()
        consumer.send_json = AsyncMock()
        events = [
            {
                "id": idx + 1,
                "hasPhoto": False,
                "staffPin": f"T{idx + 1:04d}",
                "staffFullName": f"User {idx + 1}",
                "department": "Dept",
                "photoUrl": "",
                "attendanceTime": timezone.now().isoformat(),
                "tutorInfo": "Morpheus (TutorID: 101)",
                "op": "updated",
                "stateCode": "UPDATED_META",
                "versionTs": timezone.now().isoformat(),
            }
            for idx in range(401)
        ]

        async_to_sync(consumer.send_batched_events_for_test)(
            message_type="photos_updated",
            events=events,
        )

        self.assertEqual(consumer.send_json.await_count, 3)
        payloads = [call.args[0] for call in consumer.send_json.await_args_list]
        batch_ids = {payload["batchId"] for payload in payloads}
        self.assertEqual(len(batch_ids), 1)
        self.assertEqual([payload["chunkIndex"] for payload in payloads], [1, 2, 3])
        self.assertTrue(all(payload["totalChunks"] == 3 for payload in payloads))
        self.assertTrue(all(payload["protocol"] == PHOTO_WS_PROTOCOL for payload in payloads))
        self.assertTrue(all(payload["date"] == consumer.date.isoformat() for payload in payloads))

    def test_deleted_event_is_sent_without_photo_payload(self):
        consumer = TestablePhotoConsumer()
        consumer.send_json = AsyncMock()
        consumer.get_photo_data_bulk = AsyncMock(return_value=[])
        consumer.set_update_buffer_for_test(
            {
                42: {
                    "id": 42,
                    "op": "deleted",
                    "stateCode": STATE_DELETED,
                    "versionTs": timezone.now().isoformat(),
                }
            }
        )

        async_to_sync(consumer.flush_photo_updates_for_test)()

        self.assertEqual(consumer.send_json.await_count, 1)
        payload = consumer.send_json.await_args_list[0].args[0]
        self.assertEqual(payload["type"], "photos_updated")
        self.assertEqual(payload["events"][0]["id"], 42)
        self.assertEqual(payload["events"][0]["stateCode"], STATE_DELETED)
        self.assertEqual(payload["events"][0]["op"], "deleted")
        self.assertEqual(payload["photos"], [])

    def test_queue_photo_event_supports_attendance_ids_bulk(self):
        consumer = TestablePhotoConsumer()
        event = {
            "attendance_ids": [11, "12", 12, "bad", 13],
            "op": "updated",
            "stateCode": "UPDATED_META",
            "versionTs": timezone.now().isoformat(),
        }

        async def _run():
            consumer.queue_photo_event_for_test(event)
            await asyncio.sleep(0)

        async_to_sync(_run)()

        self.assertEqual(consumer.get_update_buffer_keys_for_test(), [11, 12, 13])

    def test_risk_only_snapshot_keeps_manual_suspicious_not_actionable(self):
        consumer = TestablePhotoConsumer()
        consumer.set_risk_only_for_test(True)
        consumer.send_json = AsyncMock()
        consumer.get_photos_for_date = AsyncMock(
            return_value=[
                {
                    "id": 101,
                    "hasPhoto": True,
                    "staffPin": "S0101S",
                    "staffFullName": "Risk Manual",
                    "department": "Dept",
                    "photoUrl": "/media/a.jpg",
                    "attendanceTime": timezone.now().isoformat(),
                    "tutorInfo": "",
                    "photoSpoofStatus": "suspicious",
                    "photoManualVerdict": "suspicious",
                    "photoCanSetManualVerdict": False,
                },
                {
                    "id": 102,
                    "hasPhoto": True,
                    "staffPin": "S0102S",
                    "staffFullName": "Clean",
                    "department": "Dept",
                    "photoUrl": "/media/b.jpg",
                    "attendanceTime": timezone.now().isoformat(),
                    "tutorInfo": "",
                    "photoSpoofStatus": "clean",
                    "photoManualVerdict": "none",
                    "photoCanSetManualVerdict": False,
                },
            ]
        )

        async_to_sync(consumer.send_initial_snapshot_for_test)()

        self.assertEqual(consumer.send_json.await_count, 1)
        payload = consumer.send_json.await_args_list[0].args[0]
        events = payload["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["id"], 101)

    def test_risk_only_updates_keep_manual_suspicious_not_actionable(self):
        consumer = TestablePhotoConsumer()
        consumer.set_risk_only_for_test(True)
        consumer.send_json = AsyncMock()
        consumer.get_photo_data_bulk = AsyncMock(
            return_value=[
                {
                    "id": 201,
                    "hasPhoto": True,
                    "staffPin": "S0201S",
                    "staffFullName": "Risk Manual",
                    "department": "Dept",
                    "photoUrl": "/media/c.jpg",
                    "attendanceTime": timezone.now().isoformat(),
                    "tutorInfo": "",
                    "photoSpoofStatus": "suspicious",
                    "photoManualVerdict": "suspicious",
                    "photoCanSetManualVerdict": False,
                }
            ]
        )
        consumer.set_update_buffer_for_test(
            {
                201: {
                    "id": 201,
                    "op": "updated",
                    "stateCode": STATE_UPDATED_META,
                    "versionTs": timezone.now().isoformat(),
                }
            }
        )

        async_to_sync(consumer.flush_photo_updates_for_test)()

        self.assertEqual(consumer.send_json.await_count, 1)
        payload = consumer.send_json.await_args_list[0].args[0]
        self.assertEqual(payload["type"], "photos_updated")
        self.assertEqual(len(payload["events"]), 1)
        self.assertEqual(payload["events"][0]["id"], 201)


class LessonAttendancePhotoVerdictActionabilityTest(SimpleTestCase):
    def test_auto_clean_photo_stays_manually_actionable(self):
        record = LessonAttendance(
            staff_image_path="/tmp/clean.jpg",
            photo_spoof_status=LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
            photo_manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_NONE,
        )

        self.assertTrue(record.photo_can_set_manual_verdict)

    def test_auto_suspicious_photo_stays_manually_actionable(self):
        record = LessonAttendance(
            staff_image_path="/tmp/suspicious.jpg",
            photo_spoof_status=LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS,
            photo_manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_NONE,
        )

        self.assertTrue(record.photo_can_set_manual_verdict)

    def test_manual_verdict_stays_actionable_for_correction(self):
        with_manual = LessonAttendance(
            staff_image_path="/tmp/review.jpg",
            photo_spoof_status=LessonAttendance.PHOTO_SPOOF_STATUS_REVIEW,
            photo_manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_CLEAN,
        )
        with_manual_suspicious = LessonAttendance(
            staff_image_path="/tmp/review2.jpg",
            photo_spoof_status=LessonAttendance.PHOTO_SPOOF_STATUS_REVIEW,
            photo_manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_SUSPICIOUS,
        )

        self.assertTrue(with_manual.photo_can_set_manual_verdict)
        self.assertTrue(with_manual_suspicious.photo_can_set_manual_verdict)

    def test_missing_photo_blocks_actionability(self):
        without_photo = LessonAttendance(
            staff_image_path="",
            photo_spoof_status=LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
            photo_manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_NONE,
        )

        self.assertFalse(without_photo.photo_can_set_manual_verdict)


class LessonAttendancePhotoVerdictApiTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="photo-verdict-tester",
            password="secret123",
        )
        self.client.force_authenticate(user=self.user)
        self.staff = Staff.objects.create(
            pin="S4455S",
            name="Photo",
            surname="Verdict",
        )
        event_dt = timezone.make_aware(datetime(2026, 4, 9, 9, 0))
        self.lesson = LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="Math",
            tutor_id=1,
            tutor="Tutor",
            first_in=event_dt,
            last_out=event_dt + timedelta(hours=1),
            latitude=43.2389,
            longitude=71.8897,
            date_at=event_dt.date(),
            staff_image_path="/tmp/photo.jpg",
            photo_spoof_status=LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS,
        )
        self.url = reverse(
            "lesson_attendance_photo_verdict_single",
            kwargs={"attendance_id": self.lesson.id},
        )

    def test_manual_verdict_can_switch_between_suspicious_and_clean(self):
        suspicious_response = self.client.post(
            self.url,
            {"action": "manual_suspicious"},
            format="json",
        )
        self.assertEqual(suspicious_response.status_code, status.HTTP_200_OK)
        self.lesson.refresh_from_db()
        self.assertEqual(
            self.lesson.photo_manual_verdict,
            LessonAttendance.PHOTO_MANUAL_VERDICT_SUSPICIOUS,
        )

        clean_response = self.client.post(
            self.url,
            {"action": "manual_clean"},
            format="json",
        )
        self.assertEqual(clean_response.status_code, status.HTTP_200_OK)
        self.lesson.refresh_from_db()
        self.assertEqual(
            self.lesson.photo_manual_verdict,
            LessonAttendance.PHOTO_MANUAL_VERDICT_CLEAN,
        )

    def test_effective_status_filter_excludes_manual_clean_review_rows(self):
        list_url = reverse("lesson_attendance_photo_verdicts")
        first_in = self.lesson.first_in
        last_out = self.lesson.last_out
        assert first_in is not None
        assert last_out is not None
        review_manual_clean = LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="Physics",
            tutor_id=2,
            tutor="Tutor 2",
            first_in=first_in + timedelta(hours=2),
            last_out=last_out + timedelta(hours=2),
            latitude=43.2389,
            longitude=71.8897,
            date_at=self.lesson.date_at,
            staff_image_path="/tmp/photo-review-clean.jpg",
            photo_spoof_status=LessonAttendance.PHOTO_SPOOF_STATUS_REVIEW,
            photo_manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_CLEAN,
        )
        review_unresolved = LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="Chemistry",
            tutor_id=3,
            tutor="Tutor 3",
            first_in=first_in + timedelta(hours=4),
            last_out=last_out + timedelta(hours=4),
            latitude=43.2389,
            longitude=71.8897,
            date_at=self.lesson.date_at,
            staff_image_path="/tmp/photo-review-open.jpg",
            photo_spoof_status=LessonAttendance.PHOTO_SPOOF_STATUS_REVIEW,
        )
        suspicious_manual = LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="Biology",
            tutor_id=4,
            tutor="Tutor 4",
            first_in=first_in + timedelta(hours=6),
            last_out=last_out + timedelta(hours=6),
            latitude=43.2389,
            longitude=71.8897,
            date_at=self.lesson.date_at,
            staff_image_path="/tmp/photo-review-manual-suspicious.jpg",
            photo_spoof_status=LessonAttendance.PHOTO_SPOOF_STATUS_REVIEW,
            photo_manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_SUSPICIOUS,
        )

        review_response = self.client.get(
            list_url,
            {
                "date": self.lesson.date_at.isoformat(),
                "photo_effective_status": LessonAttendance.PHOTO_SPOOF_STATUS_REVIEW,
            },
        )
        self.assertEqual(review_response.status_code, status.HTTP_200_OK)
        review_ids = {item["id"] for item in review_response.data["results"]}
        self.assertIn(review_unresolved.id, review_ids)
        self.assertNotIn(review_manual_clean.id, review_ids)
        self.assertNotIn(suspicious_manual.id, review_ids)

        suspicious_response = self.client.get(
            list_url,
            {
                "date": self.lesson.date_at.isoformat(),
                "photo_effective_status": LessonAttendance.PHOTO_SPOOF_STATUS_SUSPICIOUS,
            },
        )
        self.assertEqual(suspicious_response.status_code, status.HTTP_200_OK)
        suspicious_ids = {item["id"] for item in suspicious_response.data["results"]}
        self.assertIn(self.lesson.id, suspicious_ids)
        self.assertIn(suspicious_manual.id, suspicious_ids)
        self.assertNotIn(review_manual_clean.id, suspicious_ids)


class LessonAttendancePhotoPadHourlyTaskTest(TestCase):
    def setUp(self):
        self.staff = Staff.objects.create(
            pin="S4400S",
            name="Hourly",
            surname="Pad",
            department=None,
        )
        self.now = timezone.now()
        self.isfile_patcher = patch("monitoring_app.tasks.os.path.isfile", return_value=True)
        self.isfile_patcher.start()
        self.addCleanup(self.isfile_patcher.stop)

    def _create_lesson(
        self,
        *,
        image_path: str,
        auto_status: str = LessonAttendance.PHOTO_SPOOF_STATUS_PENDING,
        manual_verdict: str = LessonAttendance.PHOTO_MANUAL_VERDICT_NONE,
        date_at=None,
        checked_at=None,
        model_version: str = "",
    ) -> LessonAttendance:
        return LessonAttendance.objects.create(
            staff=self.staff,
            subject_name="PAD",
            tutor_id=1,
            tutor="Tutor",
            first_in=self.now,
            latitude=43.238949,
            longitude=71.889709,
            date_at=date_at or timezone.localdate(),
            staff_image_path=image_path,
            photo_spoof_status=auto_status,
            photo_manual_verdict=manual_verdict,
            photo_spoof_checked_at=checked_at,
            photo_spoof_model_version=model_version,
        )

    @staticmethod
    def _mock_pad_result(
        *,
        status_value: str,
        trust_confirmed: bool | None,
        risk_score: float,
        tags: list[str],
    ) -> Mock:
        result = Mock()
        result.status = status_value
        result.elapsed_ms = 12.5
        result.to_update_kwargs.return_value = {
            "photo_trust_confirmed": trust_confirmed,
            "photo_spoof_status": status_value,
            "photo_spoof_score": risk_score,
            "photo_spoof_tags": tags,
            "photo_spoof_checked_at": timezone.now(),
            "photo_spoof_model_version": "pad_v3",
        }
        return result

    @patch("monitoring_app.photo_ws_broadcast.get_channel_layer")
    @patch("monitoring_app.photo_pad.check_photo")
    def test_hourly_scan_invalidates_cache_and_broadcasts_clean_update(
        self,
        mock_check_photo,
        mock_get_channel_layer,
    ):
        lesson = self._create_lesson(image_path="/tmp/hourly-pad-clean.jpg")
        cache_key = f"photos_for_{lesson.date_at}"
        cache.set(cache_key, {"cached": True}, timeout=60)

        mock_check_photo.return_value = self._mock_pad_result(
            status_value=LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
            trust_confirmed=True,
            risk_score=0.04,
            tags=["face_ok"],
        )
        channel_layer = Mock()
        channel_layer.group_send = AsyncMock()
        mock_get_channel_layer.return_value = channel_layer

        with self.captureOnCommitCallbacks(execute=True):
            result = monitoring_tasks.scan_lesson_attendance_photos_hourly(
                batch_size=10,
                max_records=10,
                only_today=True,
            )

        lesson.refresh_from_db()

        self.assertEqual(
            lesson.photo_spoof_status,
            LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
        )
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["clean"], 1)
        self.assertIsNone(cache.get(cache_key))
        channel_layer.group_send.assert_awaited_once()

        group_name, payload = channel_layer.group_send.await_args.args
        self.assertEqual(group_name, f"photos_{lesson.date_at.isoformat()}")
        self.assertEqual(payload["type"], "new_photo")
        self.assertEqual(payload["op"], "updated")
        self.assertEqual(payload["stateCode"], "UPDATED_META")
        self.assertEqual(payload["attendance_ids"], [lesson.id])
        self.assertEqual(payload["attendance_id"], lesson.id)

    @patch("monitoring_app.photo_pad.check_photo")
    def test_scan_keeps_verdict_when_photo_file_is_gone(self, mock_check_photo):
        self.isfile_patcher.stop()
        with patch("monitoring_app.tasks.os.path.isfile", return_value=False):
            lesson = self._create_lesson(
                image_path="/tmp/hourly-pad-deleted.jpg",
                auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_ERROR,
            )
            monitoring_tasks.scan_lesson_attendance_photos_hourly(
                batch_size=10,
                max_records=10,
                only_today=True,
            )
        lesson.refresh_from_db()
        mock_check_photo.assert_not_called()
        self.assertEqual(lesson.photo_spoof_status, LessonAttendance.PHOTO_SPOOF_STATUS_ERROR)
        self.isfile_patcher.start()

    @patch("monitoring_app.photo_ws_broadcast.get_channel_layer")
    @patch("monitoring_app.photo_pad.check_photo")
    def test_hourly_scan_skips_manual_verdict_without_live_updates(
        self,
        mock_check_photo,
        mock_get_channel_layer,
    ):
        lesson = self._create_lesson(
            image_path="/tmp/hourly-pad-manual.jpg",
            manual_verdict=LessonAttendance.PHOTO_MANUAL_VERDICT_SUSPICIOUS,
        )
        cache_key = f"photos_for_{lesson.date_at}"
        cache.set(cache_key, "keep-me", timeout=60)

        result = monitoring_tasks.scan_lesson_attendance_photos_hourly(
            batch_size=10,
            max_records=10,
            only_today=True,
        )

        self.assertEqual(result["checked"], 0)
        mock_check_photo.assert_not_called()
        mock_get_channel_layer.assert_not_called()
        self.assertEqual(cache.get(cache_key), "keep-me")

    @patch("monitoring_app.photo_ws_broadcast.get_channel_layer")
    @patch("monitoring_app.photo_pad.check_photo")
    def test_hourly_scan_only_today_skips_old_pending_rows(
        self,
        mock_check_photo,
        mock_get_channel_layer,
    ):
        yesterday = timezone.localdate() - timedelta(days=1)
        old_lesson = self._create_lesson(
            image_path="/tmp/hourly-pad-old-pending.jpg",
            date_at=yesterday,
        )
        today_lesson = self._create_lesson(image_path="/tmp/hourly-pad-today-pending.jpg")

        mock_check_photo.return_value = self._mock_pad_result(
            status_value=LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
            trust_confirmed=True,
            risk_score=0.01,
            tags=["face_ok"],
        )
        channel_layer = Mock()
        channel_layer.group_send = AsyncMock()
        mock_get_channel_layer.return_value = channel_layer

        result = monitoring_tasks.scan_lesson_attendance_photos_hourly(
            batch_size=10,
            max_records=10,
            only_today=True,
        )

        old_lesson.refresh_from_db()
        today_lesson.refresh_from_db()

        self.assertEqual(result["checked"], 1)
        self.assertEqual(today_lesson.photo_spoof_status, LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN)
        self.assertEqual(old_lesson.photo_spoof_status, LessonAttendance.PHOTO_SPOOF_STATUS_PENDING)

    @patch("monitoring_app.photo_ws_broadcast.get_channel_layer")
    @patch("monitoring_app.photo_pad.check_photo")
    def test_backlog_scan_processes_old_pending_and_error_rows(
        self,
        mock_check_photo,
        mock_get_channel_layer,
    ):
        yesterday = timezone.localdate() - timedelta(days=1)
        old_pending = self._create_lesson(
            image_path="/tmp/backlog-pad-pending.jpg",
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_PENDING,
            date_at=yesterday,
        )
        old_error = self._create_lesson(
            image_path="/tmp/backlog-pad-error.jpg",
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_ERROR,
            date_at=yesterday,
        )
        today_pending = self._create_lesson(image_path="/tmp/backlog-pad-today.jpg")

        mock_check_photo.return_value = self._mock_pad_result(
            status_value=LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
            trust_confirmed=True,
            risk_score=0.02,
            tags=["face_ok"],
        )
        channel_layer = Mock()
        channel_layer.group_send = AsyncMock()
        mock_get_channel_layer.return_value = channel_layer

        result = monitoring_tasks.scan_lesson_attendance_photos_backlog(
            batch_size=10,
            max_records=10,
        )

        old_pending.refresh_from_db()
        old_error.refresh_from_db()
        today_pending.refresh_from_db()

        self.assertEqual(result["checked"], 2)
        self.assertEqual(old_pending.photo_spoof_status, LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN)
        self.assertEqual(old_error.photo_spoof_status, LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN)
        self.assertEqual(
            today_pending.photo_spoof_status,
            LessonAttendance.PHOTO_SPOOF_STATUS_PENDING,
        )

    @patch("monitoring_app.photo_ws_broadcast.get_channel_layer")
    @patch("monitoring_app.photo_pad.check_photo")
    def test_hourly_scan_ignores_today_rows_that_are_only_stale_model_version(
        self,
        mock_check_photo,
        mock_get_channel_layer,
    ):
        stale = self._create_lesson(
            image_path="/tmp/hourly-pad-stale.jpg",
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
            checked_at=timezone.now(),
            model_version="pad_v1",
        )

        result = monitoring_tasks.scan_lesson_attendance_photos_hourly(
            batch_size=10,
            max_records=10,
            only_today=True,
        )

        stale.refresh_from_db()
        self.assertEqual(result["checked"], 0)
        self.assertEqual(
            stale.photo_spoof_status,
            LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
        )
        mock_check_photo.assert_not_called()
        mock_get_channel_layer.assert_not_called()

    @patch("monitoring_app.photo_ws_broadcast.get_channel_layer")
    @patch("monitoring_app.photo_pad.check_photo")
    def test_backlog_scan_ignores_old_clean_rows_that_are_only_stale_model_version(
        self,
        mock_check_photo,
        mock_get_channel_layer,
    ):
        yesterday = timezone.localdate() - timedelta(days=1)
        stale = self._create_lesson(
            image_path="/tmp/backlog-pad-stale.jpg",
            auto_status=LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
            date_at=yesterday,
            checked_at=timezone.now(),
            model_version="pad_v1",
        )

        result = monitoring_tasks.scan_lesson_attendance_photos_backlog(
            batch_size=10,
            max_records=10,
        )

        stale.refresh_from_db()
        self.assertEqual(result["checked"], 0)
        self.assertEqual(
            stale.photo_spoof_status,
            LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
        )
        mock_check_photo.assert_not_called()
        mock_get_channel_layer.assert_not_called()

    @patch("monitoring_app.photo_ws_broadcast.get_channel_layer")
    @patch("monitoring_app.photo_pad.check_photo", side_effect=RuntimeError("boom"))
    def test_hourly_scan_persists_error_when_check_photo_raises(
        self,
        mock_check_photo,
        mock_get_channel_layer,
    ):
        from monitoring_app.photo_pad import PAD_MODEL_VERSION

        lesson = self._create_lesson(image_path="/tmp/hourly-pad-exception.jpg")
        mock_get_channel_layer.return_value = None

        result = monitoring_tasks.scan_lesson_attendance_photos_hourly(
            batch_size=10,
            max_records=10,
            only_today=True,
        )

        lesson.refresh_from_db()
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["error"], 1)
        self.assertEqual(
            lesson.photo_spoof_status,
            LessonAttendance.PHOTO_SPOOF_STATUS_ERROR,
        )
        self.assertIsNotNone(lesson.photo_spoof_checked_at)
        self.assertEqual(lesson.photo_spoof_model_version, PAD_MODEL_VERSION)
        self.assertIn("scan_exception", lesson.photo_spoof_tags)
        mock_check_photo.assert_called_once()

    @patch("monitoring_app.photo_ws_broadcast.get_channel_layer")
    @patch("monitoring_app.photo_pad.check_photo")
    def test_hourly_scan_skips_row_when_common_pad_lock_is_held(
        self,
        mock_check_photo,
        mock_get_channel_layer,
    ):
        lesson = self._create_lesson(image_path="/tmp/hourly-pad-locked.jpg")
        self.assertTrue(monitoring_tasks.acquire_lesson_attendance_pad_lock(lesson.id))
        try:
            result = monitoring_tasks.scan_lesson_attendance_photos_hourly(
                batch_size=10,
                max_records=10,
                only_today=True,
            )
        finally:
            monitoring_tasks.release_lesson_attendance_pad_lock(lesson.id)

        self.assertEqual(result["checked"], 0)
        mock_check_photo.assert_not_called()
        mock_get_channel_layer.assert_not_called()

    @patch("monitoring_app.photo_ws_broadcast.get_channel_layer")
    @patch("monitoring_app.photo_pad.check_photo")
    def test_rescan_task_skips_row_when_common_pad_lock_is_held(
        self,
        mock_check_photo,
        mock_get_channel_layer,
    ):
        lesson = self._create_lesson(image_path="/tmp/immediate-pad-locked.jpg")
        self.assertTrue(monitoring_tasks.acquire_lesson_attendance_pad_lock(lesson.id))
        try:
            result = monitoring_tasks.rescan_lesson_attendance_photo_ids(
                attendance_ids=[lesson.id],
                batch_size=1,
                auto_eligible_only=True,
            )
        finally:
            monitoring_tasks.release_lesson_attendance_pad_lock(lesson.id)

        self.assertEqual(result["checked"], 0)
        mock_check_photo.assert_not_called()
        mock_get_channel_layer.assert_not_called()


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    CELERY_TASK_STORE_EAGER_RESULT=True,
)
class LessonAttendanceImmediatePadEnqueueTest(TestCase):
    def setUp(self):
        self.staff = Staff.objects.create(
            pin="S4401S",
            name="Immediate",
            surname="Pad",
        )
        self.now = timezone.now()

    @staticmethod
    def _mock_pad_result(
        *,
        status_value: str,
        trust_confirmed: bool | None,
        risk_score: float,
        tags: list[str],
    ) -> Mock:
        result = Mock()
        result.status = status_value
        result.elapsed_ms = 9.5
        result.to_update_kwargs.return_value = {
            "photo_trust_confirmed": trust_confirmed,
            "photo_spoof_status": status_value,
            "photo_spoof_score": risk_score,
            "photo_spoof_tags": tags,
            "photo_spoof_checked_at": timezone.now(),
            "photo_spoof_model_version": "pad_v7",
        }
        return result

    @patch("monitoring_app.photo_ws_broadcast.get_channel_layer", return_value=None)
    @patch("monitoring_app.photo_pad.check_photo")
    def test_create_with_photo_triggers_immediate_pad_scan_without_websocket(
        self,
        mock_check_photo,
        mock_get_channel_layer,
    ):
        _ = mock_get_channel_layer
        mock_check_photo.return_value = self._mock_pad_result(
            status_value=LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
            trust_confirmed=True,
            risk_score=0.01,
            tags=["face_ok"],
        )

        with self.captureOnCommitCallbacks(execute=True):
            lesson = LessonAttendance.objects.create(
                staff=self.staff,
                subject_name="PAD",
                tutor_id=1,
                tutor="Tutor",
                first_in=self.now,
                latitude=43.238949,
                longitude=71.889709,
                date_at=timezone.localdate(),
                staff_image_path="/tmp/immediate-pad-create.jpg",
            )

        lesson.refresh_from_db()
        self.assertEqual(
            lesson.photo_spoof_status,
            LessonAttendance.PHOTO_SPOOF_STATUS_CLEAN,
        )
        self.assertIsNotNone(lesson.photo_spoof_checked_at)
        mock_check_photo.assert_called_once_with(
            image_path="/tmp/immediate-pad-create.jpg",
            device="auto",
        )


class LessonAttendanceSignalStateTest(SimpleTestCase):
    @patch("monitoring_app.signals._enqueue_immediate_photo_pad_scan")
    @patch("monitoring_app.signals._invalidate_lesson_attendance_cache")
    @patch("monitoring_app.signals._send_photo_event")
    def test_send_new_photo_created_without_image_emits_created_no_photo(
        self,
        mock_send_photo_event,
        mock_invalidate_attendance_cache,
        mock_enqueue_immediate_pad_scan,
    ):
        _ = mock_invalidate_attendance_cache

        class DummyLesson:
            def __init__(self, lesson_id, staff_image_path=None):
                self.id = lesson_id
                self.date_at = timezone.now().date()
                self.staff_image_path = staff_image_path
                self.staff_id = 1

        created_lesson = DummyLesson(lesson_id=1001, staff_image_path=None)
        lesson_signals.send_new_photo(
            sender=LessonAttendance,
            instance=created_lesson,
            created=True,
            update_fields=None,
        )
        mock_send_photo_event.assert_called_once_with(
            created_lesson,
            op="created",
            state_code=STATE_CREATED_NO_PHOTO,
        )
        mock_enqueue_immediate_pad_scan.assert_not_called()

    @patch("monitoring_app.signals._enqueue_immediate_photo_pad_scan")
    @patch("monitoring_app.signals._invalidate_lesson_attendance_cache")
    @patch("monitoring_app.signals._send_photo_event")
    def test_send_new_photo_with_image_update_emits_photo_attached(
        self,
        mock_send_photo_event,
        mock_invalidate_attendance_cache,
        mock_enqueue_immediate_pad_scan,
    ):
        _ = mock_invalidate_attendance_cache

        class DummyLesson:
            def __init__(self, lesson_id, staff_image_path=None):
                self.id = lesson_id
                self.date_at = timezone.now().date()
                self.staff_image_path = staff_image_path
                self.staff_id = 1

        updated_lesson = DummyLesson(lesson_id=1002, staff_image_path="/tmp/ws1002.jpg")
        lesson_signals.send_new_photo(
            sender=LessonAttendance,
            instance=updated_lesson,
            created=False,
            update_fields={"staff_image_path"},
        )
        mock_send_photo_event.assert_called_once_with(
            updated_lesson,
            op="updated",
            state_code=STATE_PHOTO_ATTACHED,
        )
        mock_enqueue_immediate_pad_scan.assert_called_once_with(updated_lesson)

    @patch("monitoring_app.signals._enqueue_immediate_photo_pad_scan")
    @patch("monitoring_app.signals._invalidate_lesson_attendance_cache")
    @patch("monitoring_app.signals._send_photo_event")
    def test_send_new_photo_created_with_photo_enqueues_immediate_pad_scan(
        self,
        mock_send_photo_event,
        mock_invalidate_attendance_cache,
        mock_enqueue_immediate_pad_scan,
    ):
        _ = mock_invalidate_attendance_cache

        class DummyLesson:
            def __init__(self, lesson_id, staff_image_path=None):
                self.id = lesson_id
                self.date_at = timezone.now().date()
                self.staff_image_path = staff_image_path
                self.staff_id = 1

        created_lesson = DummyLesson(
            lesson_id=1005,
            staff_image_path="/tmp/ws1005.jpg",
        )
        lesson_signals.send_new_photo(
            sender=LessonAttendance,
            instance=created_lesson,
            created=True,
            update_fields=None,
        )
        mock_send_photo_event.assert_called_once_with(
            created_lesson,
            op="created",
            state_code=STATE_PHOTO_ATTACHED,
        )
        mock_enqueue_immediate_pad_scan.assert_called_once_with(created_lesson)

    @patch("monitoring_app.signals._invalidate_lesson_attendance_cache")
    @patch("monitoring_app.signals._send_photo_event")
    def test_send_deleted_photo_emits_deleted_state(
        self,
        mock_send_photo_event,
        mock_invalidate_attendance_cache,
    ):
        _ = mock_invalidate_attendance_cache

        class DummyLesson:
            def __init__(self, lesson_id, staff_image_path=None):
                self.id = lesson_id
                self.date_at = timezone.now().date()
                self.staff_image_path = staff_image_path
                self.staff_id = 1

        deleted_lesson = DummyLesson(lesson_id=1003, staff_image_path="/tmp/ws1003.jpg")
        lesson_signals.send_deleted_photo(
            sender=LessonAttendance,
            instance=deleted_lesson,
        )
        mock_send_photo_event.assert_called_once_with(
            deleted_lesson,
            op="deleted",
            state_code=STATE_DELETED,
        )

    @patch("monitoring_app.signals._enqueue_immediate_photo_pad_scan")
    @patch("monitoring_app.signals._invalidate_lesson_attendance_cache")
    @patch("monitoring_app.signals._send_photo_event")
    def test_send_new_photo_meta_update_without_image_emits_updated_meta(
        self,
        mock_send_photo_event,
        mock_invalidate_attendance_cache,
        mock_enqueue_immediate_pad_scan,
    ):
        _ = mock_invalidate_attendance_cache

        class DummyLesson:
            def __init__(self, lesson_id, staff_image_path=None):
                self.id = lesson_id
                self.date_at = timezone.now().date()
                self.staff_image_path = staff_image_path
                self.staff_id = 1

        updated_lesson = DummyLesson(lesson_id=1004, staff_image_path=None)
        lesson_signals.send_new_photo(
            sender=LessonAttendance,
            instance=updated_lesson,
            created=False,
            update_fields={"first_in"},
        )
        mock_send_photo_event.assert_called_once_with(
            updated_lesson,
            op="updated",
            state_code="UPDATED_META",
        )
        mock_enqueue_immediate_pad_scan.assert_not_called()


class DepartmentConfirmationCacheRotationTaskTest(SimpleTestCase):
    @patch("monitoring_app.cache_conf.invalidate_cache_pattern", return_value=17)
    @patch("monitoring_app.cache_conf.Cache.set")
    def test_rotate_department_confirmation_cache_epoch_sets_epoch_and_invalidates(
        self,
        mock_cache_set,
        mock_invalidate_pattern,
    ):
        result = monitoring_tasks.rotate_department_confirmation_cache_epoch()

        self.assertIn("epoch", result)
        self.assertRegex(result["epoch"], r"^\d{10}$")
        self.assertEqual(result["deleted_keys"], 17)
        mock_cache_set.assert_called_once_with(
            monitoring_tasks.DEPARTMENT_CONFIRMATION_EPOCH_CACHE_KEY,
            result["epoch"],
            monitoring_tasks.DEPARTMENT_CONFIRMATION_EPOCH_TTL,
        )
        mock_invalidate_pattern.assert_called_once_with("department_confirmation_*")


class BackupDbTaskTest(SimpleTestCase):
    @patch("django.core.management.call_command")
    def test_backup_db_task_runs_management_command_with_expected_defaults(self, mock_call_command):
        result = monitoring_tasks.backup_db_task()

        self.assertEqual(
            result,
            {
                "format": "auto",
                "compress": True,
                "output_dir": "DB",
                "keep_days": 30,
            },
        )
        mock_call_command.assert_called_once_with(
            "backup_db",
            format="auto",
            compress=True,
            output_dir="DB",
            keep_days=30,
        )


class CeleryBeatScheduleTest(SimpleTestCase):
    def test_build_celery_beat_schedule_includes_weekly_backup_entry(self):
        from celery.schedules import crontab

        from django_settings import settings as project_settings

        schedule = project_settings.build_celery_beat_schedule(debug=False)
        weekly_backup = schedule["backup-db-weekly-before-api-attendance-sync"]

        self.assertEqual(weekly_backup["task"], "monitoring_app.tasks.backup_db_task")
        self.assertEqual(
            weekly_backup["schedule"],
            crontab(
                day_of_week=project_settings.BACKUP_DB_WEEKLY_DAY_OF_WEEK,
                hour=str(project_settings.BACKUP_DB_WEEKLY_HOUR),
                minute=str(project_settings.BACKUP_DB_WEEKLY_MINUTE),
            ),
        )
        self.assertEqual(
            weekly_backup["kwargs"],
            {
                "backup_format": project_settings.BACKUP_DB_WEEKLY_FORMAT,
                "compress": project_settings.BACKUP_DB_WEEKLY_COMPRESS,
                "output_dir": project_settings.BACKUP_DB_WEEKLY_OUTPUT_DIR,
                "keep_days": project_settings.BACKUP_DB_WEEKLY_KEEP_DAYS,
            },
        )

    def test_attendance_sync_runs_at_0005_in_project_timezone(self):
        from celery.schedules import crontab

        from django_settings import settings as project_settings

        schedule = project_settings.build_celery_beat_schedule(debug=False)

        self.assertEqual(project_settings.CELERY_TIMEZONE, "Asia/Almaty")
        self.assertIs(project_settings.CELERY_ENABLE_UTC, True)
        self.assertEqual(
            schedule["get-attendance-every-day-0005"]["schedule"],
            crontab(hour="0", minute="5"),
        )
        self.assertEqual(project_settings.BACKUP_DB_WEEKLY_DAY_OF_WEEK, "0")
        self.assertEqual(project_settings.BACKUP_DB_WEEKLY_HOUR, 23)
        self.assertEqual(project_settings.BACKUP_DB_WEEKLY_MINUTE, 30)
        self.assertEqual(
            schedule["rebuild-shared-point-chains-every-5-minutes"],
            {
                "task": "monitoring_app.tasks.rebuild_shared_point_chains_task",
                "schedule": crontab(minute="*/5"),
            },
        )


class LessonAttendanceMediaAccessTest(SimpleTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.attendance_root = Path(self.temp_dir.name)
        self.override = override_settings(
            ATTENDANCE_ROOT=self.attendance_root,
            ATTENDANCE_URL="/attendance_media/",
            MEDIA_ROOT=self.attendance_root / "media",
            MEDIA_URL="/media/",
        )
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.staff = Staff(pin="T0002T", name="И. И.", surname="Иванов")

    def _build_record(self, image_path: str | None) -> LessonAttendance:
        now_dt = timezone.now()
        return LessonAttendance(
            staff=self.staff,
            subject_name="Math",
            tutor_id=1,
            tutor="Tutor",
            first_in=now_dt,
            last_out=now_dt + timedelta(hours=1),
            latitude=43.2389,
            longitude=71.8897,
            date_at=now_dt.date(),
            staff_image_path=image_path,
        )

    def test_image_url_uses_attendance_media_path_for_attendance_root_files(self):
        file_path = self.attendance_root / "t3587t/2026-04-01/sample.jpg"
        record = self._build_record(str(file_path))

        self.assertEqual(
            record.image_url,
            "/attendance_media/t3587t/2026-04-01/sample.jpg",
        )


@override_settings(ATTENDANCE_WRITE_HMAC_SECRET="test-attendance-write-secret")
class SignedAttendanceWriteApiTest(APITestCase):
    def setUp(self):
        cache.clear()
        for serial, area, direction in (
            ("ENTRY-1", "АБЫЛАЙХАНА", "entry"),
            ("ENTRY-2", "лифт 1", "entry"),
            ("EXIT-1", "ЦОС", "exit"),
            ("UNUSED", "ТОРЕКУЛОВА", ""),
            ("ENTRY-X", "КАРАСАЙ", "entry"),
        ):
            SkudDevice.objects.create(serial=serial, area=area, manual_direction=direction)
        self.user = User.objects.create_user(
            username="attendance-write-user",
            password="secret123",
        )
        self.api_key = APIKey.objects.create(
            key_name="attendance-write",
            created_by=self.user,
            domain="commander.medkrmu.kz",
        )
        self.staff = Staff.objects.create(
            pin="S123S",
            name="Signed",
            surname="Attendance",
        )
        self.location = ClassLocation.objects.create(
            name="Test Location",
            address="Test Address",
            latitude=43.2389,
            longitude=71.8897,
            acceptance_radius_m=50,
        )

    def _json_body(self, payload: dict[str, Any]) -> bytes:
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def _signed_headers(
        self,
        path: str,
        body: bytes,
        *,
        nonce: str,
        timestamp_value: int | None = None,
        signature: str | None = None,
        include_api_key: bool = True,
    ) -> dict[str, str]:
        ts = int(time.time()) if timestamp_value is None else timestamp_value
        if signature is None:
            body_hash = hashlib.sha256(body).hexdigest()
            payload = "\n".join(["POST", path, str(ts), nonce, body_hash])
            signature = hmac.new(
                settings.ATTENDANCE_WRITE_HMAC_SECRET.encode("utf-8"),
                payload.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
        headers = {
            "X-Attendance-Timestamp": str(ts),
            "X-Attendance-Nonce": nonce,
            "X-Attendance-Signature": signature,
        }
        if include_api_key:
            headers["X-API-KEY"] = self.api_key.key
        return headers

    def _post_signed(
        self,
        url_name: str,
        payload: dict[str, Any],
        *,
        nonce: str,
        timestamp_value: int | None = None,
        signature: str | None = None,
        include_api_key: bool = True,
    ):
        path = reverse(url_name)
        body = self._json_body(payload)
        return self.client.post(
            path,
            data=body.decode("utf-8"),
            content_type="application/json",
            headers=self._signed_headers(
                path,
                body,
                nonce=nonce,
                timestamp_value=timestamp_value,
                signature=signature,
                include_api_key=include_api_key,
            ),
        )

    def _lesson_payload(self) -> dict[str, Any]:
        return {
            "staff_pin": self.staff.pin,
            "location_id": self.location.id,
            "first_in": "2026-05-29T09:00:00+05:00",
            "last_out": "2026-05-29T10:30:00+05:00",
            "tutor_id": 123,
            "tutor": "Иванов И.И.",
            "subject_name": "Математика",
            "author": "Деканат А.",
            "comment": "Преподаватель подтвердил",
        }

    def test_photoless_lesson_is_rejected_from_other_system_or_unknown_ip(self):
        payload = {**self._lesson_payload(), "source": "commander.medkrmu.kz"}
        APIKey.objects.filter(pk=self.api_key.pk).update(known_ips="10.0.0.5")
        response = self._post_signed("attendance-write-lesson", payload, nonce="unknown-ip")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("IP 127.0.0.1", response.data["error"])

        APIKey.objects.filter(pk=self.api_key.pk).update(
            known_ips="127.0.0.1", domain="third.medkrmu.kz"
        )
        response = self._post_signed("attendance-write-lesson", payload, nonce="other-system")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(LessonAttendance.objects.exists())

    @patch("monitoring_app.views.tasks.process_lesson_attendance_batch.apply_async")
    def test_photo_lesson_source_comes_from_key_and_real_ip(self, apply_async):
        apply_async.return_value.id = "task"
        key = APIKey.objects.create(
            key_name="third", created_by=self.user, domain="third.medkrmu.kz", known_ips="10.0.0.5"
        )
        unnamed = APIKey.objects.create(key_name="new", created_by=self.user)
        record = {
            "staff_pin": self.staff.pin,
            "tutor_id": 1,
            "tutor": "Иванов И.И.",
            "first_in": "2026-05-29T09:00:00+05:00",
            "latitude": 43.2,
            "longitude": 71.8,
            "source": "dot.medkrmu.kz",
        }
        cases = [
            (key, "10.0.0.5", "third.medkrmu.kz"),
            (key, "203.0.113.7", "IP 203.0.113.7, third.medkrmu.kz"),
            (unnamed, "127.0.0.1", "ключ new"),
        ]
        for api_key, ip, expected in cases:
            with self.subTest(expected=expected):
                response = self.client.post(
                    reverse("create_lesson_attendance_json"),
                    {"attendance_data": [record], "image": "aGk="},
                    content_type="application/json",
                    headers={
                        "X-API-KEY": api_key.key,
                        "X-Real-IP": ip,
                        "X-Forwarded-For": "127.0.0.1",
                    },
                )
                self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
                sent = apply_async.call_args.kwargs["args"][0]
                self.assertEqual(sent[0]["source"], expected)

    @patch("monitoring_app.signals.get_channel_layer")
    def test_commander_lesson_is_confirmed_and_hidden_from_photo_feed(self, channel_layer):
        response = self._post_signed(
            "attendance-write-lesson", self._lesson_payload(), nonce="lesson-commander"
        )
        record = LessonAttendance.objects.get(id=response.data["id"])
        self.assertEqual(record.source, LessonAttendance.SOURCE_COMMANDER)
        self.assertEqual(record.photo_manual_verdict, LessonAttendance.PHOTO_MANUAL_VERDICT_CLEAN)
        self.assertEqual(
            record.photo_manual_comment, "Commander, Деканат А.: Преподаватель подтвердил"
        )
        channel_layer.assert_not_called()
        consumer = PhotoConsumer()
        self.assertEqual(async_to_sync(consumer.get_photos_for_date)(record.date_at), [])
        self.assertEqual(async_to_sync(consumer.get_photo_data_bulk)([record.id]), [])

    def _staff_payload(self, *, first_in: str = "2026-05-29T09:00:00+05:00"):
        return {
            "staff_pin": self.staff.pin,
            "building": "abilai",
            "first_in": first_in,
            "last_out": "2026-05-29T18:00:00+05:00",
        }

    def test_signed_lesson_rejects_missing_api_key(self):
        response = self._post_signed(
            "attendance-write-lesson",
            self._lesson_payload(),
            nonce="missing-api-key",
            include_api_key=False,
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_signed_lesson_rejects_api_key_without_hmac_headers(self):
        response = self.client.post(
            reverse("attendance-write-lesson"),
            data=self._json_body(self._lesson_payload()).decode("utf-8"),
            content_type="application/json",
            HTTP_X_API_KEY=self.api_key.key,
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_signed_lesson_rejects_invalid_signature(self):
        response = self._post_signed(
            "attendance-write-lesson",
            self._lesson_payload(),
            nonce="bad-signature",
            signature="not-a-valid-signature",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_signed_lesson_rejects_expired_timestamp(self):
        response = self._post_signed(
            "attendance-write-lesson",
            self._lesson_payload(),
            nonce="expired",
            timestamp_value=int(time.time()) - 1000,
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_signed_lesson_creates_point_inside_location_radius_and_rejects_nonce_replay(
        self,
    ):
        payload = self._lesson_payload()
        first_response = self._post_signed(
            "attendance-write-lesson",
            payload,
            nonce="lesson-create",
        )
        second_response = self._post_signed(
            "attendance-write-lesson",
            payload,
            nonce="lesson-create",
        )

        self.assertEqual(first_response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second_response.status_code, status.HTTP_403_FORBIDDEN)
        record = LessonAttendance.objects.get(id=first_response.data["id"])
        self.assertEqual(record.date_at.isoformat(), "2026-05-29")
        self.assertEqual(record.duration_seconds, 90 * 60)
        distance_m = utils.calculate_distance_haversine(
            self.location.latitude,
            self.location.longitude,
            record.latitude,
            record.longitude,
        )
        radius_m = self.location.acceptance_radius_m
        self.assertIsNotNone(radius_m)
        assert radius_m is not None
        self.assertLessEqual(distance_m, radius_m)
        self.assertGreater(distance_m, 0)

    def test_signed_staff_attendance_upserts_existing_day(self):
        first_response = self._post_signed(
            "attendance-write-staff",
            self._staff_payload(),
            nonce="staff-create",
        )
        second_response = self._post_signed(
            "attendance-write-staff",
            self._staff_payload(first_in="2026-05-29T10:00:00+05:00"),
            nonce="staff-update",
        )

        self.assertEqual(first_response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(first_response.data["created"])
        self.assertEqual(second_response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(second_response.data["created"])
        self.assertEqual(StaffAttendance.objects.count(), 1)
        record = StaffAttendance.objects.get()
        self.assertEqual(record.date_at.isoformat(), "2026-05-30")
        self.assertEqual(record.effective_work_seconds, 8 * 60 * 60)
        self.assertIn(
            record.area_name_in,
            {"АБЫЛАЙХАНА", "лифт 1"},
        )
        self.assertEqual(record.area_name_out, "ЦОС")
        self.assertIsNotNone(record.area_sequence)
        self.assertIsNotNone(record.effective_work_intervals)
        assert record.area_sequence is not None
        assert record.effective_work_intervals is not None
        self.assertEqual(len(record.area_sequence), 2)
        self.assertEqual(len(record.effective_work_intervals), 1)

    def test_signed_staff_attendance_rejects_unknown_building(self):
        payload = self._staff_payload()
        payload["building"] = "missing"

        response = self._post_signed(
            "attendance-write-staff",
            payload,
            nonce="unknown-building",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_signed_staff_attendance_accepts_russian_building_alias(self):
        payload = self._staff_payload()
        payload["building"] = "Абылай-хана"

        response = self._post_signed(
            "attendance-write-staff",
            payload,
            nonce="russian-building",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["building"], "abilai")

    def test_signed_staff_attendance_returns_500_for_empty_terminal_pool(self):
        payload = self._staff_payload()
        payload["building"] = "karasai"

        response = self._post_signed(
            "attendance-write-staff",
            payload,
            nonce="broken-building",
        )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)


class AttendanceReportModeToggleAdminTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("root", "r@example.com", "pw")
        self.client.force_login(self.user)
        self.url = reverse("admin:monitoring_app_staffattendance_toggle_report_mode")

    @patch("monitoring_app.tasks.rebuild_staff_attendance_report.delay")
    def test_post_flips_mode_and_queues_rebuild(self, delay_mock):
        from monitoring_app.models import AttendanceSettings

        self.assertTrue(AttendanceSettings.load().turnstile_only)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(AttendanceSettings.load().turnstile_only)
        delay_mock.assert_called_once_with("all")

    def test_get_after_login_redirects_without_changing_mode(self):
        from monitoring_app.models import AttendanceSettings

        response = self.client.get(self.url)
        self.assertRedirects(
            response,
            reverse("admin:monitoring_app_staffattendance_changelist"),
            fetch_redirect_response=False,
        )
        self.assertTrue(AttendanceSettings.load().turnstile_only)

    def test_post_without_permission_is_forbidden(self):
        staff_user = User.objects.create_user("viewer", "v@example.com", "pw", is_staff=True)
        self.client.force_login(staff_user)
        self.assertEqual(self.client.post(self.url).status_code, 403)

    def test_switch_is_rendered_only_with_change_permission(self):
        from django.contrib.auth.models import Permission

        changelist = reverse("admin:monitoring_app_staffattendance_changelist")
        viewer = User.objects.create_user("viewer2", "v2@example.com", "pw", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_staffattendance"))
        self.client.force_login(viewer)
        response = self.client.get(changelist)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "report-mode__switch")

        self.client.force_login(self.user)
        self.assertContains(self.client.get(changelist), "report-mode__switch")


class StaffSyncBulkCreateTest(TestCase):
    def test_positions_follow_pin_when_bulk_create_returns_no_ids(self):
        from monitoring_app import staff_sync

        dept = ChildDepartment.objects.create(id="8324", name="СФ24 301 А қ б")
        original = Staff.objects.bulk_create

        def mysql_like(objs, *args, **kwargs):
            original(objs, *args, **kwargs)
            for obj in objs:
                obj.pk = None
            return objs

        external = {
            "S1S": {"pin": "S1S", "name": "Алина", "lastName": "Серикова", "deptCode": "8324"},
            "T2T": {"pin": "T2T", "name": "Анар", "lastName": "Мукашева", "deptCode": None},
        }
        result: Dict[str, Any] = {}
        with patch.object(Staff.objects, "bulk_create", side_effect=mysql_like):
            staff_sync._bulk_create_staff(external, set(external), result)

        self.assertEqual(result.get("created"), 2)
        self.assertNotIn("errors", result)
        student = Staff.objects.get(pin="S1S")
        self.assertEqual(student.department, dept)
        self.assertEqual(list(student.positions.values_list("name", flat=True)), ["Студент"])
        tutor = Staff.objects.get(pin="T2T")
        self.assertEqual(list(tutor.positions.values_list("name", flat=True)), ["Сотрудник"])


class StaffSyncArchiveTest(TestCase):
    def test_missing_in_skud_is_archived_and_attendance_kept(self):
        from monitoring_app import staff_sync
        from monitoring_app.models import StaffAttendance

        gone = Staff.objects.create(pin="T9T", name="Анна", surname="Ли")
        StaffAttendance.objects.create(staff=gone, date_at=date(2026, 11, 2))
        with patch.object(staff_sync, "fetch_persons_by_pins", return_value=([], ["T9T"], None)):
            result = staff_sync.sync_staff_from_external()

        self.assertEqual((result["archived"], result["deleted"]), (1, 0))
        self.assertFalse(Staff.objects.filter(pin="T9T").exists())
        kept = Staff.all_objects.get(pin="T9T", archived_at__isnull=False)
        self.assertEqual(StaffAttendance.objects.filter(staff=kept).count(), 1)


class StaffSyncDepartmentMoveTest(TestCase):
    def test_staff_follow_their_skud_department(self):
        from monitoring_app import staff_sync

        ChildDepartment.objects.create(id="99998", name="резиденты")
        ChildDepartment.objects.create(id="8100", name="Хир 25-01", parent_id="99998")
        moved = Staff.objects.create(pin="S1S", name="Мария", surname="Т", department_id="99998")
        created = Staff.objects.create(pin="S2S", name="Анна", surname="У", department_id="99998")
        stays = Staff.objects.create(pin="S3S", name="Ли", surname="К", department_id="8100")
        persons = [
            {"pin": "S1S", "name": "Мария", "lastName": "Т", "deptCode": "8100"},
            {"pin": "S2S", "name": "Анна", "lastName": "У", "deptCode": "8856"},
            {"pin": "S3S", "name": "Ли", "lastName": "К", "deptCode": "8100"},
        ]
        skud_dept = {"code": "8856", "name": "Дерма 25-04", "parentCode": "99998"}
        with (
            patch.object(staff_sync, "fetch_persons_by_pins", return_value=(persons, set(), None)),
            patch.object(staff_sync, "fetch_department", return_value=skud_dept),
        ):
            preview = staff_sync.sync_staff_from_external(dry_run=True)
            self.assertEqual((preview["moved"], preview["departments_created"]), (2, 1))
            self.assertFalse(ChildDepartment.objects.filter(id="8856").exists())
            result = staff_sync.sync_staff_from_external()

        self.assertEqual((result["moved"], result["departments_created"]), (2, 1))
        dept = ChildDepartment.objects.get(id="8856")
        self.assertEqual((dept.name, dept.parent_id), ("Дерма 25-04", "99998"))
        moved.refresh_from_db()
        created.refresh_from_db()
        stays.refresh_from_db()
        self.assertEqual(
            (moved.department_id, created.department_id, stays.department_id),
            ("8100", "8856", "8100"),
        )


class StaffSyncApiTest(APITestCase):
    def setUp(self):
        self.allowed = APIKey.objects.create(
            key_name="commander-staff-sync", key="allowed-key", staff_sync_allowed=True
        )
        APIKey.objects.create(key_name="presence-only", key="presence-key")
        ChildDepartment.objects.create(id="31", name="ОМ")
        self.url = reverse("staff-sync")

    def _post(self, body, key="allowed-key"):
        return self.client.post(self.url, body, format="json", HTTP_X_API_KEY=key)

    def test_other_keys_are_refused(self):
        self.assertEqual(self._post({"people": []}, key="presence-key").status_code, 403)
        self.assertEqual(self._post({"people": []}, key="").status_code, 403)

    def test_archive_keeps_staff_and_attendance(self):
        from monitoring_app.models import StaffAttendance

        gone = Staff.objects.create(pin="T7T", name="Анна", surname="Ли", department_id="31")
        StaffAttendance.objects.create(staff=gone, date_at=date(2026, 11, 2))
        response = self._post({"archive": ["T7T"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["archived"], 1)
        kept = Staff.all_objects.get(pin="T7T")
        self.assertIsNotNone(kept.archived_at)
        self.assertEqual(StaffAttendance.objects.filter(staff=kept).count(), 1)

    def test_creates_updates_and_unarchives_without_deleting(self):
        archived = Staff.objects.create(pin="S2S", name="Старое", surname="Имя", department_id="31")
        Staff.all_objects.filter(pk=archived.pk).update(archived_at=timezone.now())
        Staff.objects.create(pin="S3S", name="Не", surname="Трогать", department_id="31")
        body = {
            "departments": [{"code": "9857", "name": "М26-401А қ б-А", "parent_code": "31"}],
            "people": [
                {"pin": "S1S", "name": "Алина", "surname": "Серикова", "department_code": "9857"},
                {"pin": "T5T", "name": "Анар", "surname": "Мукашева", "department_code": "31"},
                {"pin": "S2S", "name": "Новое", "surname": "Имя", "department_code": "9857"},
                {"pin": "S9S", "name": "Нет", "surname": "Отдела", "department_code": "404"},
            ],
        }
        response = self._post(body)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["departments"], {"created": 1, "updated": 0})
        self.assertEqual(response.data["people"], {"created": 2, "updated": 1, "unarchived": 1})
        self.assertEqual([e["pin"] for e in response.data["errors"]], ["S9S"])
        self.assertEqual(ChildDepartment.objects.get(id="9857").parent_id, "31")
        self.assertEqual(
            list(Staff.objects.get(pin="S1S").positions.values_list("name", flat=True)), ["Студент"]
        )
        self.assertEqual(
            list(Staff.objects.get(pin="T5T").positions.values_list("name", flat=True)),
            ["Сотрудник"],
        )
        moved = Staff.objects.get(pin="S2S")
        self.assertEqual(
            (moved.name, moved.department_id, moved.archived_at), ("Новое", "9857", None)
        )
        self.assertTrue(Staff.objects.filter(pin="S3S").exists())

        again = self._post(body)
        self.assertEqual(again.data["departments"], {"created": 0, "updated": 0})
        self.assertEqual(again.data["people"], {"created": 0, "updated": 0, "unarchived": 0})

    def test_moves_group_to_faculty_and_retires_only_empty_departments(self):
        ChildDepartment.objects.create(id="9857", name="Группа", parent_id="31")
        ChildDepartment.objects.create(id="10030", name="охрана")
        ChildDepartment.objects.create(id="10004", name="библиотека")
        builder = Staff.objects.create(
            pin="B1", name="Строитель", surname="Х", department_id="10030"
        )
        archived = Staff.objects.create(pin="T8T", name="Архив", surname="Х", department_id="10004")
        Staff.all_objects.filter(pk=archived.pk).update(archived_at=timezone.now())
        ChildDepartment.objects.create(id="10002", name="пустой")
        body = {
            "departments": [
                {"code": "10801", "name": "Общая медицина", "parent_code": None},
                {"code": "9857", "name": "Группа", "parent_code": "10801"},
            ],
            "retire": ["31", "10030", "10004", "10002"],
        }
        response = self._post(body)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(ChildDepartment.objects.get(id="9857").parent_id, "10801")
        self.assertEqual(response.data["retired"], 2)
        self.assertEqual(response.data["kept_departments"], ["10030", "10004"])
        self.assertFalse(ChildDepartment.objects.filter(id__in=["31", "10002"]).exists())
        builder.refresh_from_db()
        self.assertEqual(builder.department_id, "10030")


class AreaFamilyTests(SimpleTestCase):
    def test_skud_area_names_resolve_to_buildings(self):
        expected = {
            "АБЫЛАЙХАНА": "abilai",
            "ЦОС": "abilai",
            "лифт 2": "abilai",
            "ТОРЕКУЛОВА": "torekulova",
            "ТОРлифт": "torekulova",
            "ТОР5Этаж": "torekulova",
            "КАРАСАЙ": "karasai",
        }
        for area, family in expected.items():
            self.assertEqual(utils.resolve_area_family(area), family, area)

    def test_lift_terminals(self):
        for area in ("лифт 1", "ТОРлифт", "Лифтовые с 1 по 7"):
            self.assertTrue(utils.is_lift_terminal(area), area)
        for area in ("АБЫЛАЙХАНА", "ТОР5Этаж", "КАРАСАЙ", "", None):
            self.assertFalse(utils.is_lift_terminal(area), area)


class SkudDeviceCheckTests(TestCase):
    NEW = "BDY1244900009"

    @staticmethod
    def _stats(events, first, last, area="КАРАСАЙ"):
        return {
            "events": events,
            "staff_events": events,
            "first": first,
            "last": last,
            "area": area,
            "seen": "2026-12-10",
        }

    def _devices(self):
        return {
            "IN1": self._stats(3000, 900, 10),
            "OUT1": self._stats(2500, 10, 880),
            "SWAPPED": self._stats(1500, 870, 16),
            self.NEW: self._stats(1800, 16, 835),
            "LIFT": self._stats(9000, 309, 194, "лифт 1"),
            "RARE": self._stats(5, 2, 1),
        }

    def _summary(self, **extra):
        return {
            "devices": self._devices(),
            "source_date": "2026-12-10",
            "failed_chunks": [],
            "device_hints": [self.NEW, "SWAPPED"],
            **extra,
        }

    def _store_devices(self):
        for serial, role, suggested, area, seen in (
            ("IN1", "entry", "entry", "КАРАСАЙ", "2026-12-10"),
            ("SWAPPED", "exit", "entry", "КАРАСАЙ", "2026-12-10"),
            (self.NEW, "", "exit", "КАРАСАЙ", "2026-12-10"),
            ("GONE", "exit", "exit", "КАРАСАЙ", "2026-12-09"),
            ("RETIRED", "entry", "entry", "КАРАСАЙ", "2026-12-01"),
            ("OLD_LIFT", "inner", "inner", "лифт 1", "2026-12-09"),
        ):
            SkudDevice.objects.create(
                serial=serial, role=role, suggested_role=suggested, area=area, last_seen=seen
            )

    def test_tally_devices_counts_first_and_last_per_staff_day(self):
        day = [
            {"devSn": "OUT1", "eventTime": "2026-12-10 18:00:00", "areaName": "КАРАСАЙ"},
            {"devSn": "IN1", "eventTime": "2026-12-10 08:00:00", "areaName": "КАРАСАЙ"},
            {"devSn": "LIFT", "eventTime": "2026-12-10 09:00:00", "areaName": "лифт 1"},
        ]
        devices: Dict[str, Dict[str, Any]] = {}
        tally_devices(day + [{"devSn": "IN1", "eventTime": "2026-12-10 08:01:00"}], [day], devices)
        self.assertEqual(
            devices["IN1"],
            {
                "events": 2,
                "staff_events": 1,
                "first": 1,
                "last": 0,
                "area": "КАРАСАЙ",
                "seen": "2026-12-10",
            },
        )
        self.assertEqual(devices["OUT1"]["last"], 1)
        self.assertEqual((devices["LIFT"]["first"], devices["LIFT"]["last"]), (0, 0))

    def test_suggest_role_tells_turnstiles_from_lifts(self):
        # Счётчики Карасай и лифта 1 за 03.11–12.12.2026.
        self.assertEqual(suggest_role(self._stats(3582, 1830, 135)), "entry")
        self.assertEqual(suggest_role(self._stats(4134, 80, 1670)), "exit")
        self.assertEqual(suggest_role(self._stats(9033, 309, 194, "лифт 1")), "inner")
        self.assertIsNone(suggest_role(self._stats(2, 2, 0)))  # мало данных

    def test_export_never_changes_role_only_hints(self):
        SkudDevice.objects.create(serial="SWAPPED", role="exit", suggested_role="exit")
        SkudDevice.objects.create(serial="LIFT", role="bridge_exit")
        self.assertEqual(
            record_devices(self._devices()), ["BDY1244900009", "IN1", "OUT1", "SWAPPED"]
        )
        roles = dict(SkudDevice.objects.values_list("serial", "role"))
        self.assertEqual(roles.pop("SWAPPED"), "exit")
        self.assertEqual(roles.pop("LIFT"), "bridge_exit")
        self.assertEqual(set(roles.values()), {""})  # новые ждут решения человека
        self.assertEqual(SkudDevice.objects.get(serial="SWAPPED").suggested_role, "entry")
        self.assertEqual(record_devices(self._devices()), [])  # та же подсказка не повторяется

    def test_busy_turnstile_is_not_suggested_as_inner(self):
        # CN3R230260010 за 21.12.2026: первый или последний проход в 29% случаев.
        self.assertEqual(suggest_role(self._stats(865, 240, 15)), "entry")

    def test_refetch_of_history_keeps_newer_hint(self):
        SkudDevice.objects.create(
            serial="SWAPPED", role="exit", suggested_role="exit", last_seen="2026-12-11"
        )
        self.assertNotIn("SWAPPED", record_devices(self._devices()))
        self.assertEqual(SkudDevice.objects.get(serial="SWAPPED").suggested_role, "exit")

    def test_only_assigned_turnstiles_count(self):
        rules = DeviceRules.from_roles({"IN": "entry", "OUT": "exit", "NEW": ""})
        day = [
            {"devSn": "NEW", "eventTime": "2026-12-09 09:00:00", "areaName": "КАРАСАЙ"},
            {"devSn": "IN", "eventTime": "2026-12-09 10:18:00", "areaName": "КАРАСАЙ"},
            {"devSn": "OUT", "eventTime": "2026-12-09 14:00:00", "areaName": "КАРАСАЙ"},
        ]
        report = compute_day(day, rules).variants["turnstile"]
        self.assertEqual(report["first_in"].strftime("%H:%M"), "10:18")
        self.assertEqual(report["effective_work_seconds"], 13320)

    def test_settings_are_readable_inside_event_loop(self):
        conf.clear()
        self.addCleanup(conf.clear)

        async def read():
            return conf.ATTENDANCE_REPEAT_TAP_SECONDS

        self.assertEqual(asyncio.run(read()), 120)

    def test_admin_pages_open_and_save(self):
        admin = User.objects.create_superuser("root", "root@example.com", "x")
        self.client.force_login(admin)
        self._store_devices()
        for name in ("attendancesettings", "facesettings", "systemsettings"):
            page = self.client.get(reverse(f"admin:monitoring_app_{name}_changelist"), follow=True)
            self.assertEqual(page.status_code, 200, name)
            form = page.context["adminform"].form
            data = {k: v for k, v in form.initial.items() if v is not False}
            shown = {f for _, o in page.context["adminform"].fieldsets for f in o["fields"]}
            shown = {x for f in shown for x in (f if isinstance(f, tuple) else (f,))}
            self.assertEqual(shown, set(form.fields), name)  # ни одно поле не потеряно
            if name == "facesettings":
                data["face_verify_threshold"] = "0.61"
            url = page.redirect_chain[-1][0]
            self.assertEqual(self.client.post(url, data).status_code, 302, name)
        self.assertEqual(conf.FACE_VERIFY_THRESHOLD, 0.61)
        self.addCleanup(conf.clear)

        url = reverse("admin:monitoring_app_skuddevice_changelist")
        self.assertContains(self.client.get(url), "Похоже на")
        pk = SkudDevice.objects.get(serial="SWAPPED").pk
        self.client.post(url, {"action": "accept_hint", "_selected_action": [pk]})
        self.assertEqual(SkudDevice.objects.get(pk=pk).role, "entry")
        url = reverse("admin:monitoring_app_skuddevice_recalc")
        with patch("monitoring_app.tasks.refetch_attendance_days.delay") as delay:
            self.client.get(url)
            for start, end in (
                ("2026-12-10", "2026-12-01"),
                ("", ""),
                ("2026-01-01", "2026-12-01"),
            ):
                self.client.post(url, {"start": start, "end": end})
            delay.assert_not_called()
            self.client.post(url, {"start": "2026-12-01", "end": "2026-12-03"})
            delay.assert_called_once_with("2026-12-01", "2026-12-03")

    def test_single_and_bulk_role_changes_start_one_recalc(self):
        self.client.force_login(User.objects.create_superuser("root", "", "x"))
        self._store_devices()
        url = reverse("admin:monitoring_app_skuddevice_changelist")
        SkudDevice.objects.filter(serial="IN1").update(initial_role="entry")
        ids = list(SkudDevice.objects.values_list("pk", flat=True))
        for data in (
            {"action": "assign_inner", "_selected_action": ids},
            {"action": "restore_initial", "_selected_action": ids},
        ):
            cache.clear()
            with (
                patch("monitoring_app.tasks.refetch_attendance_days.apply_async") as run,
                self.captureOnCommitCallbacks(execute=True),
            ):
                self.client.post(url, data)
            run.assert_called_once()
        self.assertEqual(SkudDevice.objects.get(serial="IN1").role, "entry")
        self.assertEqual(SkudDevice.objects.get(serial="GONE").role, "inner")  # исходной нет

        cache.clear()
        with (
            patch("monitoring_app.tasks.refetch_attendance_days.apply_async") as run,
            self.captureOnCommitCallbacks(execute=True),
        ):
            record_devices(self._devices())  # подсказки пересчёт не запускают
        run.assert_not_called()

    def test_recalc_task_passes_dates_to_export(self):
        from monitoring_app.tasks import refetch_attendance_days

        target = "monitoring_app.attendance_fetcher.AsyncAttendanceFetcher.sync_range"
        with patch(target, new_callable=AsyncMock, return_value={"failed_chunks": []}) as sync:
            refetch_attendance_days("2026-12-01", "2026-12-03")
        self.assertEqual(sync.call_args.args[:2], (date(2026, 12, 1), date(2026, 12, 3)))

    def test_settings_saved_elsewhere_are_picked_up(self):
        from monitoring_app import conf as conf_module

        self.addCleanup(conf.clear)
        cache.clear()
        conf.clear()
        self.assertEqual(conf.FACE_VERIFY_THRESHOLD, 0.5)
        FaceSettings.objects.update_or_create(pk=1, defaults={"face_verify_threshold": 0.7})
        FaceSettings.objects.filter(pk=1).update(face_verify_threshold=0.8)  # другой процесс
        cache.set(conf_module.VERSION_KEY, "other-process")
        conf._checked_at = 0.0
        self.assertEqual(conf.FACE_VERIFY_THRESHOLD, 0.8)

    def test_voice_change_is_heard_at_once_and_only_known_voices_work(self):
        from monitoring_app import face_lab_tts

        cache.clear()
        self.client.force_login(User.objects.create_superuser("root", "", "x"))
        url = reverse("admin:monitoring_app_systemsettings_voice_preview")
        with patch.object(face_lab_tts, "_edge_tts_mp3", side_effect=lambda t, v: v.encode()):
            for voice in ("ru-RU-SvetlanaNeural", "ru-RU-DmitryNeural"):
                response = self.client.get(url, {"lang": "ru", "voice": voice})
                self.assertEqual(response.content, voice.encode())
            response = self.client.get(url, {"lang": "ru", "voice": "ru-RU-Unknown"})
            self.assertEqual(response.status_code, 400)

    def test_check_reports_changes_and_recently_silent_turnstiles(self):
        self._store_devices()
        issues = device_check.check_devices(self._summary())
        self.assertEqual(
            sorted((issue.kind, issue.sn) for issue in issues),
            [("new", self.NEW), ("silent", "GONE"), ("swap", "SWAPPED")],
        )

    def test_quiet_day_does_not_report_silent_devices(self):
        self._store_devices()
        quiet = {"IN1": self._stats(300, 90, 1), "OUT1": self._stats(300, 1, 90)}
        summary = {"devices": quiet, "source_date": "2026-12-10", "device_hints": []}
        self.assertEqual(device_check.check_devices(summary), [])

    def test_mask_keeps_serials_apart(self):
        others = {"CJKT195160026", "CJKT214260026", "BDY1244900009"}
        self.assertEqual(device_check.mask("BDY1244900009", others), "BDY…0009")
        self.assertEqual(device_check.mask("CJKT195160026", others), "CJK…160026")
        self.assertEqual(device_check.mask("CJKT214260026", others), "CJK…260026")
        self.assertEqual(device_check.mask("SHORT"), "…")

    def test_mail_goes_once_to_superusers_with_email_and_hides_serials(self):
        from django.core import mail

        User.objects.create_superuser("boss", "boss@example.com", "x")
        User.objects.create_superuser("nomail", "", "x")
        User.objects.create_user("staff", "staff@example.com", "x", is_staff=True)
        cache.clear()
        self._store_devices()
        summary = self._summary()

        self.assertTrue(device_check.notify_device_changes(summary))
        self.assertFalse(device_check.notify_device_changes(summary))
        self.assertFalse(device_check.notify_device_changes({**summary, "failed_chunks": ["x"]}))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["boss@example.com"])
        message = mail.outbox[0]
        html = str(message.alternatives[0][0])  # type: ignore[attr-defined]
        self.assertEqual(str(message.subject), "СКУД 10.12.2026: проверьте устройства (3)")
        self.assertIn(
            "Новые, без роли (1):\n1. BDY…0009, Карасай: похоже на выход", str(message.body)
        )
        self.assertIn("BDY…0009", html)
        self.assertIn("Новые, без роли", html)
        self.assertIn("#dbeafe", html)  # метка «выход»
        for part in (str(message.subject), str(message.body), html):
            self.assertNotIn(self.NEW, part)
            self.assertNotIn("—", part)
            self.assertNotIn("2026-12-10", part)
