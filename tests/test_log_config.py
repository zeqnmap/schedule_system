import logging

from backend.app import log_config


def test_log_rotation_keeps_five_files_and_counts_utf8_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(log_config, "LOG_FILE_BYTES", 25)
    target = tmp_path / "success.log"
    handler = log_config.EventFileHandler(target, logging.INFO, logging.INFO)
    try:
        for number in range(7):
            message = f"строка-{number}"
            handler.handle(logging.LogRecord("test", logging.INFO, __file__, 1, message, (), None))
    finally:
        handler.close()

    assert {path.name for path in tmp_path.iterdir()} == {
        "success.log", "success.log.1", "success.log.2", "success.log.3", "success.log.4",
    }
    for age in range(5):
        path = target if age == 0 else tmp_path / f"success.log.{age}"
        assert path.stat().st_size <= 25
        assert path.read_text(encoding="utf-8") == f"строка-{6 - age}\n"


def test_log_formatter_omits_exception_contents(caplog):
    logger = logging.getLogger("test.log_config")
    try:
        raise RuntimeError("private token or database value")
    except RuntimeError:
        logger.exception("event=generation_failed job_id=2 phase=solve")

    message = log_config.EventFormatter(datefmt="%Y-%m-%dT%H:%M:%SZ").format(caplog.records[-1])
    assert "job_id=2 phase=solve" in message
    assert "exception=RuntimeError at=test_log_config.py:" in message
    assert "private token or database value" not in message
