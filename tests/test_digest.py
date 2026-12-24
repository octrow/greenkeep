import pytest

from greenkeep import digest
from greenkeep.digest import Digest


def test_digest_text_lists_only_nonempty_sections():
    d = Digest(merged=["repo-scout: tests for x (PR #10)"], problems=["jobs: red baseline"])
    text = d.text(budget_left=2)
    assert text.startswith("greenkeep: 1 merged, 0 parked, 1 problems; budget left today: 2")
    assert "Merged:\n• repo-scout" in text and "Needs you" not in text


def test_quiet_line_names_only_the_repos_waiting_for_budget():
    d = Digest(clean=9, waiting=["jobs", "chat-watch"], cooling=1)
    assert d.text(budget_left=0).endswith(
        "Quiet: 9 clean, 2 waiting for budget (jobs, chat-watch), 1 in cool-down"
    )
    assert "Quiet" not in Digest().text(budget_left=3)


def test_repos_whose_ci_github_did_not_start_share_one_problem_line():
    d = Digest(billing=["jobs", "chat-watch"])
    text = d.text(budget_left=1)
    assert "0 problems, 2 need you" not in text and "1 need you" in text
    assert "Needs you:\n• CI does not start (GitHub Actions billing): jobs, chat-watch" in text
    assert "Problems" not in text


def test_needs_you_comes_right_after_the_header_and_counts_in_it():
    d = Digest(
        merged=["a: fix"],
        parked=["a: hard"],
        problems=["a: cool-down until 2026-12-17"],
        owner=["a: has no LICENSE: pick one"],
        billing=["a"],
    )
    text = d.text(budget_left=2)
    head, *_ = text.splitlines()
    assert head == ("greenkeep: 1 merged, 1 parked, 1 problems, 2 need you; budget left today: 2")
    order = [text.index(t) for t in ("Needs you:", "Merged:", "Gave up:", "Problems:")]
    assert order == sorted(order) and text.splitlines()[2] == "Needs you:"


def test_the_header_has_no_need_you_count_when_nothing_needs_the_owner():
    assert "need you" not in Digest(problems=["x"]).text(budget_left=1)


@pytest.mark.parametrize(
    ("token", "telegram_ok", "delivered"),
    [("t", True, True), ("t", False, False), ("", False, True)],
)
def test_send_says_whether_the_owner_got_it(monkeypatch, token, telegram_ok, delivered):
    # a failed Telegram falls back to a desktop note with the header only: not delivered.
    # With no Telegram set up, the desktop and the log are the channel
    monkeypatch.setenv(digest.TOKEN_ENV, token)
    monkeypatch.setenv(digest.CHAT_ENV, "1")
    monkeypatch.setattr(digest, "bot_send", lambda *_: telegram_ok)
    monkeypatch.setattr(digest, "notify", lambda *_: None)
    assert digest.send("greenkeep: x") is delivered
