"""Activity store — tracks all scraped wallpapers with thumbnails."""
import json
from datetime import datetime
from pathlib import Path
from typing import Optional
from pydantic import BaseModel
from src.utils.paths import data_path
from src.utils.logging import setup_logging

logger = setup_logging("activity")

ACTIVITY_PATH = data_path("config", "activity.json")
THUMBNAIL_DIR = data_path("thumbnails")
DEFAULT_MAX_ENTRIES = 5000
DEFAULT_MAX_THUMBNAILS = 5000


def _max_entries() -> int:
    """Read max_entries from config (imported lazily to avoid circular imports)."""
    try:
        from src.storage.config_store import config_store
        return config_store.get("gallery", "max_entries", default=DEFAULT_MAX_ENTRIES)
    except Exception:
        return DEFAULT_MAX_ENTRIES


def _max_thumbnails() -> int:
    """Read max_thumbnails from config (imported lazily to avoid circular imports)."""
    try:
        from src.storage.config_store import config_store
        return config_store.get("gallery", "max_thumbnails", default=DEFAULT_MAX_THUMBNAILS)
    except Exception:
        return DEFAULT_MAX_THUMBNAILS


class ActivityEntry(BaseModel):
    id: str
    timestamp: str
    source_id: str
    source_name: str
    job_id: str
    thumbnail_path: str
    title: str
    alt_text: str
    tags: str
    width: int
    height: int
    aspect_ratio: str
    is_mobile: bool
    img_url: str
    img_hash: str
    baserow_row_id: Optional[int] = None
    file_size_kb: int = 0
    status: str = "uploaded"
    error_message: str = ""


class ActivityStore:
    """Manages activity log and thumbnails."""

    def __init__(self):
        self._entries: list[dict] = []
        self._total_processed: int = 0
        self._loaded = False

    def load(self):
        """Load activity from disk."""
        try:
            if ACTIVITY_PATH.exists():
                with open(ACTIVITY_PATH, "r") as f:
                    data = json.load(f)
                # Backward compat: old format was a plain list
                if isinstance(data, list):
                    self._entries = data
                    self._total_processed = len(data)
                else:
                    self._entries = data.get("entries", [])
                    self._total_processed = data.get("total_processed", len(self._entries))
            else:
                self._entries = []
                self._total_processed = 0
            self._loaded = True
        except Exception as e:
            logger.warning(f"Failed to load activity: {e}")
            self._entries = []
            self._total_processed = 0
            self._loaded = True

    def save(self):
        """Save activity to disk."""
        try:
            ACTIVITY_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(ACTIVITY_PATH, "w") as f:
                json.dump({
                    "total_processed": self._total_processed,
                    "entries": self._entries,
                }, f, indent=1, default=str)
        except Exception as e:
            logger.error(f"Failed to save activity: {e}")

    def add_entry(self, entry: ActivityEntry):
        """Add an activity entry."""
        if not self._loaded:
            self.load()
        self._entries.insert(0, entry.model_dump())
        self._total_processed += 1
        # Prune if over max (reads limit from config)
        max_e = _max_entries()
        if len(self._entries) > max_e:
            self._entries = self._entries[:max_e]
        self.save()

    def get_recent(self, limit: int = 50, offset: int = 0,
                   exclude_status: str = "") -> list[dict]:
        """Get recent activity entries.

        When *exclude_status* is set (e.g. ``"duplicate"``), entries with
        that status are skipped so the gallery only shows actually-uploaded
        wallpapers by default.
        """
        if not self._loaded:
            self.load()
        if not exclude_status:
            return self._entries[offset:offset + limit]
        # Filter while respecting offset/limit
        results = []
        skipped = 0
        for entry in self._entries:
            if entry.get("status") == exclude_status:
                continue
            if skipped < offset:
                skipped += 1
                continue
            results.append(entry)
            if len(results) >= limit:
                break
        return results

    def get_by_source(self, source_id: str, limit: int = 50) -> list[dict]:
        """Get activity entries for a specific source."""
        if not self._loaded:
            self.load()
        return [e for e in self._entries if e.get("source_id") == source_id][:limit]

    def get_by_status(self, status: str, limit: int = 50) -> list[dict]:
        """Get activity entries by status."""
        if not self._loaded:
            self.load()
        return [e for e in self._entries if e.get("status") == status][:limit]

    def get_failures(self, limit: int = 200, offset: int = 0,
                     source_id: str = "", search: str = "") -> tuple[list[dict], int]:
        """Get failure entries with optional filtering. Returns (entries, total_count)."""
        if not self._loaded:
            self.load()
        errors = [e for e in self._entries if e.get("status") == "error"]
        if source_id:
            errors = [e for e in errors if e.get("source_id") == source_id]
        if search:
            q = search.lower()
            errors = [e for e in errors if
                      q in e.get("error_message", "").lower() or
                      q in e.get("img_url", "").lower() or
                      q in e.get("source_name", "").lower()]
        total = len(errors)
        return errors[offset:offset + limit], total

    def search(self, query: str, limit: int = 50) -> list[dict]:
        """Search activity entries by title or tags."""
        if not self._loaded:
            self.load()
        query_lower = query.lower()
        results = []
        for entry in self._entries:
            if (
                query_lower in entry.get("title", "").lower()
                or query_lower in entry.get("tags", "").lower()
                or query_lower in entry.get("source_name", "").lower()
            ):
                results.append(entry)
                if len(results) >= limit:
                    break
        return results

    def get_summary(self) -> dict:
        """Get summary statistics."""
        if not self._loaded:
            self.load()
        today = datetime.now().strftime("%Y-%m-%d")
        total = self._total_processed
        today_count = sum(1 for e in self._entries if e.get("timestamp", "").startswith(today))
        uploaded = sum(1 for e in self._entries if e.get("status") == "uploaded")
        upgraded = sum(1 for e in self._entries if e.get("status") == "upgraded")
        duplicates = sum(1 for e in self._entries if e.get("status") == "duplicate")
        errors = sum(1 for e in self._entries if e.get("status") == "error")

        # Per-source counts
        source_counts = {}
        for e in self._entries:
            sname = e.get("source_name", "Unknown")
            source_counts[sname] = source_counts.get(sname, 0) + 1

        return {
            "total": total,
            "today": today_count,
            "uploaded": uploaded,
            "upgraded": upgraded,
            "duplicates": duplicates,
            "errors": errors,
            "by_source": source_counts,
        }

    def prune(self, max_entries: int = None, max_thumbnails: int = None):
        """Prune old entries and orphaned thumbnails."""
        if not self._loaded:
            self.load()
        if max_entries is None:
            max_entries = _max_entries()
        if max_thumbnails is None:
            max_thumbnails = _max_thumbnails()

        # Prune entries
        if len(self._entries) > max_entries:
            self._entries = self._entries[:max_entries]
            self.save()

        # Prune thumbnails
        try:
            if not THUMBNAIL_DIR.exists():
                return
            referenced = {e.get("img_hash", "") for e in self._entries}
            thumbs = sorted(THUMBNAIL_DIR.glob("*.jpg"), key=lambda p: p.stat().st_mtime, reverse=True)
            if len(thumbs) > max_thumbnails:
                for thumb in thumbs[max_thumbnails:]:
                    hash_name = thumb.stem
                    if hash_name not in referenced:
                        thumb.unlink(missing_ok=True)
        except Exception as e:
            logger.warning(f"Thumbnail pruning error: {e}")

    @property
    def count(self) -> int:
        if not self._loaded:
            self.load()
        return len(self._entries)


# Singleton
activity_store = ActivityStore()
