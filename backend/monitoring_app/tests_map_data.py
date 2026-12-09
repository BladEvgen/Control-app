import datetime

from django.test import TestCase
from django.utils import timezone

from monitoring_app import utils
from monitoring_app.models import (
    ChildDepartment,
    ClassLocation,
    LessonAttendance,
    Staff,
    StaffAttendance,
)

ABILAI_ADDRESS = "Проспект Абылай хана, 51/53"
CLINIC_ADDRESS = "Микрорайон Шугыла, 340а"


class GenerateMapDataTests(TestCase):
    def setUp(self):
        self.day = datetime.date(2026, 12, 2)
        department = ChildDepartment.objects.create(id="MAP-1", name="Map Group")
        self.staff = Staff.objects.create(
            pin="S8001S", name="Map", surname="Student", department=department
        )
        ClassLocation.objects.create(
            name="Абылай", address=ABILAI_ADDRESS, latitude=43.2389, longitude=76.8897
        )
        ClassLocation.objects.create(
            name="Поликлиника", address=CLINIC_ADDRESS, latitude=43.2143, longitude=76.7908
        )

    def _at(self, hour: int) -> datetime.datetime:
        return timezone.make_aware(
            datetime.datetime(self.day.year, self.day.month, self.day.day, hour)
        )

    def test_counts_people_in_turnstile_building_and_lesson_place(self):
        StaffAttendance.objects.create(
            staff=self.staff,
            date_at=self.day + datetime.timedelta(days=1),
            first_in=self._at(15),
            last_out=self._at(16),
            area_name_in="цос",
            area_name_out="цос",
        )
        for hour in (10, 12):
            LessonAttendance.objects.create(
                staff=self.staff,
                subject_name="Math",
                tutor_id=1,
                tutor="Tutor",
                first_in=self._at(hour),
                last_out=self._at(hour + 1),
                latitude=43.2143,
                longitude=76.7908,
                date_at=self.day,
            )

        result = utils.generate_map_data(ClassLocation.objects.all(), self.day)

        self.assertEqual(
            {row["address"]: row["employees"] for row in result},
            {ABILAI_ADDRESS: 1, CLINIC_ADDRESS: 1},
        )
