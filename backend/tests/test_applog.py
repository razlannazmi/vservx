import logging
import sys
from pathlib import Path

import pytest

from api.config import Settings
from api.db import migrate
from api.history.applog import StoreLogHandler, install_store_logging
from api.history.types import AppLogEntry
from api.service.users import seed_admin
from tests.helpers import Db, RecordingStore


def _record(name: str, level: int, *, error: bool = False, **extra: object) -> logging.LogRecord:
    exc_info = None
    if error:
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            exc_info = sys.exc_info()
    record = logging.LogRecord(name, level, __file__, 1, "said %s", ("hi",), exc_info)
    record.__dict__.update(extra)
    return record


def _entries(store: RecordingStore) -> list[AppLogEntry]:
    return [record for record in store.written if isinstance(record, AppLogEntry)]


def test_handler_keeps_and_skips() -> None:
    store = RecordingStore()
    handler = StoreLogHandler(store)
    kept = [_record("api.watch", logging.INFO), _record("asyncssh", logging.WARNING, error=True)]
    skipped = [_record("asyncssh", logging.INFO), _record("api.history.writer", logging.WARNING),
               _record("uvicorn.access", logging.WARNING), _record("sqlalchemy.engine", logging.WARNING),
               _record("api.x", logging.WARNING, no_store=True)]
    for record in kept + skipped:
        handler.handle(record)

    entries = _entries(store)
    assert [(e.logger, e.level, e.message) for e in entries] == [("api.watch", "INFO", "said hi"),
                                                                 ("asyncssh", "WARNING", "said hi")]
    assert entries[0].exception is None
    assert entries[1].exception is not None and "RuntimeError: boom" in entries[1].exception


def test_generated_admin_password_never_reaches_store(
    data_dir: Path, db: Db, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("VSERVX_ADMIN_PASSWORD", raising=False)
    migrate.create_database(data_dir / "vservx.db")
    store = RecordingStore()
    undo = install_store_logging(store)
    try:
        assert db(lambda session: seed_admin(session, Settings(_env_file=None))) is not None
    finally:
        undo()

    [password] = [record.args[1] for record in caplog.records if "generated password" in str(record.msg)]
    assert not any(password in entry.message for entry in _entries(store))


def test_console_keeps_warnings(capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    undo = install_store_logging(RecordingStore())
    try:
        logging.getLogger("api.x").warning("hello")
    finally:
        undo()
    assert "hello" in capfd.readouterr().err
