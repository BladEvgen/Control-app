import hashlib
import logging
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, NamedTuple, Tuple

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.mail import send_mail
from django.template.loader import render_to_string

from monitoring_app.attendance_fetcher import TURNSTILE_ROLES
from monitoring_app.models import SkudDevice
from monitoring_app.utils import ATTENDANCE_BUILDING_LABELS, resolve_area_family

logger = logging.getLogger(__name__)

MIN_DAY_EVENTS = 5000
SILENT_DAYS = 7
RESEND_SECONDS = 7 * 24 * 3600

SIDE_TEXT = {"entry": "вход", "exit": "выход", "inner": "внутреннее"}

SECTIONS = (
    ("swap", "Роль стоит проверить", "проверить", "warn"),
    ("new", "Новые, без роли", "новые", "exit"),
    ("silent", "Молчат весь день", "молчат", "danger"),
)


TONES = {
    "entry": ("#dcfce7", "#14532d"),
    "exit": ("#dbeafe", "#1e3a8a"),
    "inner": ("#e2e8f0", "#334155"),
    "warn": ("#fef3c7", "#78350f"),
    "danger": ("#fee2e2", "#7f1d1d"),
}


class Issue(NamedTuple):
    kind: str
    sn: str
    building: str
    status: str
    tone: str


def mask(sn: str, others: Iterable[str] = ()) -> str:
    """Начало и конец серийника; конец удлиняется, пока не отличит его от others
    (CJKT195160026 и CJKT214260026 оба кончаются на 0026)."""
    tails = [o for o in others if o != sn]
    n = 4
    while n < len(sn) - 3 and any(o.endswith(sn[-n:]) for o in tails):
        n += 1
    return f"{sn[:3]}…{sn[-n:]}" if len(sn) > n + 3 else "…"


def _building(area: str) -> str:
    family = resolve_area_family(area) if area else None
    return ATTENDANCE_BUILDING_LABELS[family] if family else "здание не определено"


def check_devices(summary: Dict[str, Any]) -> List[Issue]:
    """Что стоит проверить человеку после выгрузки; роли не меняются. O(устройств).

    Новые подсказки — из summary["device_hints"]. Молчащие — турникеты, которые были видны
    за последние SILENT_DAYS дней, а в людный день пропали; снятые устройства перестают
    попадать в письмо сами, через SILENT_DAYS дней.
    """
    issues = []
    for device in SkudDevice.objects.filter(serial__in=summary.get("device_hints") or []):
        hint = f"похоже на {SIDE_TEXT[device.suggested_role]}"
        if device.role:
            hint = f"назначено {SIDE_TEXT[device.role]}, {hint}"
        issues.append(
            Issue(
                "swap" if device.role else "new",
                device.serial,
                _building(device.area),
                hint,
                "warn" if device.role else device.suggested_role,
            )
        )
    devices = summary.get("devices") or {}
    try:
        day = date.fromisoformat(summary.get("source_date", ""))
    except ValueError:
        return issues
    if sum(stats["events"] for stats in devices.values()) >= MIN_DAY_EVENTS:
        silent = SkudDevice.objects.filter(
            role__in=TURNSTILE_ROLES,
            last_seen__gte=day - timedelta(days=SILENT_DAYS),
            last_seen__lt=day,
        ).exclude(serial__in=devices)
        issues += [
            Issue("silent", d.serial, _building(d.area), "нет событий", "danger") for d in silent
        ]
    return issues


def render_alert(
    issues: List[Issue], every_sn: Iterable[str], source_date: str
) -> Tuple[str, str, str]:
    """Тема, текст и HTML письма; серийники урезаны, дата в виде дд.мм.гггг."""
    every_sn = set(every_sn)
    try:
        day = date.fromisoformat(source_date).strftime("%d.%m.%Y")
    except ValueError:
        day = source_date
    sections = []
    for kind, title, label, tone in SECTIONS:
        rows = [
            {
                **issue._asdict(),
                "masked": mask(issue.sn, every_sn),
                "bg": TONES[issue.tone][0],
                "fg": TONES[issue.tone][1],
            }
            for issue in issues
            if issue.kind == kind
        ]
        sections.append(
            {"title": title, "label": label, "count": len(rows), "fg": TONES[tone][1], "rows": rows}
        )
    subject = f"СКУД {day}: проверьте устройства ({len(issues)})"
    text_lines = [
        f"Проверьте устройства СКУД за {day}. Система ничего не меняла, роли назначаете вы."
    ]
    for section in sections:
        if section["rows"]:
            text_lines += ["", f"{section['title']} ({section['count']}):"]
            text_lines += [
                f"{n}. {r['masked']}, {r['building']}: {r['status']}"
                for n, r in enumerate(section["rows"], 1)
            ]
    text_lines += [
        "",
        "Назначить роль: админка, раздел «Устройства СКУД».",
    ]
    html = render_to_string(
        "emails/skud_devices.html",
        {"day": day, "total": len(issues), "sections": sections},
    )
    return subject, "\n".join(text_lines), html


def notify_device_changes(summary: Dict[str, Any]) -> bool:
    """Пишет активным суперпользователям с почтой, если устройства дня стоит проверить.

    Returns:
        True, если письмо отправлено.
    """
    devices = summary.get("devices")
    if not devices or summary.get("failed_chunks"):
        return False
    issues = check_devices(summary)
    if not issues:
        return False
    logger.warning(
        "SKUD devices need review: %s", [(i.kind, i.sn, i.building, i.status) for i in issues]
    )
    recipients = list(
        get_user_model()
        .objects.filter(is_superuser=True, is_active=True)
        .exclude(email="")
        .values_list("email", flat=True)
    )
    if not recipients:
        return False
    digest = hashlib.sha1("|".join(f"{i.kind}:{i.sn}" for i in issues).encode()).hexdigest()
    cache_key = f"skud_device_alert:{digest}"
    if not cache.add(cache_key, 1, RESEND_SECONDS):
        return False

    subject, text, html = render_alert(
        issues,
        devices.keys() | set(SkudDevice.objects.values_list("serial", flat=True)),
        summary.get("source_date", ""),
    )
    try:
        send_mail(subject, text, None, recipients, html_message=html)
    except Exception:
        cache.delete(cache_key)
        raise
    return True
