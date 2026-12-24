"""The digest: what one run did, sent to the owner's Telegram after the run."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import date

from tg_toolkit.push import bot_send, notify

from .state import State

log = logging.getLogger("greenkeep")

TOKEN_ENV = "GREENKEEP_TG_BOT_TOKEN"
CHAT_ENV = "GREENKEEP_TG_CHAT_ID"


@dataclass
class Digest:
    merged: list[str] = field(default_factory=list)
    parked: list[str] = field(default_factory=list)
    escalated: list[str] = field(default_factory=list)  # findings the agent took this run
    problems: list[str] = field(default_factory=list)
    owner: list[str] = field(default_factory=list)  # what only the owner can settle
    new_notes: bool = False  # something here is said only once: a readiness note told for the first time, or a revert
    told: list[str] = field(default_factory=list)  # marks of the `owner` lines said once
    billing: list[str] = field(default_factory=list)  # repos whose CI GitHub did not start
    # repos with nothing to report: no findings, findings only past the budget, cooling down
    clean: int = 0
    waiting: list[str] = field(default_factory=list)
    cooling: int = 0
    reached: int = 0  # repos cloned: none means no network, so the day is not done
    limited: bool = False  # Claude did not answer (limit, login, outage): the day is not done
    minutes: int = 0  # how long the run took: a run near RUN_DEADLINE needs repos in parallel

    def text(self, budget_left: int) -> str:
        # one account runs out of Actions minutes for all its private repos: one line
        billing = f"CI does not start (GitHub Actions billing): {', '.join(self.billing)}"
        needs = [*self.owner, *([billing] if self.billing else [])]
        lines = [
            (
                f"greenkeep: {len(self.merged)} merged, {len(self.parked)} parked, "
                f"{len(self.problems)} problems"
                + (f", {len(needs)} need you" if needs else "")
                + f"; budget left today: {budget_left}"
                + (f"; took {self.minutes} min" if self.minutes else "")
            )
        ]
        # what only the owner can do goes first
        for title, items in (
            ("Needs you", needs),
            ("Merged", self.merged),
            ("Gave up", self.parked),
            ("Problems", self.problems),
        ):
            if items:
                lines += ["", f"{title}:", *(f"• {i}" for i in items)]
        if quiet := self._quiet():
            lines += ["", "Quiet: " + quiet]
        return "\n".join(lines)

    def mark_told(self, state: State) -> None:
        """Only once the digest was delivered: a run killed before that says it all again."""
        for key in self.told:
            state.set_mark(key, date.today().isoformat())

    def _quiet(self) -> str:
        parts = [
            f"{self.clean} clean" if self.clean else "",
            (
                f"{len(self.waiting)} waiting for budget ({', '.join(self.waiting)})"
                if self.waiting
                else ""
            ),
            f"{self.cooling} in cool-down" if self.cooling else "",
        ]
        return ", ".join(p for p in parts if p)


def send(text: str) -> bool:
    """Telegram when configured, else a desktop notification; the log has it either way.
    False when Telegram is configured and failed: the fallback shows the header only."""
    log.info("%s", text)
    token, chat = os.environ.get(TOKEN_ENV, ""), os.environ.get(CHAT_ENV, "")
    telegram = bool(token) and chat.lstrip("-").isdigit()
    if telegram and bot_send(token, int(chat), text):
        return True
    notify("greenkeep", text.splitlines()[0])
    return not telegram
