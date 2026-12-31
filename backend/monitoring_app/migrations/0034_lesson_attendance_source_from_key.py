from django.db import migrations, models

DOT = "dot.medkrmu.kz"
COMMANDER = "commander.medkrmu.kz"


def fill_sources(apps, schema_editor):
    APIKey = apps.get_model("monitoring_app", "APIKey")
    LessonAttendance = apps.get_model("monitoring_app", "LessonAttendance")
    APIKey.objects.filter(key_name__in=("Dot", "DOT Krmu")).update(domain=DOT)
    APIKey.objects.filter(key_name="Commander API").update(domain=COMMANDER)
    LessonAttendance.objects.filter(source="commander").update(source=COMMANDER)
    # С 10.11.2026 логи nginx подтверждают, что отметки слал только dot; раньше — неизвестно.
    LessonAttendance.objects.filter(source="", date_at__gte="2026-11-10").update(source=DOT)


class Migration(migrations.Migration):

    dependencies = [
        ("monitoring_app", "0033_lesson_attendance_source"),
    ]

    operations = [
        migrations.AddField(
            model_name="apikey",
            name="domain",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Чей это ключ, например dot.medkrmu.kz. Пишется в «Источник» отметок.",
                max_length=63,
                verbose_name="Домен системы",
            ),
        ),
        migrations.AddField(
            model_name="apikey",
            name="known_ips",
            field=models.CharField(
                blank=True,
                default="127.0.0.1",
                help_text="Через запятую. 127.0.0.1 — система на этом же сервере. "
                "Отметка с другого IP получит источник «IP …».",
                max_length=255,
                verbose_name="Известные IP",
            ),
        ),
        migrations.AlterField(
            model_name="lessonattendance",
            name="source",
            field=models.CharField(
                blank=True,
                db_index=True,
                default="",
                help_text="Домен системы по её API-ключу. «IP …» — запрос с незнакомого адреса. "
                "Пусто — источник не записан.",
                max_length=63,
                verbose_name="Источник",
            ),
        ),
        migrations.RunPython(fill_sources, migrations.RunPython.noop),
    ]
