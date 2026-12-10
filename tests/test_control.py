"""`greenkeep --boost HH:MM` and `greenkeep --stop`: start now with a boost, and stop."""

import subprocess
from datetime import UTC, datetime, time, timedelta, timezone

import pytest

from greenkeep import cli, config

TZ = timezone(timedelta(hours=5))
NOW = datetime(2026, 12, 10, 23, 30, tzinfo=TZ)
START = ["systemctl", "--user", "start", "--no-block", "greenkeep.service"]
STOP = ["systemctl", "--user", "stop", "greenkeep.service"]


def test_next_hhmm_is_today_if_ahead_else_tomorrow():
    assert config.next_local(time(23, 45), NOW) == datetime(2026, 12, 10, 23, 45, tzinfo=TZ)
    assert config.next_local(time(3, 0), NOW) == datetime(2026, 12, 11, 3, 0, tzinfo=TZ)
    assert config.next_local(time(23, 30), NOW) == datetime(2026, 12, 11, 23, 30, tzinfo=TZ)


@pytest.mark.parametrize("bad", ["3", "25:00", "12:60", "noon", "03:00:00", ""])
def test_a_bad_time_is_an_argparse_error(bad, capsys):
    with pytest.raises(SystemExit):
        cli._parse_args(["--boost", bad])


def test_the_boost_file_holds_the_end_with_its_offset_and_the_budget(tmp_path):
    config.write_boost(tmp_path / "BOOST", datetime(2026, 12, 11, 3, 0, tzinfo=TZ), 12)
    assert (tmp_path / "BOOST").read_text() == "2026-12-11T03:00:00+05:00 12\n"


def cfg_file(tmp_path):
    f = tmp_path / "config.toml"
    f.write_text('repos = ["octrow/a"]\nboost_budget = 7\n')
    return f


def test_load_honours_a_live_boost_file(tmp_path):
    config.write_boost(config.BOOST_FILE, datetime.now(UTC) + timedelta(hours=2), 12)
    c = config.load(cfg_file(tmp_path))
    assert c.boosting(datetime.now(UTC)) and c.boost_budget == 12


@pytest.mark.parametrize(
    "text", ["2020-01-01T00:00:00+05:00 12\n", "garbage", "2099-01-01T00:00:00 5"]
)
def test_load_ignores_an_expired_or_broken_boost_file(tmp_path, text, caplog):
    config.BOOST_FILE.write_text(text)
    c = config.load(cfg_file(tmp_path))
    assert not c.boosting(datetime.now(UTC)) and c.boost_budget == 7


class Systemctl:
    def __init__(self, code=0, missing=False):
        self.calls, self.code, self.missing = [], code, missing

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, config_files()))
        if self.missing:
            raise FileNotFoundError("systemctl")
        return subprocess.CompletedProcess(cmd, self.code)


def config_files():
    return cli.PAUSE_FILE.exists(), cli.BOOST_FILE.exists()


@pytest.fixture
def ctl(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "PAUSE_FILE", tmp_path / "PAUSE")
    monkeypatch.setattr(cli, "BOOST_FILE", tmp_path / "BOOST")
    monkeypatch.setattr(cli, "_now", lambda: NOW)
    monkeypatch.setattr(cli, "_config", lambda **_: None)
    fake = Systemctl()
    monkeypatch.setattr(cli.subprocess, "run", fake)
    return fake


def test_boost_writes_the_file_unpauses_and_starts_the_service(ctl):
    cli.PAUSE_FILE.touch()
    assert cli.main(["--boost", "03:00", "--budget", "9"]) == 0
    assert cli.BOOST_FILE.read_text() == "2026-12-11T03:00:00+05:00 9\n"
    assert not cli.PAUSE_FILE.exists()
    assert ctl.calls == [(START, (False, True))]  # PAUSE was gone before systemctl ran


def test_boost_without_a_budget_takes_the_configs_not_the_old_boost_files(
    ctl, monkeypatch, tmp_path
):
    f = tmp_path / "config.toml"
    f.write_text('repos = ["octrow/a"]\nboost_budget = 7\n')
    monkeypatch.setattr(cli, "_config", lambda **kw: config.load(f, **kw))
    config.BOOST_FILE.write_text("2099-01-01T00:00:00+05:00 99\n")  # a live earlier boost
    cli.main(["--boost", "23:45"])
    assert cli.BOOST_FILE.read_text() == "2026-12-10T23:45:00+05:00 7\n"
    monkeypatch.setattr(cli, "_config", lambda **_: None)
    cli.main(["--boost", "23:45"])
    assert cli.BOOST_FILE.read_text().endswith(f" {config.DEFAULT_BOOST_BUDGET}\n")


def test_a_boost_file_that_is_not_utf8_is_ignored_and_can_be_overwritten(tmp_path):
    config.BOOST_FILE.write_bytes(b"\xff\xfe 3")
    assert config.load(cfg_file(tmp_path)).boost_budget == 7
    config.write_boost(config.BOOST_FILE, datetime(2026, 12, 11, 3, 0, tzinfo=TZ), 5)
    assert config.BOOST_FILE.read_text().endswith(" 5\n")
    assert not config.BOOST_FILE.with_name("BOOST.tmp").exists()


def test_an_explicit_offset_beats_the_shells_zone(ctl, monkeypatch, capsys):
    utc_now = datetime(2026, 12, 10, 21, 30, tzinfo=UTC)  # a UTC host
    monkeypatch.setattr(cli, "_now", lambda: utc_now)
    cli.main(["--boost", "02:59+05:00"])
    assert cli.BOOST_FILE.read_text() == "2026-12-11T02:59:00+05:00 15\n"
    out = capsys.readouterr().out
    assert "local time of this shell" not in out
    cli.main(["--boost", "02:59"])
    assert "local time of this shell" in capsys.readouterr().out
    assert cli.BOOST_FILE.read_text() == "2026-12-11T02:59:00+00:00 15\n"


def test_a_boost_of_almost_a_day_is_warned_about(ctl, capsys):
    cli.main(["--boost", "23:29"])  # 1 minute past: the end is 23 h 59 m away
    assert "warning" in capsys.readouterr().err
    cli.main(["--boost", "03:00"])
    assert "warning" not in capsys.readouterr().err


def test_a_missing_systemctl_also_names_the_run_by_hand(ctl, monkeypatch, capsys):
    monkeypatch.setattr(cli.subprocess, "run", Systemctl(missing=True))
    cli.main(["--boost", "03:00"])
    assert "greenkeep --push" in capsys.readouterr().err


def test_stop_pauses_before_it_stops_the_service(ctl, capsys):
    assert cli.main(["--stop"]) == 0
    assert ctl.calls == [(STOP, (True, False))]
    out = capsys.readouterr().out
    assert "PAUSE" in out and "--boost" in out


def test_stop_leaves_the_boost_file_alone(ctl):
    cli.BOOST_FILE.write_text("x")
    cli.main(["--stop"])
    assert cli.BOOST_FILE.read_text() == "x"


@pytest.mark.parametrize("fake", [Systemctl(code=1), Systemctl(missing=True)])
@pytest.mark.parametrize("args", [["--boost", "03:00"], ["--stop"]])
def test_a_failing_systemctl_gives_a_nonzero_exit_and_keeps_the_files(
    ctl, monkeypatch, capsys, fake, args
):
    monkeypatch.setattr(cli.subprocess, "run", fake)
    assert cli.main(args) != 0
    assert "systemctl --user" in capsys.readouterr().err
    assert cli.PAUSE_FILE.exists() == (args == ["--stop"])
    assert cli.BOOST_FILE.exists() == (args != ["--stop"])


@pytest.mark.parametrize(
    "args",
    [
        ["--boost", "03:00", "--stop"],
        ["--boost", "03:00", "octrow/a"],
        ["--boost", "03:00", "--push"],
        ["--stop", "octrow/a"],
        ["--stop", "--push"],
        ["--stop", "--budget", "3"],
        ["--boost", "03:00", "--keep"],
        ["--boost", "03:00", "--model", "x"],
        ["--stop", "--review-model", "x"],
        ["--budget", "-1"],
    ],
)
def test_boost_and_stop_stand_alone(args):
    with pytest.raises(SystemExit):
        cli._parse_args(args)
