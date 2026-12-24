"""greenkeep: one run over the tended repos. With no repos named, the config's list is used.

Without --push it is a dry run: fixes are committed in throwaway clones only and no state
is kept. The scheduled run is `greenkeep --push`.
"""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import monotonic

from claude_cli import NotLoggedInError

from . import backup, llm
from .config import (
    BOOST_FILE,
    DEFAULT_BOOST_BUDGET,
    DEFAULT_BUDGET,
    PAUSE_FILE,
    Config,
    ConfigError,
    Target,
    load,
    next_local,
    parse_hhmm,
    paused,
    write_boost,
)
from .core import DEFAULT_MODEL, DEFAULT_REVIEW_MODEL, Options
from .digest import Digest, send
from .llm import unavailable
from .logsetup import DAEMON_CMDS, DAEMON_LOG, LOGS, register_log_secrets, setup_logging
from .run import run_repo
from .state import DEFAULT_DB, State
from .workspace import WorkspaceError, sweep

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

log = logging.getLogger("greenkeep")

LOG_FILE = LOGS / DAEMON_LOG  # the scheduled run's log; the dashboard tails it
PROBLEM_CHARS = 200
# systemd kills the run at 4 h (TimeoutStartSec): a killed run leaves the day open and the
# next hourly run starts it all over again; one more repo after this fits in the last hour
RUN_DEADLINE = timedelta(hours=3)
UNREACHED = "unreached"  # the mark naming the repos the last run did not get to
RUN_LOCK = DEFAULT_DB.with_name("run.lock")
UNIT = "greenkeep.service"  # the scheduled run: --boost starts it, --stop stops it
LOGGED_OUT = "Claude is logged out"  # the start of its "Needs you" line
BOOST_WARN = timedelta(hours=23)  # a boost this long is a mistyped time
UNAVAILABLE_TOLD = "unavailable-told"  # the mark: the day the owner last heard Claude is out


def _try_lock(fd: int) -> bool:
    """Take the lock without waiting; False while another process has it."""
    try:
        if sys.platform == "win32":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):  # flock's and msvcrt's "it is taken"
        return False
    return True


@contextmanager
def _run_lock() -> Generator[bool]:
    """The lock one --push run holds for its whole length; False while another run has it.
    systemd never starts the timer's run twice, so this is a run by hand next to it: both
    would open a PR for the same finding."""
    RUN_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with RUN_LOCK.open("a") as held:  # closing it lets go of the lock
        yield _try_lock(held.fileno())


def _hhmm(text: str) -> time:
    try:
        return parse_hhmm(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _budget(text: str) -> int:
    n = int(text)
    if n < 0:
        raise argparse.ArgumentTypeError(f"must not be below 0: {text}")
    return n


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="greenkeep", description=__doc__)
    p.add_argument("repos", nargs="*", help="local checkouts or owner/name (default: config)")
    p.add_argument(
        "--push",
        action="store_true",
        help="open issues/PRs and merge them (default: local dry run)",
    )
    p.add_argument("--budget", type=_budget, help="merged fix PRs today (default: config)")
    p.add_argument("--model", default=DEFAULT_MODEL, help="Claude Code model that writes patches")
    p.add_argument(
        "--review-model",
        default=DEFAULT_REVIEW_MODEL,
        help="Claude Code model that reviews each patch inside the clone",
    )
    p.add_argument(
        "--keep",
        action="store_true",
        help="keep the throwaway clones (the next run a day later removes them)",
    )
    p.add_argument(
        "--boost",
        type=_hhmm,
        metavar="HH:MM[+OO:OO]",
        help="boost until the next HH:MM, local time of this shell unless it has an offset "
        "(02:59+05:00); with --budget N; starts the scheduled run now",
    )
    p.add_argument("--stop", action="store_true", help="pause and stop the scheduled run now")
    a = p.parse_args(argv)
    if a.boost and a.stop:
        p.error("--boost and --stop cannot go together")
    if (a.boost or a.stop) and (a.repos or a.push):
        p.error("--boost and --stop take no repos and no --push")
    idle = [
        flag
        for flag, given in (
            ("--keep", a.keep),
            ("--model", a.model != DEFAULT_MODEL),
            ("--review-model", a.review_model != DEFAULT_REVIEW_MODEL),
            ("--budget", a.stop and a.budget is not None),
        )
        if given
    ]
    if (a.boost or a.stop) and idle:
        p.error(f"{', '.join(idle)} would do nothing with --boost/--stop")
    return a


def _setup_logging(scheduled: bool = False) -> None:
    """The scheduled run owns the rotating files; every other run writes its own log."""
    setup_logging(DAEMON_CMDS[0] if scheduled else "manual")
    register_log_secrets()  # the env tokens; a clone's .env values follow in run_repo


def _targets(a: argparse.Namespace) -> tuple[list[Target], int]:
    if a.repos:
        cfg = _config()
        repos = _named(a.repos, cfg)
    else:
        cfg = load()
        repos = cfg.repos
    now = datetime.now().astimezone()
    # a boost spends the subscription: every repo lints with extra rules (complexity,
    # simplify…) and bug-hunts once nothing else is left
    if cfg and cfg.boosting(now):
        repos = [replace(t, hunt=True, boost=True) for t in repos]
    if a.budget is not None:  # 0 is a budget too: nothing merged today
        return repos, a.budget
    return repos, cfg.budget_at(now) if cfg else DEFAULT_BUDGET


def _named(specs: list[str], cfg: Config | None) -> list[Target]:
    # a repo in the config keeps its entry (test root, hunt), so a dry run matches
    known = {t.path or t.spec: t for t in (cfg.repos if cfg else [])}
    return [known.get(t.path or t.spec, t) for t in map(Target, specs)]


def _boosting() -> bool:
    try:
        return load().boosting(datetime.now().astimezone())
    except ConfigError:
        return False


def _config(boost_file: bool = True) -> Config | None:
    try:
        return load() if boost_file else load(boost_file=False)
    except ConfigError:  # no config: a dry run on named repos needs none
        return None


def _run_all(targets: list[Target], opts: Options, state: State, scheduled: bool = True) -> Digest:
    digest, start = Digest(), monotonic()
    # Focus repos first, then the ones the last run did not reach, then least recently
    # merged: activity spreads over the repos instead of piling up. ponytail: Focus can take
    # the whole budget and starve the rest (security still bypasses it); reserve a slot for
    # the others if that starts to show. A spent budget still visits every repo: security
    # findings do not wait for it.
    missed = set(state.mark(UNREACHED).split(","))
    order = sorted(
        targets, key=lambda t: (not t.focus, t.name not in missed, state.last_merge(t.name))
    )
    unreached = []
    for i, t in enumerate(order):
        if monotonic() - start > RUN_DEADLINE.total_seconds():
            unreached = [u.name for u in order[i:]]
            hours = RUN_DEADLINE.total_seconds() // 3600
            digest.problems.append(
                f"run stopped after {hours:.0f} h, not reached: {', '.join(unreached)}"
            )
            break
        try:
            run_repo(t, opts, state, digest)
        except Exception as exc:  # noqa: BLE001  one broken repo must not cost the others; its event has the traceback
            first = (str(exc).splitlines() or [type(exc).__name__])[0][:PROBLEM_CHARS]
            if unavailable(exc):  # every later repo would hit the same wall
                log.warning("%s: %s; run stopped, the next hourly run tries again", t.name, exc)
                # a usage limit passes by itself; a dead login waits for the owner
                if isinstance(exc, NotLoggedInError):
                    digest.owner.append(f"{LOGGED_OUT} (seen at {t.name}): log in; {first}")
                else:
                    digest.problems.append(f"Claude unavailable at {t.name}, run stopped: {first}")
                digest.limited = True
                unreached = [u.name for u in order[i:]]  # the next run starts with these
                break
            digest.problems.append(f"{t.name}: {first}")
    if scheduled:  # a run on named repos says nothing about the ones it did not name
        state.set_mark(UNREACHED, ",".join(unreached))
    digest.minutes = round((monotonic() - start) / 60)
    return digest


def _backup(state: State, checkout: Path, digest: Digest) -> None:
    try:
        backup.save(state, checkout)
    except (WorkspaceError, OSError) as exc:
        log.warning("state backup failed: %s", exc)
        digest.problems.append(f"state backup failed: {str(exc).splitlines()[0][:PROBLEM_CHARS]}")


def _now() -> datetime:
    return datetime.now().astimezone()


def _systemctl(*args: str) -> int:
    """The scheduled run's unit through systemd; on failure say what to run by hand."""
    cmd = ["systemctl", "--user", *args, UNIT]
    try:
        code = subprocess.run(cmd, check=False).returncode
    except OSError as exc:
        print(f"greenkeep: cannot run systemctl: {exc}", file=sys.stderr)
        if args[0] == "start":
            print("greenkeep: or run `greenkeep --push` directly", file=sys.stderr)
        code = 1
    if code:
        print(f"greenkeep: failed; run by hand: {' '.join(cmd)}", file=sys.stderr)
    return code


def _control(a: argparse.Namespace) -> int:
    """--boost: write the BOOST file, lift the pause, start the run. --stop: pause, then stop
    it, or the hourly timer would start it again. Neither runs greenkeep itself or locks."""
    if a.stop:
        PAUSE_FILE.parent.mkdir(parents=True, exist_ok=True)
        PAUSE_FILE.touch()
        code = _systemctl("stop")
        print(f"paused; to resume remove {PAUSE_FILE} or run greenkeep --boost HH:MM")
        return code
    cfg = _config(boost_file=False)  # a second --boost must not inherit the first one's budget
    budget = a.budget if a.budget is not None else cfg.boost_budget if cfg else DEFAULT_BOOST_BUDGET
    until = next_local(a.boost, _now())
    if until - _now() > BOOST_WARN:
        print(f"greenkeep: warning: that boost lasts until {until.isoformat()}", file=sys.stderr)
    write_boost(BOOST_FILE, until, budget)
    PAUSE_FILE.unlink(missing_ok=True)  # a start means "not paused"
    code = _systemctl("start", "--no-block")
    zone = "" if a.boost.tzinfo else " (local time of this shell)"
    print(f"boost until {until.isoformat(timespec='minutes')}{zone}, budget {budget}")
    return code


def main(argv: list[str] | None = None) -> int:
    a = _parse_args(argv)
    if a.boost or a.stop:
        return _control(a)
    _setup_logging(a.push and not a.repos)
    if paused():
        log.info("paused: %s exists", PAUSE_FILE)
        return 0
    if not a.push:  # a dry run pushes nothing and keeps no state: it may run next to anything
        return _run(a)
    with _run_lock() as free:
        if not free:
            log.warning("another --push run holds %s: nothing done", RUN_LOCK)
            return 0
        return _run(a)


def _run(a: argparse.Namespace) -> int:
    # the timer fires hourly; one scheduled run per day, an interrupted one starts over
    scheduled = a.push and not a.repos
    # a dry run never touches the persistent state: attempts and budget stay unspent
    state = State() if a.push else State(Path(":memory:"))
    if scheduled and _ran_today(state):
        log.debug("already ran today")
        return 0
    started = date.today()  # a run past midnight still counts for the day it began
    sweep()
    try:
        targets, budget = _targets(a)
    except ConfigError as exc:
        return _config_broken(exc, a.push, state, started)
    if cfg := _config():
        llm.LOGIN_HOURS = cfg.login_hours
    # a boost: the reviewer's model also plans each hard change before the patcher writes it
    planner = a.review_model if _boosting() else ""
    opts = Options(a.push, budget, a.model, a.keep, a.review_model, planner)
    digest = _run_all(targets, opts, state, scheduled)
    if scheduled and cfg and cfg.backup:
        _backup(state, cfg.backup, digest)
    _report(digest, opts, state)
    if scheduled and _day_done(digest, targets):
        state.record_run(started)
    return 0


def _ran_today(state: State) -> bool:
    """A boost runs every hour; otherwise one scheduled run a day."""
    return state.ran_today() and not _boosting()


def _day_done(digest: Digest, targets: list[Target]) -> bool:
    """The day counts unless Claude stopped the run or no repo could be cloned (no network)."""
    return not digest.limited and (digest.reached > 0 or not targets)


def _report(digest: Digest, opts: Options, state: State) -> None:
    text = digest.text(max(opts.budget - state.merged_today(), 0))
    if not opts.push:
        log.info("%s", text)
        return
    # Claude out (limit, dead login) and nothing done: the next hourly runs would only
    # repeat it, for days if the login is what died. Once a day
    # a readiness note told for the first time or a revert is said only once: dropping it would lose it
    today = date.today().isoformat()
    idle = digest.limited and not digest.merged and not digest.parked and not digest.new_notes
    if idle and state.mark(UNAVAILABLE_TOLD) == today:
        return
    if not send(text):
        return  # nothing is marked told: the next run says it again (a revert line is lost)
    digest.mark_told(state)
    if idle:
        state.set_mark(UNAVAILABLE_TOLD, today)


def _config_broken(exc: ConfigError, push: bool, state: State, started: date) -> int:
    """Every hourly run would fail the same way: say it once a day."""
    log.error("config: %s", exc)
    untold = push and state.mark("config-error") != started.isoformat()
    if untold and send(f"greenkeep: no run, the config is broken: {exc}"):
        state.set_mark("config-error", started.isoformat())
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
