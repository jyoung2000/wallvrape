"""Disk space monitoring — checks free space and guards against disk-full crashes."""
import shutil
from pathlib import Path
from src.utils.paths import get_data_dir

# Minimum free space thresholds (in MB)
MIN_FREE_MB_FOR_MODELS = 1500   # ~1.5 GB needed for BLIP + CLIP download
MIN_FREE_MB_FOR_SCRAPING = 200  # ~200 MB buffer for downloads + temp files + logs
MIN_FREE_MB_WARNING = 500       # Warn at startup below this


def get_free_space_mb(path: str = "") -> float:
    """Return free disk space in MB for the filesystem containing *path*.

    Defaults to the resolved data directory.  Returns 0.0 on any error
    (better to be cautious than crash).
    """
    try:
        if not path:
            path = str(get_data_dir())
        usage = shutil.disk_usage(path)
        return usage.free / (1024 * 1024)
    except Exception:
        return 0.0


def get_disk_usage_summary(path: str = "") -> dict:
    """Return a dict with total, used, free (all in MB) plus percentage used."""
    try:
        if not path:
            path = str(get_data_dir())
        usage = shutil.disk_usage(path)
        total_mb = usage.total / (1024 * 1024)
        used_mb = usage.used / (1024 * 1024)
        free_mb = usage.free / (1024 * 1024)
        return {
            "total_mb": round(total_mb, 1),
            "used_mb": round(used_mb, 1),
            "free_mb": round(free_mb, 1),
            "percent_used": round((used_mb / total_mb) * 100, 1) if total_mb > 0 else 0.0,
        }
    except Exception:
        return {"total_mb": 0, "used_mb": 0, "free_mb": 0, "percent_used": 0}


def has_space_for_models() -> bool:
    """Return True if there's enough free space to download AI models."""
    return get_free_space_mb() >= MIN_FREE_MB_FOR_MODELS


def has_space_for_scraping() -> bool:
    """Return True if there's enough free space for scraping operations."""
    return get_free_space_mb() >= MIN_FREE_MB_FOR_SCRAPING


def check_disk_space_warnings() -> list[str]:
    """Return a list of warning messages about disk space (empty if OK)."""
    warnings = []
    free_mb = get_free_space_mb()

    if free_mb <= 0:
        warnings.append("Could not determine free disk space")
    elif free_mb < MIN_FREE_MB_FOR_SCRAPING:
        warnings.append(
            f"CRITICAL: Only {free_mb:.0f} MB free — scraping and logging will "
            f"fail. Free at least {MIN_FREE_MB_FOR_SCRAPING} MB."
        )
    elif free_mb < MIN_FREE_MB_WARNING:
        warnings.append(
            f"Low disk space: {free_mb:.0f} MB free. Consider freeing space "
            f"to avoid scraping failures."
        )

    if free_mb < MIN_FREE_MB_FOR_MODELS:
        warnings.append(
            f"Not enough space for AI model downloads ({free_mb:.0f} MB free, "
            f"need ~{MIN_FREE_MB_FOR_MODELS} MB). Local BLIP/CLIP will be skipped."
        )

    return warnings
