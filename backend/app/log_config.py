"""Application logs shared by the container entrypoint and the API."""

import fcntl
import logging
import os
import sys
import time
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path


LOG_FILE_BYTES = 2 * 1024 * 1024
LOG_FILE_COUNT = 5


class EventFormatter(logging.Formatter):
    converter = time.gmtime

    def format(self, record):
        line = f"{self.formatTime(record, self.datefmt)} {record.levelname} {record.name} {record.getMessage()}"
        if record.exc_info:
            error = record.exc_info[1]
            # SQL exceptions can contain bound values and HTTP exceptions can
            # carry request data. Keep types and locations, without messages.
            if error is not None:
                root = error.__cause__ or error
                frames = traceback.extract_tb(root.__traceback__, limit=-8)
                locations = " > ".join(f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" for frame in frames)
                line += f" exception={type(root).__name__} at={locations or '-'}"
        return line


class EventFileHandler(RotatingFileHandler):
    def __init__(self, path: Path, level: int, maximum_level: int | float):
        super().__init__(path, maxBytes=LOG_FILE_BYTES, backupCount=LOG_FILE_COUNT - 1,
                         encoding="utf-8", delay=True)
        self.setLevel(level)
        self.addFilter(lambda record: record.levelno <= maximum_level)
        self.directory = path.parent
        self.reported_failure = False

    def shouldRollover(self, record):
        try:
            size = os.stat(self.baseFilename).st_size
        except FileNotFoundError:
            return False
        length = len((self.format(record) + self.terminator).encode(self.encoding))
        return size > 0 and size + length > self.maxBytes

    def emit(self, record):
        # Lock through both rotation and writing. Open the current file after
        # taking the lock so other workers cannot keep writing to an archive.
        try:
            fd = os.open(self.directory, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                super().emit(record)
            finally:
                try:
                    if self.stream is not None:
                        self.stream.close()
                finally:
                    self.stream = None
                    os.close(fd)
        except OSError:
            self.handleError(record)

    def handleError(self, record):
        if not self.reported_failure:
            self.reported_failure = True
            print(f"elunavi: cannot write application log {self.baseFilename}; see stderr", file=sys.stderr)


def configure_logging() -> None:
    logger = logging.getLogger("backend.app")
    if any(isinstance(handler, EventFileHandler) for handler in logger.handlers):
        return
    logger.setLevel(logging.INFO)
    formatter = EventFormatter(datefmt="%Y-%m-%dT%H:%M:%SZ")
    if not logger.handlers:
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        logger.addHandler(console)

    default_dir = Path(__file__).resolve().parents[2] / "logs"
    root = Path(os.getenv("ELUNAVI_LOG_DIR") or default_dir)
    for folder, filename, minimum, maximum in (
        ("errors", "errors.log", logging.ERROR, float("inf")),
        ("success", "success.log", logging.INFO, logging.INFO),
        ("warnings", "warnings.log", logging.WARNING, logging.WARNING),
    ):
        directory = root / folder
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            handler = EventFileHandler(directory / filename, minimum, maximum)
        except OSError:
            logger.warning("event=log_directory_unavailable stream=%s", folder, exc_info=True)
            continue
        handler.setFormatter(formatter)
        logger.addHandler(handler)
