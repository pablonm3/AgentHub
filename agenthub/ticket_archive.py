"""The clock of the ticket archive: archives the tickets that have been a week in Done (Tickets.archive_due)
once at start, for what came due while the app was down, then every `config.archive_check_s` seconds."""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("agenthub.ticket_archive")


class TicketArchiver:
    def __init__(self, hub: "Hub"):
        self.hub = hub
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.check()  # what came due while the app was down (AC4)
        self._thread = threading.Thread(target=self._tick, name="ticket-archive", daemon=True)
        self._thread.start()

    def _tick(self) -> None:
        # wait() returns True as soon as shutdown() sets the event, so the thread ends without a last check
        while not self._stop.wait(self.hub.config.archive_check_s):
            self.check()

    def check(self) -> None:
        """One look for tickets to archive; a failure is logged, and the app and the clock go on."""
        try:
            self.hub.tickets.archive_due()
        except Exception:
            log.exception("the check for tickets to archive failed")

    def shutdown(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
