import pytest

pytest_plugins = ["nicegui.testing.user_plugin"]  # temp storage path for the page tests


@pytest.fixture(autouse=True)
def git_identity(monkeypatch):
    """The end-to-end tests commit in throwaway repos; CI runners have no git identity."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")


@pytest.fixture(autouse=True)
def own_run_lock(monkeypatch, tmp_path):
    """`greenkeep --push` takes a lock: never the owner's, and never another test worker's."""
    monkeypatch.setattr("greenkeep.cli.RUN_LOCK", tmp_path / "run.lock")


@pytest.fixture(autouse=True)
def own_boost_file(monkeypatch, tmp_path):
    """`config.load` reads the BOOST file: never the owner's."""
    monkeypatch.setattr("greenkeep.config.BOOST_FILE", tmp_path / "BOOST")
