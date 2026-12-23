"""Unit tests for ``pytopyx.loggers.setup_logger``.

Verifies the handler wiring (console vs. file, verbose/quiet levels) so the
logging setup cannot regress silently.
"""

from __future__ import annotations

import logging

import pytest

from pytopyx.loggers import setup_logger


@pytest.fixture(autouse=True)
def _reset_logger():
    yield
    logging.getLogger("pytopyx").handlers.clear()


def _handlers(**kwargs):
    logger = setup_logger("pytopyx", **kwargs)
    streams = []
    files = []
    levels = []
    for h in logger.handlers:
        levels.append(h.level)
        if isinstance(h, logging.FileHandler):
            files.append(h)
        elif isinstance(h, logging.StreamHandler):
            streams.append(h)
    return logger, streams, files, levels


def test_default_has_console_no_file():
    _, streams, files, _ = _handlers()
    assert len(streams) == 1
    assert files == []
    assert streams[0].level == logging.INFO


def test_verbose_sets_console_debug():
    _, streams, _, levels = _handlers(verbose=True)
    assert len(streams) == 1
    assert streams[0].level == logging.DEBUG


def test_quiet_suppresses_console():
    _, streams, files, _ = _handlers(quiet=True, logfile=str("x.log"))
    assert streams == []
    assert len(files) == 1


def test_logfile_creates_file(tmp_path):
    log = tmp_path / "sub" / "a.log"
    _, _, files, _ = _handlers(logfile=log)
    assert len(files) == 1
    assert log.exists()


def test_no_logfile_no_file_handler():
    _, _, files, _ = _handlers()
    assert files == []


def test_dash_logfile_write_to_stdout(capsys):
    logger, streams, files, _ = _handlers(logfile="-")
    assert files == []
    assert streams
    logger.info("msg")
    captured = capsys.readouterr()
    assert "msg" in captured.out


def test_console_false_no_streams():
    _, streams, _, _ = _handlers(console=False, verbose=True)
    assert streams == []
