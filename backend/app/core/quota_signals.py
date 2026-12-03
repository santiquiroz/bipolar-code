"""
Detección de señales de cuota/auth/sobrecarga en respuestas HTTP y salidas de CLIs.
Compartido por el router (/v1) y el broker de delegación.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

SignalKind = Literal["rate_limit", "quota_exhausted", "auth", "overloaded", "network_error", "model_unavailable", "stalled"]


def _status_code(code: int) -> str:
    # un número suelto ("sequence":401, line 503) no es un código HTTP
    return rf"(?:\bhttp(?:/\d(?:\.\d)?)?|\bstatus(?:[ _-]?code)?|\berror|\bcode)\W{{0,3}}{code}\b"


RATE_LIMIT_RE = re.compile(rf"rate.?limit|{_status_code(429)}|too many requests|slow down", re.I)
EXHAUSTED_RE = re.compile(
    r"quota|usage limit|insufficient_quota|resource_exhausted|out of (?:ai )?credits"
    r"|credit balance (?:is )?too low|credit_balance_too_low|credits? (?:limit|exhausted)|weekly limit|hit your (?:[\w-]+ )?limit|limit reached|insufficient balance|free-models-per-day",
    re.I,
)
AUTH_RE = re.compile(
    rf"not (?:logged in|authenticated)|authentication required|invalid api key|{_status_code(401)}"
    r"|login required|unauthori[sz]ed|please (?:run|sign in)|missing_credential"
    r"|sign[_ -]?in[_ -]?required|sign in to \w+ to use|cannot find authorization|please authenticate",
    re.I,
)
OVERLOADED_RE = re.compile(rf"overloaded|{_status_code(529)}|{_status_code(503)}|service unavailable", re.I)
# Claude Code contra una pasarela (NVIDIA NIM) que corta el stream: "empty or malformed response", "N stream events received"
NETWORK_RE = re.compile(r"ENOTFOUND|ECONNRESET|ETIMEDOUT|Can't reach the API server|empty or malformed response|stream events received", re.I)
MODEL_UNAVAILABLE_RE = re.compile(
    r"No endpoints found|is not a valid model ID|model not found|is not available for free|is unavailable with junie lite-only access|model is not supported when using",
    re.I,
)
RETRY_AFTER_RE = re.compile(
    r"(?:retry.?after|try again in|resets? in)[:= ]*(\d+)\s*(h|hours?|m|min|minutes?|s|sec|seconds?)?",
    re.I,
)
# agy con el pool en 0 %: reintenta con backoff hasta --print-timeout y termina así.
AGY_INTERRUPTED_RE = re.compile(r"stream was interrupted", re.I)
RESET_CLOCK_RE = re.compile(r"resets?\s+(?:(mon|tue|wed|thu|fri|sat|sun)\w*\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.I)
RESET_EPOCH_RE = re.compile(r"\|(\d{9,11})\s*$")
# muse: "Your usage window resets at 2026-10-27T05:07:47Z"
RESET_ISO_RE = re.compile(r"resets?\s+(?:at\s+)?(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)", re.I)
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_UNIT_SECONDS = {"h": 3600, "m": 60, "s": 1}
TAIL_LINES = 40
SHORT_OUTPUT_CHARS = 400
EXCERPT_CHARS = 200


@dataclass(frozen=True)
class QuotaSignal:
    kind: SignalKind
    retry_after_s: Optional[int]
    excerpt: str


def parse_retry_after(text: str) -> Optional[int]:
    match = RETRY_AFTER_RE.search(text or "")
    if not match:
        return None
    amount = int(match.group(1))
    unit = (match.group(2) or "s")[0].lower()
    return amount * _UNIT_SECONDS.get(unit, 1)


def cooldown_from_header(value: Optional[str], default: int) -> int:
    if value and value.strip().isdigit():
        return max(30, min(3600, int(value.strip())))
    return default


def make_excerpt(text: str, limit: int = EXCERPT_CHARS) -> str:
    compact = " ".join((text or "").split())
    return compact[-limit:] if len(compact) > limit else compact


def _kind_for(text: str, status: Optional[int]) -> Optional[SignalKind]:
    if MODEL_UNAVAILABLE_RE.search(text):
        return "model_unavailable"
    if status == 401 or AUTH_RE.search(text):
        return "auth"
    if EXHAUSTED_RE.search(text):
        return "quota_exhausted"
    if status == 429 or RATE_LIMIT_RE.search(text):
        return "rate_limit"
    if status in (503, 529) or OVERLOADED_RE.search(text):
        return "overloaded"
    if NETWORK_RE.search(text):
        return "network_error"
    return None


def _clock_hour(hour: int, meridiem: Optional[str]) -> int:
    if not meridiem:
        return hour
    hour = hour % 12
    return hour + 12 if meridiem.lower() == "pm" else hour


def _next_occurrence(local_now: datetime, hour: int, minute: int, weekday: Optional[int]) -> datetime:
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if weekday is not None:
        candidate += timedelta(days=(weekday - local_now.weekday()) % 7)
    if candidate <= local_now:
        candidate += timedelta(days=7 if weekday is not None else 1)
    return candidate


def _parse_iso_reset(text: str) -> Optional[datetime]:
    match = RESET_ISO_RE.search(text)
    if not match:
        return None
    try:
        value = datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
    except ValueError:
        return None
    # sin zona: el CLI informa en UTC
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def parse_reset_at(text: str, now: datetime) -> Optional[datetime]:
    epoch = RESET_EPOCH_RE.search(text or "")
    if epoch:
        return datetime.fromtimestamp(int(epoch.group(1)), tz=timezone.utc)
    iso = _parse_iso_reset(text or "")
    if iso is not None:
        return iso
    match = RESET_CLOCK_RE.search(text or "")
    if not match:
        return None
    day, hour, minute, meridiem = match.groups()
    weekday = _WEEKDAYS.index(day.lower()[:3]) if day else None
    clock_hour, clock_minute = _clock_hour(int(hour), meridiem), int(minute or 0)
    if clock_hour > 23 or clock_minute > 59:
        return None
    local = _next_occurrence(now.astimezone(), clock_hour, clock_minute, weekday)
    return local.astimezone(timezone.utc)


def detect_signal(text: str, status: Optional[int] = None, now: Optional[datetime] = None) -> Optional[QuotaSignal]:
    text = text or ""
    kind = _kind_for(text, status)
    if kind is None:
        return None
    retry_after = parse_retry_after(text)
    if retry_after is None and kind == "quota_exhausted":
        retry_after = _seconds_until_reset(text, now or datetime.now(timezone.utc))
    return QuotaSignal(kind=kind, retry_after_s=retry_after, excerpt=make_excerpt(text))


def _seconds_until_reset(text: str, now: datetime) -> Optional[int]:
    reset = parse_reset_at(text, now)
    if reset is None:
        return None
    return max(60, int((reset - now).total_seconds()))


def _tail(text: str, lines: int = TAIL_LINES) -> str:
    return "\n".join((text or "").splitlines()[-lines:])


def signal_from_attempt(
    returncode: Optional[int],
    stdout: str,
    stderr: str,
    structured_error: bool = False,
) -> Optional[QuotaSignal]:
    """Solo mira el final de la salida y solo cuenta cuando el intento falló o la
    salida es corta: una tarea que HABLA de cuotas no debe envenenar la disponibilidad."""
    combined = _tail(stderr) + "\n" + _tail(stdout)
    total_len = len(stdout or "") + len(stderr or "")
    failed = bool(returncode) or structured_error or total_len < SHORT_OUTPUT_CHARS
    if not failed:
        return None
    if AGY_INTERRUPTED_RE.search(combined):
        return QuotaSignal(kind="quota_exhausted", retry_after_s=None, excerpt=make_excerpt(combined))
    return detect_signal(combined)
