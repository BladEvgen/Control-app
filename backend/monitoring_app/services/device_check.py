import hashlib
import logging
from datetime import date
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.mail import send_mail
from django.template.loader import render_to_string

from monitoring_app.utils import ATTENDANCE_BUILDING_LABELS, resolve_area_family

logger = logging.getLogger(__name__)

MIN_EVENTS_NEW = 30
MIN_DAY_EVENTS = 5000
MIN_VOTES = 20
DIRECTION_SHARE = 0.8
RESEND_SECONDS = 7 * 24 * 3600

SIDE_TEXT = {"entry": "вход", "exit": "выход", None: "внутреннее"}

SECTIONS = (
    ("swap", "Направление не совпадает", "направление", "warn"),
    ("new", "Новые устройства", "новые", "exit"),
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


def direction(stats: Dict[str, Any]) -> Optional[str]:
    """'entry', 'exit' или None (мало данных или внутреннее устройство)."""
    votes = stats["first"] + stats["last"]
    if votes < MIN_VOTES:
        return None
    share = stats["first"] / votes
    return "entry" if share >= DIRECTION_SHARE else "exit" if share <= 1 - DIRECTION_SHARE else None


def mask(sn: str, others: Iterable[str] = ()) -> str:
    """Начало и конец серийника; конец удлиняется, пока не отличит его от others
    (CJKT195160026 и CJKT214260026 оба кончаются на 0026)."""
    tails = [o for o in others if o != sn]
    n = 4
    while n < len(sn) - 3 and any(o.endswith(sn[-n:]) for o in tails):
        n += 1
    return f"{sn[:3]}…{sn[-n:]}" if len(sn) > n + 3 else "…"


def _pool_buildings() -> Dict[str, str]:
    """devSn → название здания из ATTENDANCE_API_TERMINAL_POOLS (ключи — коды зданий)."""
    pools = getattr(settings, "ATTENDANCE_API_TERMINAL_POOLS", {}) or {}
    return {
        str(t["devSn"]): ATTENDANCE_BUILDING_LABELS.get(str(code), str(code))
        for code, pool in pools.items()
        if isinstance(pool, dict)
        for terminals in pool.values()
        if isinstance(terminals, list)
        for t in terminals
        if isinstance(t, dict) and t.get("devSn")
    }


def _known_sns(pool: Dict[str, str]) -> set:
    """Все devSn из настроек устройств и пулов терминалов."""
    return (
        set(settings.ATTENDANCE_EXIT_DEVICE_SNS)
        | set(settings.ATTENDANCE_TURNSTILE_DEVICE_SNS)
        | set(settings.ATTENDANCE_AMBIGUOUS_EXIT_DEVICE_SNS)
        | set(settings.ATTENDANCE_REENTRY_DEVICE_SNS)
        | pool.keys()
    )


def check_devices(devices: Dict[str, Dict[str, Any]]) -> Tuple[List[Issue], List[str], List[str]]:
    """Сверяет устройства дня (summary["devices"]) с настройками. O(устройств).

    Returns:
        (проблемы, предлагаемый ATTENDANCE_EXIT_DEVICE_SNS,
        предлагаемый ATTENDANCE_TURNSTILE_DEVICE_SNS).
    """
    exit_sns = set(settings.ATTENDANCE_EXIT_DEVICE_SNS)
    turnstile_sns = set(settings.ATTENDANCE_TURNSTILE_DEVICE_SNS)
    ambiguous = set(settings.ATTENDANCE_AMBIGUOUS_EXIT_DEVICE_SNS)
    pool = _pool_buildings()
    known = _known_sns(pool)

    def building(sn: str, stats: Optional[Dict[str, Any]] = None) -> str:
        family = resolve_area_family(stats.get("area")) if stats else None
        return (
            ATTENDANCE_BUILDING_LABELS[family] if family else pool.get(sn, "здание не определено")
        )

    issues: List[Issue] = []
    for sn, stats in sorted(devices.items()):
        side = direction(stats)
        if sn not in known:
            if stats["events"] < MIN_EVENTS_NEW:
                continue
            issues.append(Issue("new", sn, building(sn, stats), SIDE_TEXT[side], side or "inner"))
            if side:
                turnstile_sns.add(sn)
            if side == "exit":
                exit_sns.add(sn)
        elif side == "entry" and sn in exit_sns and sn not in ambiguous:
            issues.append(Issue("swap", sn, building(sn, stats), "вход, настроен выходом", "warn"))
            exit_sns.discard(sn)
        elif side == "exit" and sn in turnstile_sns and sn not in exit_sns:
            issues.append(Issue("swap", sn, building(sn, stats), "выход, настроен входом", "warn"))
            exit_sns.add(sn)

    if sum(stats["events"] for stats in devices.values()) >= MIN_DAY_EVENTS:
        for sn in sorted(known - devices.keys()):
            issues.append(Issue("silent", sn, building(sn), "нет событий", "danger"))
            exit_sns.discard(sn)
            turnstile_sns.discard(sn)
    return issues, sorted(exit_sns), sorted(turnstile_sns)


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
    subject = f"СКУД {day}: изменились устройства ({len(issues)})"
    text_lines = [f"Устройства СКУД за {day} не совпадают с настройками."]
    for section in sections:
        if section["rows"]:
            text_lines += ["", f"{section['title']} ({section['count']}):"]
            text_lines += [
                f"{n}. {r['masked']}, {r['building']}: {r['status']}"
                for n, r in enumerate(section["rows"], 1)
            ]
    text_lines += [
        "",
        "Готовые строки .env лежат в логе сервера: logs/app.log, строка",
        "«SKUD devices differ from settings».",
    ]
    html = render_to_string(
        "emails/skud_devices.html",
        {"day": day, "total": len(issues), "sections": sections},
    )
    return subject, "\n".join(text_lines), html


def notify_device_changes(summary: Dict[str, Any]) -> bool:
    """Пишет активным суперпользователям с почтой, если устройства дня расходятся с настройками.

    Returns:
        True, если письмо отправлено.
    """
    devices = summary.get("devices")
    if not devices or summary.get("failed_chunks"):
        return False
    issues, exit_sns, turnstile_sns = check_devices(devices)
    if not issues:
        return False
    logger.warning(
        "SKUD devices differ from settings: %s\nATTENDANCE_EXIT_DEVICE_SNS = %s\n"
        "ATTENDANCE_TURNSTILE_DEVICE_SNS = %s",
        [(i.kind, i.sn, i.building, i.status) for i in issues],
        ",".join(exit_sns),
        ",".join(turnstile_sns),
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
        issues, devices.keys() | _known_sns(_pool_buildings()), summary.get("source_date", "")
    )
    try:
        send_mail(subject, text, None, recipients, html_message=html)
    except Exception:
        cache.delete(cache_key)
        raise
    return True
