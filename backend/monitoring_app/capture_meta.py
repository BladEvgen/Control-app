import base64
import binascii
import hashlib
import io
import math
import re
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from django.utils import timezone
from django.utils.dateparse import parse_datetime

CLOCK_SKEW_LIMIT_SECONDS = 120
POSITION_AGE_LIMIT_SECONDS = 120
GEO_JUMP_LIMIT_METERS = 1000
LOW_GEO_ACCURACY_METERS = 500
FROZEN_GPS_MIN_SAMPLES = 3
FROZEN_GPS_MAX_ACCURACY_METERS = 20
DEVTOOLS_GAP_PIXELS = 160
SHARED_DEVICE_LOOKBACK_DAYS = 60
SHARED_DEVICE_IDS_IGNORED = ("", "default", "communications")
STRING_LIMIT = 512
STATIC_FRAMES_MIN_SAMPLES = 4
EXIF_LIMIT_BYTES = 65536
EXIF_PREFIX = b"Exif\x00\x00"

VIRTUAL_CAMERA_RE = re.compile(
    r"obs|virtual|manycam|xsplit|snap camera|splitcam|vcam|e2esoft|droidcam|iriun|epoccam|"
    r"camo\b|youcam|webcamoid|camtwist|chromacam|nvidia broadcast|mmhmm|fake|v4l2loopback|"
    r"akvcam|unity video|logi capture|streamlabs",
    re.IGNORECASE,
)
EMULATOR_GPU_RE = re.compile(
    r"swiftshader|llvmpipe|softpipe|virtualbox|vmware|parallels|microsoft basic render|"
    r"bluestacks|android emulator|gpu emulation|virgl|qemu|hyper-v|mesa offscreen",
    re.IGNORECASE,
)
MOBILE_UA_RE = re.compile(r"android|iphone|ipad|ipod|mobile", re.IGNORECASE)
DESKTOP_PLATFORM_RE = re.compile(
    r"^(win32|win64|windows|macintel|macos|linux x86_64|x11)", re.IGNORECASE
)

LEVEL_HIGH = "high"
LEVEL_MEDIUM = "medium"
LEVEL_INFO = "info"
LEVEL_ORDER = {LEVEL_HIGH: 0, LEVEL_MEDIUM: 1, LEVEL_INFO: 2}

SIGNALS: dict[str, tuple[str, str]] = {
    "virtual_camera": (LEVEL_HIGH, "Фото снято виртуальной камерой, а не настоящей"),
    "automation": (LEVEL_HIGH, "Браузером управляла программа (webdriver)"),
    "device_clock_off": (
        LEVEL_HIGH,
        "Часы устройства расходятся с сервером больше чем на 2 минуты",
    ),
    "photo_shared": (LEVEL_HIGH, "Точно такое же фото есть в отметке другого человека"),
    "shared_device": (LEVEL_HIGH, "С этого же браузера и камеры отмечался другой человек"),
    "frozen_gps": (LEVEL_HIGH, "GPS не дрожит: несколько свежих замеров совпали до знака"),
    "test_mode": (LEVEL_HIGH, "Отметка из тестового режима журнала с зашитыми координатами"),
    "static_frames": (
        LEVEL_HIGH,
        "Кадры камеры в момент снимка не менялись ни на пиксель: подана неподвижная картинка "
        "(OBS или виртуальная камера), живая камера всегда шумит",
    ),
    "emulator_gpu": (LEVEL_MEDIUM, "Видеокарта эмулятора или виртуальной машины"),
    "emulated_mobile": (
        LEVEL_MEDIUM,
        "Браузер выдаёт себя за телефон, но устройство похоже на компьютер",
    ),
    "devtools_open": (LEVEL_MEDIUM, "Во время съёмки были открыты инструменты разработчика"),
    "photo_reused": (LEVEL_MEDIUM, "Точно такое же фото уже было у этого человека раньше"),
    "position_time_off": (
        LEVEL_MEDIUM,
        "Время геопозиции расходится с моментом запроса больше чем на 2 минуты",
    ),
    "geo_jump": (LEVEL_MEDIUM, "Геопозиция на странице камеры дальше 1 км от отправленной точки"),
    "ua_changed": (LEVEL_MEDIUM, "Браузер при выборе локации и при отправке фото разный"),
    "exif_model_mismatch": (
        LEVEL_MEDIUM,
        "Модель в EXIF снимка камеры не совпадает с моделью телефона, которую сообщил браузер",
    ),
    "virtual_camera_installed": (LEVEL_INFO, "В системе установлена виртуальная камера"),
    "low_geo_accuracy": (LEVEL_INFO, "Точность геопозиции хуже 500 м: похоже на компьютер без GPS"),
    "desktop_device": (LEVEL_INFO, "Отметка с компьютера, а не с телефона"),
}
SIGNAL_LABELS = {code: label for code, (_level, label) in SIGNALS.items()}
SIGNAL_LEVELS = {code: level for code, (level, _label) in SIGNALS.items()}


def _text(value: Any) -> Optional[str]:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip()
    return text[:STRING_LIMIT] or None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _integer(value: Any) -> Optional[int]:
    number = _number(value)
    return int(number) if number is not None else None


def _flag(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if value in (0, 1, "0", "1", "true", "false"):
        return str(value) in ("1", "true")
    return None


def _moment(value: Any) -> Optional[str]:
    text = _text(value)
    if not text:
        return None
    parsed = parse_datetime(text)
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed.isoformat()


Parser = Callable[[Any], Any]

SCHEMA: dict[str, dict[str, Parser]] = {
    "server": {"received_at": _moment, "ip": _text, "user_agent": _text},
    "location": {
        "log_id": _integer,
        "logged_at": _moment,
        "ip": _text,
        "user_agent": _text,
        "client_time": _moment,
        "position_time": _moment,
        "accuracy": _number,
        "altitude": _number,
        "altitude_accuracy": _number,
        "heading": _number,
        "speed": _number,
        "test_mode": _flag,
    },
    "photo": {
        "saved_at": _moment,
        "image_bytes": _integer,
        "image_width": _integer,
        "image_height": _integer,
    },
    "client": {
        "captured_at": _moment,
        "sent_at": _moment,
        "page_opened_at": _moment,
        "seconds_on_page": _number,
        "timezone": _text,
        "tz_offset_min": _integer,
        "locale": _text,
        "language": _text,
        "languages": _text,
        "user_agent": _text,
        "platform": _text,
        "ua_platform": _text,
        "ua_platform_version": _text,
        "ua_mobile": _flag,
        "ua_model": _text,
        "ua_architecture": _text,
        "ua_bitness": _text,
        "ua_brands": _text,
        "vendor": _text,
        "hardware_concurrency": _integer,
        "device_memory_gb": _number,
        "screen": _text,
        "screen_available": _text,
        "color_depth": _integer,
        "orientation": _text,
        "pixel_ratio": _number,
        "viewport": _text,
        "window_outer": _text,
        "devtools_gap_px": _integer,
        "touch_points": _integer,
        "pointer_coarse": _flag,
        "hover": _flag,
        "standalone": _flag,
        "webdriver": _flag,
        "cookies_enabled": _flag,
        "do_not_track": _text,
        "pdf_viewer": _flag,
        "plugins_count": _integer,
        "gpu_vendor": _text,
        "gpu_renderer": _text,
        "connection_type": _text,
        "connection_effective": _text,
        "connection_rtt_ms": _integer,
        "connection_downlink_mbps": _number,
        "save_data": _flag,
        "battery_level": _number,
        "battery_charging": _flag,
        "visibility_changes": _integer,
        "focus_losses": _integer,
        "capture_mode": _text,
        "camera_label": _text,
        "camera_device_id": _text,
        "camera_group_id": _text,
        "camera_facing": _text,
        "camera_width": _integer,
        "camera_height": _integer,
        "camera_aspect_ratio": _number,
        "frame_rate": _number,
        "resize_mode": _text,
        "camera_max_width": _integer,
        "camera_max_height": _integer,
        "camera_max_frame_rate": _number,
        "focus_mode": _text,
        "exposure_mode": _text,
        "white_balance_mode": _text,
        "zoom": _number,
        "torch_supported": _flag,
        "track_muted": _flag,
        "track_state": _text,
        "video_width": _integer,
        "video_height": _integer,
        "frames_total": _integer,
        "frames_dropped": _integer,
        "use_front": _flag,
        "video_inputs": _integer,
        "audio_inputs": _integer,
        "video_input_labels": _text,
        "geo_permission": _text,
        "camera_permission": _text,
        "geo_samples": _integer,
        "geo_distinct": _integer,
        "geo_spread_m": _number,
        "geo_latitude": _number,
        "geo_longitude": _number,
        "geo_accuracy_min": _number,
        "geo_accuracy_max": _number,
        "geo_time": _moment,
        "geo_error": _text,
        "frame_samples": _integer,
        "frame_identical": _integer,
        "frame_diff_mean": _number,
        "frame_interval_ms_mean": _number,
        "frame_interval_ms_std": _number,
        "still_status": _text,
        "model_hint": _text,
    },
}

EXIF_BASE_TAGS = {
    0x010F: "make",
    0x0110: "model",
    0x0131: "software",
    0x0132: "date_time",
    0x0112: "orientation",
}
EXIF_IFD_TAGS = {
    0x9003: "date_time_original",
    0x9011: "offset_time_original",
    0x9291: "subsec_time_original",
    0x829A: "exposure_time",
    0x829D: "f_number",
    0x8827: "iso",
    0x920A: "focal_length",
    0xA405: "focal_length_35mm",
    0x9209: "flash",
    0xA403: "white_balance",
    0xA434: "lens_model",
    0xA002: "image_width",
    0xA003: "image_height",
}

FIELD_TYPES: dict[Parser, str] = {
    _text: "string",
    _number: "number",
    _integer: "integer",
    _flag: "boolean",
    _moment: "date-time",
}


def normalize_capture_meta(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for group, fields in SCHEMA.items():
        source = raw.get(group)
        if not isinstance(source, dict):
            continue
        cleaned = {key: parse(source.get(key)) for key, parse in fields.items()}
        cleaned = {key: value for key, value in cleaned.items() if value is not None}
        if cleaned:
            result[group] = cleaned
    return result


def analyze_image(image_content: Optional[bytes]) -> dict[str, Any]:
    if not image_content:
        return {}
    analysis: dict[str, Any] = {
        "sha256": hashlib.sha256(image_content).hexdigest(),
        "bytes": len(image_content),
    }
    try:
        from PIL import Image, ImageStat

        with Image.open(io.BytesIO(image_content)) as image:
            analysis["format"] = image.format
            analysis["width"], analysis["height"] = image.size
            stat = ImageStat.Stat(image.convert("L"))
            analysis["luma_mean"] = round(stat.mean[0], 1)
            analysis["luma_std"] = round(stat.stddev[0], 1)
    except Exception:
        analysis["format"] = None
    return analysis


def _exif_value(value: Any) -> Any:
    if isinstance(value, tuple):
        value = value[0] if value else None
    if isinstance(value, bytes):
        return None
    if isinstance(value, str):
        return value.strip("\x00 ")[:STRING_LIMIT] or None
    if isinstance(value, int):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, 6) if math.isfinite(number) else None


def parse_exif(value: Any) -> dict[str, Any]:
    if not isinstance(value, str) or not value:
        return {}
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return {}
    if not raw.startswith(EXIF_PREFIX) or len(raw) > EXIF_LIMIT_BYTES:
        return {}
    try:
        from PIL import Image

        exif = Image.Exif()
        exif.load(raw)
        tags = {name: exif.get(tag) for tag, name in EXIF_BASE_TAGS.items()}
        ifd = exif.get_ifd(0x8769)
        tags.update({name: ifd.get(tag) for tag, name in EXIF_IFD_TAGS.items()})
    except Exception:
        return {}
    result = {name: _exif_value(item) for name, item in tags.items()}
    result = {name: item for name, item in result.items() if item is not None}
    if result:
        result["exif_bytes"] = len(raw)
    return result


def _as_datetime(value: Optional[str]) -> Optional[datetime]:
    return parse_datetime(value) if value else None


def _seconds_between(later: Optional[str], earlier: Optional[str]) -> Optional[int]:
    later_dt, earlier_dt = _as_datetime(later), _as_datetime(earlier)
    if later_dt is None or earlier_dt is None:
        return None
    return round((later_dt - earlier_dt).total_seconds())


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    half = (
        math.sin((phi2 - phi1) / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371000 * math.asin(math.sqrt(half))


def clock_skew_seconds(meta: dict[str, dict[str, Any]]) -> Optional[int]:
    client = meta.get("client", {})
    skew = _seconds_between(client.get("sent_at"), meta.get("server", {}).get("received_at"))
    if skew is None:
        skew = _seconds_between(client.get("captured_at"), meta.get("photo", {}).get("saved_at"))
    return skew


def order_signals(signals: list[str]) -> list[str]:
    unique = list(dict.fromkeys(signals))
    return sorted(unique, key=lambda code: LEVEL_ORDER.get(SIGNAL_LEVELS.get(code, LEVEL_INFO), 3))


def build_signals(
    meta: dict[str, dict[str, Any]],
    *,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
) -> list[str]:
    server = meta.get("server", {})
    location = meta.get("location", {})
    client = meta.get("client", {})
    signals: list[str] = []

    if VIRTUAL_CAMERA_RE.search(client.get("camera_label") or ""):
        signals.append("virtual_camera")
    elif VIRTUAL_CAMERA_RE.search(client.get("video_input_labels") or ""):
        signals.append("virtual_camera_installed")

    if client.get("webdriver"):
        signals.append("automation")

    skew = clock_skew_seconds(meta)
    if skew is not None and abs(skew) > CLOCK_SKEW_LIMIT_SECONDS:
        signals.append("device_clock_off")

    accuracy_max = client.get("geo_accuracy_max")
    if (
        (client.get("geo_samples") or 0) >= FROZEN_GPS_MIN_SAMPLES
        and client.get("geo_distinct") == 1
        and accuracy_max is not None
        and accuracy_max <= FROZEN_GPS_MAX_ACCURACY_METERS
        and client.get("geo_accuracy_min") == accuracy_max
    ):
        signals.append("frozen_gps")

    if location.get("test_mode"):
        signals.append("test_mode")

    frame_samples = client.get("frame_samples") or 0
    if (
        frame_samples >= STATIC_FRAMES_MIN_SAMPLES
        and client.get("frame_identical") == frame_samples - 1
    ):
        signals.append("static_frames")

    if EMULATOR_GPU_RE.search(client.get("gpu_renderer") or ""):
        signals.append("emulator_gpu")

    user_agent = server.get("user_agent") or client.get("user_agent") or ""
    platform = client.get("platform") or ""
    claims_mobile = bool(MOBILE_UA_RE.search(user_agent)) or client.get("ua_mobile") is True
    looks_desktop = client.get("touch_points") == 0 or bool(DESKTOP_PLATFORM_RE.search(platform))
    if claims_mobile and looks_desktop:
        signals.append("emulated_mobile")

    gap = client.get("devtools_gap_px")
    if (
        gap is not None
        and gap > DEVTOOLS_GAP_PIXELS
        and not claims_mobile
        and not client.get("touch_points")
    ):
        signals.append("devtools_open")

    position_age = _seconds_between(location.get("logged_at"), location.get("position_time"))
    if position_age is not None and abs(position_age) > POSITION_AGE_LIMIT_SECONDS:
        signals.append("position_time_off")

    geo_lat, geo_lon = client.get("geo_latitude"), client.get("geo_longitude")
    if (
        geo_lat is not None
        and geo_lon is not None
        and latitude is not None
        and longitude is not None
    ):
        distance = _distance_m(float(latitude), float(longitude), geo_lat, geo_lon)
        if distance > GEO_JUMP_LIMIT_METERS:
            signals.append("geo_jump")

    location_ua, send_ua = location.get("user_agent"), server.get("user_agent")
    if location_ua and send_ua and location_ua != send_ua:
        signals.append("ua_changed")

    exif_model = (meta.get("exif", {}).get("model") or "").strip().lower()
    browser_model = (client.get("ua_model") or "").strip().lower()
    if (
        exif_model
        and browser_model
        and exif_model not in browser_model
        and browser_model not in exif_model
    ):
        signals.append("exif_model_mismatch")

    accuracy = location.get("accuracy")
    if accuracy is not None and accuracy > LOW_GEO_ACCURACY_METERS:
        signals.append("low_geo_accuracy")

    if client.get("touch_points") == 0 and not claims_mobile:
        signals.append("desktop_device")

    return order_signals(signals)


def capture_meta_fields(
    raw: Any,
    *,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    image_content: Optional[bytes] = None,
) -> Optional[dict[str, Any]]:
    meta: dict[str, Any] = dict(normalize_capture_meta(raw))
    exif = parse_exif(raw.get("exif")) if isinstance(raw, dict) else {}
    if exif:
        meta["exif"] = exif
    analysis = analyze_image(image_content)
    if analysis:
        meta["analysis"] = analysis
    if not meta:
        return None
    client = meta.get("client", {})
    return {
        "data": meta,
        "signals": build_signals(meta, latitude=latitude, longitude=longitude),
        "clock_skew_seconds": clock_skew_seconds(meta),
        "send_ip": (meta.get("server", {}).get("ip") or "")[:64],
        "location_ip": (meta.get("location", {}).get("ip") or "")[:64],
        "device_id": (client.get("camera_device_id") or "")[:128],
        "photo_sha256": analysis.get("sha256", ""),
    }


def related_signals(
    *,
    staff_id: int,
    attendance_id: int,
    photo_sha256: str,
    device_id: str,
) -> list[str]:
    from monitoring_app.models import LessonAttendanceCaptureMeta

    signals: list[str] = []
    others = LessonAttendanceCaptureMeta.objects.exclude(attendance_id=attendance_id)
    if photo_sha256:
        same_photo = others.filter(photo_sha256=photo_sha256)
        if same_photo.exclude(attendance__staff_id=staff_id).exists():
            signals.append("photo_shared")
        if same_photo.filter(attendance__staff_id=staff_id).exists():
            signals.append("photo_reused")
    if device_id not in SHARED_DEVICE_IDS_IGNORED:
        since = timezone.now() - timedelta(days=SHARED_DEVICE_LOOKBACK_DAYS)
        if (
            others.filter(device_id=device_id, created_at__gte=since)
            .exclude(attendance__staff_id=staff_id)
            .exists()
        ):
            signals.append("shared_device")
    return signals


def capture_meta_payload(capture: Any) -> Optional[dict[str, Any]]:
    if capture is None:
        return None
    data = capture.data or {}
    if not (data.get("client") or data.get("server")):
        return None
    location = data.get("location", {})
    client = data.get("client", {})
    server = data.get("server", {})
    analysis = data.get("analysis", {})
    exif = data.get("exif", {})
    camera_size = (
        f"{client['camera_width']}x{client['camera_height']}"
        if client.get("camera_width") and client.get("camera_height")
        else None
    )
    return {
        "signals": list(capture.signals or []),
        "clockSkewSeconds": capture.clock_skew_seconds,
        "sendIp": capture.send_ip or None,
        "locationIp": capture.location_ip or None,
        "receivedAt": server.get("received_at"),
        "locationLoggedAt": location.get("logged_at"),
        "positionTime": location.get("position_time"),
        "deviceTime": client.get("sent_at") or client.get("captured_at"),
        "geoAccuracyM": location.get("accuracy"),
        "cameraGeoSamples": client.get("geo_samples"),
        "cameraGeoSpreadM": client.get("geo_spread_m"),
        "timezone": client.get("timezone"),
        "cameraLabel": client.get("camera_label"),
        "cameraSize": camera_size,
        "frameRate": client.get("frame_rate"),
        "deviceModel": client.get("ua_model"),
        "modelHint": client.get("model_hint"),
        "platform": client.get("ua_platform") or client.get("platform"),
        "platformVersion": client.get("ua_platform_version"),
        "browser": client.get("ua_brands"),
        "gpu": client.get("gpu_renderer"),
        "screen": client.get("screen"),
        "connection": client.get("connection_effective") or client.get("connection_type"),
        "userAgent": server.get("user_agent") or location.get("user_agent"),
        "touchPoints": client.get("touch_points"),
        "deviceId": capture.device_id or None,
        "photoSha256": capture.photo_sha256 or None,
        "photoSize": (
            f"{analysis['width']}x{analysis['height']}"
            if analysis.get("width") and analysis.get("height")
            else None
        ),
        "liveFrames": _live_frames_text(client),
        "stillStatus": client.get("still_status"),
        "exifCamera": " ".join(filter(None, [exif.get("make"), exif.get("model")])) or None,
        "exifTakenAt": _exif_taken_at(exif),
        "exifSettings": _exif_settings_text(exif),
        "exifSoftware": exif.get("software"),
    }


def _live_frames_text(client: dict[str, Any]) -> Optional[str]:
    samples = client.get("frame_samples")
    if not samples or samples < 2:
        return None
    pairs = samples - 1
    identical = client.get("frame_identical") or 0
    diff = client.get("frame_diff_mean")
    text = f"одинаковых пар кадров {identical} из {pairs}"
    return f"{text}, средняя разница {diff}" if diff is not None else text


def _exif_taken_at(exif: dict[str, Any]) -> Optional[str]:
    stamp = exif.get("date_time_original") or exif.get("date_time")
    if not stamp:
        return None
    text = stamp.replace(":", "-", 2)
    if exif.get("subsec_time_original"):
        text = f"{text}.{exif['subsec_time_original']}"
    return f"{text} {exif['offset_time_original']}" if exif.get("offset_time_original") else text


def _exif_settings_text(exif: dict[str, Any]) -> Optional[str]:
    parts: list[str] = []
    exposure = exif.get("exposure_time")
    if isinstance(exposure, (int, float)) and exposure > 0:
        parts.append(f"1/{round(1 / exposure)} с" if exposure < 1 else f"{exposure:g} с")
    if exif.get("f_number"):
        parts.append(f"f/{exif['f_number']:g}")
    if exif.get("iso"):
        parts.append(f"ISO {exif['iso']}")
    if exif.get("focal_length"):
        parts.append(f"{exif['focal_length']:g} мм")
    if exif.get("lens_model"):
        parts.append(str(exif["lens_model"]))
    return ", ".join(parts) or None
