"""The owner's config: which repos are tended, which come first, the daily merge budget and
a boost (a bigger budget and a run every hour, until a given time).

Lives outside any repo (`~/.config/greenkeep/config.toml`): it names private repos.
"""

from __future__ import annotations

import logging
import os
import re
import tomllib
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

log = logging.getLogger("greenkeep")

CONFIG_DIR = Path.home() / ".config/greenkeep"
CONFIG_FILE = CONFIG_DIR / "config.toml"
PAUSE_FILE = CONFIG_DIR / "PAUSE"
# `greenkeep --boost` writes it: the end time with its offset and the budget, one line. While
# the time is ahead it overrides boost_until / boost_budget; config.toml is never rewritten
BOOST_FILE = CONFIG_DIR / "BOOST"
DEFAULT_BUDGET = 3
DEFAULT_WEEKEND_BUDGET = 1
DEFAULT_BOOST_BUDGET = 15
SATURDAY = 5
SLUG = re.compile(r"^[\w.-]+/[\w.-]+$")


class ConfigError(ValueError):
    """The config file is missing or malformed."""


@dataclass(frozen=True)
class Target:
    """A tended repo: a local checkout, or `owner/name` cloned straight from GitHub."""

    spec: str
    focus: bool = False  # a Focus repo: run before the others every run
    tests: str = ""  # its test root: the folder its suite runs from, relative to the repo
    hunt: bool = False  # bug hunt: an LLM looks for bugs once nothing else is left to do
    boost: bool = False  # a boost is on: lint with greenkeep's extra rules too

    @property
    def path(self) -> Path | None:
        p = Path(self.spec).expanduser()
        if p.is_dir():
            return p.resolve()
        if SLUG.match(self.spec):
            return None
        raise ConfigError(f"neither a local checkout nor owner/name: {self.spec}")

    @property
    def name(self) -> str:
        return self.path.name if self.path else self.spec.split("/")[1]

    @property
    def origin(self) -> str | None:
        """The clone URL when there is no local checkout to read it from."""
        return None if self.path else f"https://github.com/{self.spec}.git"


WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
LOGIN_HOURS = re.compile(
    r"(mon|tue|wed|thu|fri|sat|sun) (\d{1,2}):00 - (mon|tue|wed|thu|fri|sat|sun) (\d{1,2}):00"
)
LAST_HOUR = 23


@dataclass(frozen=True)
class Config:
    repos: list[Target]
    budget: int = DEFAULT_BUDGET
    weekend_budget: int = DEFAULT_WEEKEND_BUDGET
    boost_until: datetime | None = None  # the owner spends more of the subscription until then
    boost_budget: int = DEFAULT_BOOST_BUDGET
    login_hours: tuple[tuple[int, int], tuple[int, int]] | None = None
    backup: Path | None = None  # a git checkout the state's dump is pushed from

    def budget_on(self, day: date) -> int:
        return self.weekend_budget if day.weekday() >= SATURDAY else self.budget

    def boosting(self, now: datetime) -> bool:
        return self.boost_until is not None and now < self.boost_until

    def budget_at(self, now: datetime) -> int:
        return self.boost_budget if self.boosting(now) else self.budget_on(now.date())


def load(path: Path = CONFIG_FILE, *, boost_file: bool = True) -> Config:
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    cfg = _load_config(data, path)
    return _with_boost(cfg) if boost_file else cfg


def _load_config(data: dict, path: Path) -> Config:
    return Config(
        _repo_targets(data, path),
        int(data.get("budget", DEFAULT_BUDGET)),
        int(data.get("weekend_budget", DEFAULT_WEEKEND_BUDGET)),
        _boost_until(data, path),
        int(data.get("boost_budget", DEFAULT_BOOST_BUDGET)),
        _login_hours(data, path),
        Path(data["backup"]).expanduser() if isinstance(data.get("backup"), str) else None,
    )


def _with_boost(cfg: Config) -> Config:
    """The BOOST file wins over the config while its end is ahead; an expired or unreadable
    one is ignored (unreadable: a warning, never a failed run)."""
    try:
        text = BOOST_FILE.read_text()
    except FileNotFoundError:
        return cfg
    except (OSError, UnicodeDecodeError) as exc:
        log.warning("cannot read %s: %s", BOOST_FILE, exc)
        return cfg
    try:
        end, budget = text.split()
        until = datetime.fromisoformat(end)
        if until.tzinfo is None:
            raise ValueError("no UTC offset")
        boost_budget = int(budget)
    except ValueError as exc:
        log.warning("ignoring %s: %s", BOOST_FILE, exc)
        return cfg
    if datetime.now(UTC) >= until:
        return cfg
    return replace(cfg, boost_until=until, boost_budget=boost_budget)


def write_boost(path: Path, until: datetime, budget: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")  # a reader never sees half a line
    tmp.write_text(f"{until.isoformat()} {budget}\n")
    os.replace(tmp, path)


def parse_hhmm(text: str) -> time:
    """`03:00` -> time(3, 0), `03:00+05:00` -> the same with its offset; ValueError for
    anything else."""
    m = re.fullmatch(r"(\d{1,2}:\d{2})([+-]\d{2}:\d{2})?", text)
    if not m:
        raise ValueError(f"not a time like 03:00 or 03:00+05:00: {text}")
    return time.fromisoformat(m[1].zfill(5) + (m[2] or ""))


def next_local(at: time, now: datetime) -> datetime:
    """The next time the clock shows `at`, in its own offset or else now's zone: today if
    still ahead, else tomorrow."""
    # ponytail: the offset of `now` is kept; across a DST change the end is an hour off
    if at.tzinfo:
        now = now.astimezone(at.tzinfo)
    end = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    return end if end > now else end + timedelta(days=1)


def _repo_targets(data: dict, path: Path) -> list[Target]:
    entries = data.get("repos")
    if not isinstance(entries, list) or not all(_entry_ok(r) for r in entries):
        raise ConfigError(
            f"{path}: `repos` must list paths or owner/name strings, or "
            "{ path = ..., tests = ..., hunt = true } tables"
        )
    # a table names the repo's test root; a plain string runs its suite from the root
    repos = [r if isinstance(r, str) else r["path"] for r in entries]
    tables = {r["path"]: r for r in entries if isinstance(r, dict)}
    focus = _focus(data, path, repos)
    targets = [
        Target(
            r, r in focus, tables.get(r, {}).get("tests", ""), tables.get(r, {}).get("hunt", False)
        )
        for r in repos
    ]
    for t in targets:
        _ = t.path  # a typo in the config fails at load, not halfway through a run
    return targets


def _focus(data: dict, path: Path, repos: list[str]) -> list[str]:
    focus = data.get("focus", [])
    if not isinstance(focus, list) or not all(isinstance(r, str) for r in focus):
        raise ConfigError(f"{path}: `focus` must be a list of entries from `repos`")
    if stray := sorted(set(focus) - set(repos)):
        raise ConfigError(f"{path}: focus entries not in `repos`: {', '.join(stray)}")
    return focus


def _login_hours(data: dict, path: Path) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """`"Thu 21:00 - Fri 03:00"` -> ((3, 21), (4, 3)): whole hours within one week."""
    text = data.get("login_hours")
    if text is None:
        return None
    m = LOGIN_HOURS.fullmatch(str(text).strip().lower())
    span = m and ((WEEKDAYS.index(m[1]), int(m[2])), (WEEKDAYS.index(m[3]), int(m[4])))
    if not span or not span[0] < span[1] or max(span[0][1], span[1][1]) > LAST_HOUR:
        raise ConfigError(
            f'{path}: `login_hours` must be whole hours within one week, like "Thu 21:00 - Fri 03:00"'
        )
    return span


def _boost_until(data: dict, path: Path) -> datetime | None:
    boost_until = data.get("boost_until")
    if boost_until is None:
        return None
    if not isinstance(boost_until, datetime) or boost_until.tzinfo is None:
        raise ConfigError(
            f"{path}: `boost_until` must be a time with its offset, like 2026-10-30T03:00:00+05:00"
        )
    return boost_until


def _entry_ok(entry: object) -> bool:
    if isinstance(entry, dict):
        return (
            isinstance(entry.get("path"), str)
            and isinstance(entry.get("tests", ""), str)
            and isinstance(entry.get("hunt", False), bool)
            and set(entry) <= {"path", "tests", "hunt"}
        )
    return isinstance(entry, str)


def paused(pause_file: Path = PAUSE_FILE) -> bool:
    return pause_file.exists()
