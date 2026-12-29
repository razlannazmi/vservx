"""vservx's own log, kept in the history store.

- Kept: `api.*` at INFO and above, anything else at WARNING and above.
- Never kept:
  - `api.history.*`, so the store's own errors can't loop through it
  - `sqlalchemy.*`, `asyncpg.*` and `uvicorn.access`
  - records logged with `extra={"no_store": True}`, such as the generated admin password
- `emit` hands each record to the store's thread-safe `write`, so it works from any thread.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from api.history.types import AppLogEntry, HistoryStore

_SKIPPED = ("api.history", "sqlalchemy", "asyncpg", "uvicorn.access")
_FORMATTER = logging.Formatter()


def _under(name: str, parent: str) -> bool:
    return name == parent or name.startswith(f"{parent}.")


def _keeps(record: logging.LogRecord) -> bool:
    if getattr(record, "no_store", False) or any(_under(record.name, name) for name in _SKIPPED):
        return False
    return record.levelno >= (logging.INFO if _under(record.name, "api") else logging.WARNING)


class StoreLogHandler(logging.Handler):
    def __init__(self, store: HistoryStore) -> None:
        super().__init__()
        self._store = store

    def emit(self, record: logging.LogRecord) -> None:
        if not _keeps(record):
            return
        try:
            exception = _FORMATTER.formatException(record.exc_info) if record.exc_info else record.exc_text
            self._store.write(AppLogEntry(
                at=datetime.fromtimestamp(record.created, UTC),
                level=record.levelname,
                logger=record.name,
                message=record.getMessage(),
                exception=exception,
            ))
        except Exception:
            self.handleError(record)


def install_store_logging(store: HistoryStore) -> Callable[[], None]:
    """Keep vservx's own log in the store. Returns a function that undoes it; does nothing without a store.

    - The `api` logger goes to INFO, so its INFO records exist to be kept.
    - A root logger without handlers gets a console handler at WARNING first: any handler on the
      root turns off Python's last-resort output, which is how warnings reach the console today.
    - uvicorn's own loggers don't pass records up to the root, so its errors, such as a request
      that raised, need the handler on them too.
    """
    if not store.persistent:
        return lambda: None
    root = logging.getLogger()
    api = logging.getLogger("api")
    api_level = api.level
    api.setLevel(logging.INFO)
    console: logging.Handler | None = None
    if not root.handlers:
        console = logging.StreamHandler()
        console.setLevel(logging.WARNING)
        root.addHandler(console)
    handler = StoreLogHandler(store)
    attached = [root, *(logger for logger in (logging.getLogger("uvicorn"),) if not logger.propagate)]
    for logger in attached:
        logger.addHandler(handler)

    def undo() -> None:
        for logger in attached:
            logger.removeHandler(handler)
        if console is not None:
            root.removeHandler(console)
        api.setLevel(api_level)

    return undo
