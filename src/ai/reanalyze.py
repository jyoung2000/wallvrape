"""Wallpaper reanalysis — re-run AI captioning on existing Baserow wallpapers.

Iterates all rows, downloads each image via the Baserow file URL,
runs the current AI model (cloud or BLIP) to regenerate title, alt text,
and tags, then updates the Baserow row.
"""
import asyncio
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx
from src.storage.baserow import BaserowClient
from src.storage.config_store import config_store
from src.utils.logging import setup_logging

logger = setup_logging("reanalyze")

# Page size for iterating Baserow rows
_PAGE_SIZE = 50


class ReanalysisJob:
    """Tracks progress of a wallpaper reanalysis run."""

    def __init__(self):
        self.id: str = ""
        self.status: str = "idle"  # idle, running, stopping, completed, error
        self.total: int = 0
        self.processed: int = 0
        self.updated: int = 0
        self.skipped: int = 0
        self.errors: int = 0
        self.progress: float = 0.0
        self.current_title: str = ""
        self.started_at: Optional[str] = None
        self.completed_at: Optional[str] = None
        self.log: list[str] = []
        self._stop_event = asyncio.Event()

    def _add_log(self, msg: str):
        self.log.append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")
        # Keep last 200 entries
        if len(self.log) > 200:
            self.log = self.log[-200:]

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "status": self.status,
            "total": self.total,
            "processed": self.processed,
            "updated": self.updated,
            "skipped": self.skipped,
            "errors": self.errors,
            "progress": self.progress,
            "current_title": self.current_title,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "log": self.log[-50:],
        }

    def stop(self):
        self._stop_event.set()

    @property
    def should_stop(self) -> bool:
        return self._stop_event.is_set()


class ReanalysisEngine:
    """Manages wallpaper reanalysis jobs."""

    def __init__(self):
        self._job: Optional[ReanalysisJob] = None

    @property
    def is_running(self) -> bool:
        return self._job is not None and self._job.status == "running"

    @property
    def current_job(self) -> Optional[dict]:
        if self._job is None:
            return None
        return self._job.to_dict()

    def stop(self):
        if self._job and self._job.status == "running":
            self._job.stop()
            self._job.status = "stopping"
            self._job._add_log("Stop requested by user")

    async def run(self):
        """Run the reanalysis job — iterate all Baserow wallpapers and re-caption."""
        from src.ai.provider import cloud_ai
        from src.scraper.engine import scraper_engine

        job = ReanalysisJob()
        job.id = uuid.uuid4().hex[:12]
        job.status = "running"
        job.started_at = datetime.now().isoformat()
        self._job = job

        # Get Baserow config
        cfg = config_store.get_section("baserow")
        if not (cfg.get("api_url") and cfg.get("api_token") and cfg.get("table_id")):
            job.status = "error"
            job._add_log("Baserow not configured")
            return

        # Check AI is available
        ai_cfg = config_store.get_section("ai")
        use_cloud = (
            ai_cfg.get("cloud_enabled")
            and ai_cfg.get("cloud_provider")
            and ai_cfg.get("cloud_api_key")
        )
        has_local = scraper_engine.captioner.is_available

        if not use_cloud and not has_local:
            job.status = "error"
            job._add_log("No AI model available — configure a cloud provider or wait for BLIP to load")
            return

        provider = ai_cfg.get("cloud_provider", "")
        api_key = ai_cfg.get("cloud_api_key", "")
        model = ai_cfg.get("cloud_model", "")

        field_mapping = cfg.get("field_mapping", {})

        client = BaserowClient(
            api_url=cfg.get("api_url", ""),
            api_token=cfg.get("api_token", ""),
            table_id=cfg.get("table_id", 0),
        )
        client.field_mapping = field_mapping

        # Field names in Baserow
        title_field = field_mapping.get("wallpaperTitle", "wallpaperTitle")
        alt_field = field_mapping.get("altText", "Alt Text")
        tags_field = field_mapping.get("categoryTags", "CategoryTags")
        file_field = field_mapping.get("imageFile", "imageFile")
        score_field = field_mapping.get("reportScore", "Report Score")

        try:
            # First pass: count total rows
            probe = await client.list_rows(page=1, size=1)
            job.total = probe.get("count", 0)
            if job.total == 0:
                job.status = "completed"
                job._add_log("No wallpapers found in Baserow")
                job.completed_at = datetime.now().isoformat()
                return

            job._add_log(f"Starting reanalysis of {job.total} wallpapers")
            if use_cloud:
                job._add_log(f"Using cloud AI: {provider} ({model or 'default'})")
            else:
                job._add_log("Using local BLIP model")

            page = 1
            while True:
                if job.should_stop:
                    job.status = "completed"
                    job._add_log(f"Stopped by user after {job.processed}/{job.total}")
                    break

                data = await client.list_rows(page=page, size=_PAGE_SIZE)
                rows = data.get("results", [])
                if not rows:
                    break

                for row in rows:
                    if job.should_stop:
                        break

                    row_id = row.get("id")
                    old_title = row.get(title_field, "") or ""
                    job.current_title = old_title or f"Row #{row_id}"

                    # Get image file URL
                    file_data = row.get(file_field)
                    if not file_data or not isinstance(file_data, list) or len(file_data) == 0:
                        job.skipped += 1
                        job.processed += 1
                        job.progress = round(job.processed / job.total * 100, 1)
                        job._add_log(f"Skipped #{row_id} — no image file")
                        continue

                    file_obj = file_data[0]
                    img_url = self._resolve_image_url(file_obj, cfg.get("api_url", ""))
                    if not img_url:
                        job.skipped += 1
                        job.processed += 1
                        job.progress = round(job.processed / job.total * 100, 1)
                        job._add_log(f"Skipped #{row_id} — no image URL")
                        continue

                    # Download image to temp file
                    temp_path = None
                    try:
                        temp_path = await self._download_image(
                            img_url, cfg.get("api_token", "")
                        )
                        if not temp_path:
                            job.skipped += 1
                            job.processed += 1
                            job.progress = round(job.processed / job.total * 100, 1)
                            job._add_log(f"Skipped #{row_id} — download failed")
                            continue

                        # Run AI captioning
                        new_title, new_alt, new_tags = "", "", ""
                        new_score: Optional[int] = None
                        if use_cloud:
                            new_title, new_alt, new_tags, new_score = await cloud_ai.caption(
                                provider=provider,
                                api_key=api_key,
                                image_path=temp_path,
                                model=model,
                            )
                        elif has_local:
                            new_title, new_alt, new_tags, new_score = await scraper_engine.captioner.caption(
                                image_path=temp_path,
                            )

                        if not new_title and not new_alt and not new_tags:
                            job.skipped += 1
                            job.processed += 1
                            job.progress = round(job.processed / job.total * 100, 1)
                            job._add_log(f"Skipped #{row_id} — AI returned empty results")
                            continue

                        # Update Baserow row
                        update_data = {}
                        if new_title:
                            update_data[title_field] = new_title
                        if new_alt:
                            update_data[alt_field] = new_alt
                        if new_tags:
                            update_data[tags_field] = new_tags
                        if new_score is not None:
                            update_data[score_field] = new_score

                        if update_data:
                            result = await client.update_row(row_id, update_data)
                            if result:
                                job.updated += 1
                                change_note = f"'{old_title}' → '{new_title}'" if new_title else "updated"
                                job._add_log(f"Updated #{row_id}: {change_note}")
                            else:
                                job.errors += 1
                                job._add_log(f"Error #{row_id} — Baserow update failed")
                        else:
                            job.skipped += 1

                    except Exception as e:
                        job.errors += 1
                        job._add_log(f"Error #{row_id}: {str(e)[:100]}")
                        logger.warning(f"Reanalysis error for row {row_id}: {e}")
                    finally:
                        if temp_path and temp_path.exists():
                            try:
                                temp_path.unlink()
                            except Exception:
                                pass

                    job.processed += 1
                    job.progress = round(job.processed / job.total * 100, 1)

                # Move to next page
                if not data.get("next"):
                    break
                page += 1

            if job.status == "running":
                job.status = "completed"
            job.completed_at = datetime.now().isoformat()
            job._add_log(
                f"Reanalysis complete: {job.updated} updated, "
                f"{job.skipped} skipped, {job.errors} errors "
                f"out of {job.total} total"
            )
            logger.info(
                f"Reanalysis finished: {job.updated}/{job.total} updated, "
                f"{job.errors} errors"
            )

        except Exception as e:
            job.status = "error"
            job._add_log(f"Fatal error: {str(e)[:200]}")
            logger.error(f"Reanalysis failed: {e}", exc_info=True)
        finally:
            await client.close()

    def _resolve_image_url(self, file_obj: dict, api_url: str) -> str:
        """Extract a downloadable URL from a Baserow file object."""
        url = file_obj.get("url", "")
        if not url and file_obj.get("name"):
            url = f"/media/user_files/{file_obj['name']}"
        if url and url.startswith("/"):
            url = api_url.rstrip("/") + url
        # Fix internal Docker hostnames — replace with the configured api_url
        if url and api_url:
            try:
                from urllib.parse import urlparse
                url_parsed = urlparse(url)
                api_parsed = urlparse(api_url)
                if url_parsed.netloc != api_parsed.netloc:
                    url = api_parsed.scheme + "://" + api_parsed.netloc + url_parsed.path
            except Exception:
                pass
        return url

    async def _download_image(self, url: str, api_token: str) -> Optional[Path]:
        """Download an image from Baserow to a temp file."""
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                follow_redirects=True,
                headers={"Authorization": f"Token {api_token}"},
            ) as client:
                resp = await client.get(url)
                resp.raise_for_status()

                # Determine extension from content-type
                ct = resp.headers.get("content-type", "image/jpeg")
                ext = ".jpg"
                if "png" in ct:
                    ext = ".png"
                elif "webp" in ct:
                    ext = ".webp"

                temp_path = Path(tempfile.mktemp(suffix=ext, prefix="reanalyze_"))
                temp_path.write_bytes(resp.content)
                return temp_path
        except Exception as e:
            logger.warning(f"Image download failed for {url[:80]}: {e}")
            return None


# Singleton
reanalysis_engine = ReanalysisEngine()
