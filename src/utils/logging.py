"""Non-fatal logging setup. NEVER throws an exception."""
import logging
import logging.handlers
import sys
from pathlib import Path
from src.utils.paths import data_path


class _DiskSafeRotatingHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that silently drops to console on disk-full errors.

    The standard RotatingFileHandler crashes with OSError (ENOSPC) on every
    emit() and shouldRollover() when the disk is full, producing a huge
    "--- Logging error ---" traceback for each log call.  This subclass
    catches those errors and removes itself from the logger, falling back
    to the console handler that's always present.
    """

    _disk_full_warned = False

    def emit(self, record):
        try:
            super().emit(record)
        except OSError:
            # Disk full — remove this handler so future log calls just go
            # to the console handler without triggering repeated tracebacks.
            self._remove_self(record)

    def _remove_self(self, record):
        """Remove this handler from its parent logger and warn once."""
        if _DiskSafeRotatingHandler._disk_full_warned:
            return
        _DiskSafeRotatingHandler._disk_full_warned = True
        # Find and remove ourselves from all loggers that reference us
        for name in list(logging.Logger.manager.loggerDict) + [None]:
            try:
                lgr = logging.getLogger(name)
                if self in lgr.handlers:
                    lgr.removeHandler(self)
            except Exception:
                pass
        # Warn on stderr (stdout may also be full)
        try:
            sys.stderr.write(
                "WARNING: Disk full — file logging disabled. "
                "Continuing with console logging only.\n"
            )
        except Exception:
            pass


def setup_logging(name: str = "wallpaper_scraper", log_dir: str = "") -> logging.Logger:
    """Set up logging with file + console handlers. Falls back to console-only on any error."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)

    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Console handler — always works
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(formatter)
    logger.addHandler(console)

    # File handler — wrapped in try/except, never crashes
    try:
        if not log_dir:
            log_dir = str(data_path("logs"))
        if log_dir:
            log_path = Path(log_dir)
            log_path.mkdir(parents=True, exist_ok=True)
            file_handler = _DiskSafeRotatingHandler(
                log_path / "scraper.log",
                maxBytes=10 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
    except Exception as e:
        logger.warning(f"Could not set up file logging: {e}. Using console only.")

    return logger
