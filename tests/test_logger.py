"""backuptool.log holds the messages of every module, not only those of the start scripts."""
import logging

import logger as logger_module
from config import Config
from logger import setup_logger


def _log_text(root):
    for handler in root.handlers:
        handler.flush()
    return logger_module.LOG_PATH.read_text(encoding="utf-8")


def test_messages_of_all_modules_reach_the_log_file(clean_logging):
    setup_logger("backuptool.tray", Config())
    logging.getLogger("sync_engine").error("copy failed: a.txt")
    logging.getLogger("recycle_bin").error("move failed: b.txt")
    text = _log_text(clean_logging)
    assert "sync_engine: copy failed: a.txt" in text
    assert "recycle_bin: move failed: b.txt" in text


def test_a_second_setup_writes_no_line_twice(clean_logging):
    setup_logger("backuptool.tray", Config())
    setup_logger("backuptool", Config()).error("only once")
    assert _log_text(clean_logging).count("only once") == 1
