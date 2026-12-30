"""Minimal SQLite GTM event counts; never persist payer details or messages."""
from collections import Counter
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import re
from .models import currency_code

EVENTS = frozenset({"merchant_interviewed", "merchant_activated", "quote_viewed",
                    "trade_started", "trade_completed_reported", "merchant_retained"})
FIELD = re.compile(r"^[A-Za-z0-9_-]{1,48}$")


class _ClosingConnection(sqlite3.Connection):
    """Commit or rollback via context manager, then close the connection."""
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def _connect(path: str | Path, *, create_private: bool = False) -> sqlite3.Connection:
    target = Path(path).expanduser()
    if target.is_dir():
        raise ValueError("ledger database path must be a file")
    if create_private:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(target, flags, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    return sqlite3.connect(target, timeout=5, factory=_ClosingConnection)


def record(path: str | Path, event: str, currency: str, channel: str) -> None:
    currency_code(currency)
    if event not in EVENTS or not FIELD.fullmatch(channel):
        raise ValueError("invalid event type or channel")
    with _connect(path, create_private=True) as db:
        db.execute("CREATE TABLE IF NOT EXISTS events (at TEXT NOT NULL, event TEXT NOT NULL, "
                   "currency TEXT NOT NULL, channel TEXT NOT NULL)")
        db.execute("INSERT INTO events (at,event,currency,channel) VALUES (?,?,?,?)",
                   (datetime.now(timezone.utc).isoformat(), event, currency.upper(), channel))


def metrics(path: str | Path) -> dict:
    if not Path(path).is_file():
        return {"total_events": 0, "by_event": {}, "by_channel": {},
                "caveat": "Operator-reported events; no independently verified trade settlements"}
    with _connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS events (at TEXT NOT NULL, event TEXT NOT NULL, "
                   "currency TEXT NOT NULL, channel TEXT NOT NULL)")
        rows = db.execute("SELECT event, channel FROM events").fetchall()
    return {"total_events": len(rows), "by_event": dict(Counter(r[0] for r in rows)),
            "by_channel": dict(Counter(r[1] for r in rows)),
            "caveat": "Operator-reported events; no independently verified trade settlements"}
