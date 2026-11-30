import os
import time
import urllib.parse
from fastapi import APIRouter, Request

router = APIRouter(tags=["Health & Keepalive"])

_STARTED_AT = time.monotonic()


def _resolve_target_url(request: Request) -> str:
    configured_url = (
        os.environ.get("APP_BASE_URL", "").strip()
        or os.environ.get("RENDER_EXTERNAL_URL", "").strip()
        or os.environ.get("WEBSITE_HOSTNAME", "").strip()
        or os.environ.get("VERCEL_URL", "").strip()
    )
    if not configured_url:
        return ""
    if "://" not in configured_url:
        configured_url = f"https://{configured_url}"

    try:
        parsed_url = urllib.parse.urlsplit(configured_url)
        _ = parsed_url.port
    except ValueError:
        return ""
    if (
        parsed_url.scheme != "https"
        or not parsed_url.hostname
        or parsed_url.username
        or parsed_url.password
        or parsed_url.query
        or parsed_url.fragment
    ):
        return ""
    return f"{configured_url.rstrip('/')}/health"


@router.get("/health")
@router.get("/api/health")
def health_check(request: Request):
    uptime_sec = round(time.monotonic() - _STARTED_AT, 2)
    return {
        "status": "ok",
        "service": "quizbot",
        "uptime_sec": uptime_sec,
        "keepalive_url": _resolve_target_url(request) or None,
    }


@router.get("/health/cron-config")
@router.get("/api/health/cron-config")
def cron_config(request: Request):
    target_url = _resolve_target_url(request)
    parsed = urllib.parse.urlparse(target_url) if target_url else None
    return {
        "method": "GET",
        "url": target_url or None,
        "host": parsed.netloc if parsed else None,
        "recommended_interval_minutes": 10,
        "note": (
            "Use an external scheduler (such as cron-job.org or UptimeRobot) on this URL if periodic health checks are needed."
            if target_url
            else "Set APP_BASE_URL or a supported platform URL setting before configuring an external health-check schedule."
        ),
    }
