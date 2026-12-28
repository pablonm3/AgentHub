"""The server's parts, wired together once per app."""

from __future__ import annotations

import os

from .child_tasks import ChildTasks
from .config import Config
from .db import Database
from .events import Events
from .ui_bridge import UIBridge
from .knowledge import Knowledge
from .memory_flush import MemoryFlush
from .memory_flush_log import FlushLog
from .private_sync import PrivateSync
from .projects import Projects
from .reports import Reports
from .sessions import Sessions
from .tasks import Tasks
from .ticket_archive import TicketArchiver
from .tickets import Tickets
from .usage import Usage


class Hub:
    def __init__(self, config: Config):
        self.config = config
        config.data_dir.mkdir(parents=True, exist_ok=True)
        # read by the harness copy's launcher in this process
        os.environ["HARNESS_CLAUDE_BIN"] = config.claude_bin
        self.db = Database(config.db_path)
        self.events = Events()
        self.usage = Usage(self)
        self.sessions = Sessions(config)
        self.private = PrivateSync(config.private_dir)
        self.knowledge = Knowledge(self)
        self.projects = Projects(self)
        self.reports = Reports(self)
        self.tasks = Tasks(self)
        self.tickets = Tickets(self)
        self.ticket_archiver = TicketArchiver(self)
        self.children = ChildTasks(self)
        self.ui_bridge = UIBridge(self)
        self.flush_log = FlushLog(self)
        self.memory_flush = MemoryFlush(self)
        # what a pull of the sync brings is known state, never a turn's knowledge change
        self.private.on_pulled = self.knowledge.note_pulled

    def start(self) -> None:
        """Restart recovery (AC18): runs first, so a task whose run still works stays running."""
        self.private.prepare()
        self.knowledge.baseline()  # what changed while the app was down is no turn's change
        self.flush_log.close_interrupted()  # before any turn can end and start a flush
        live = self.ui_bridge.recover()
        self.tasks.recover(live)
        self.ticket_archiver.start()  # archives what came due while the app was down, then keeps checking

    def shutdown(self) -> None:
        self.ticket_archiver.shutdown()
        self.memory_flush.shutdown()
        self.tasks.shutdown()
        self.ui_bridge.shutdown()
