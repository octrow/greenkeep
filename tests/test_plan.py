from types import SimpleNamespace

import pytest

from greenkeep import plan

TRACKED = {
    "src/a.py",
    "src/b.py",
    "src/pkg/dup.py",
    "lib/dup.py",
    "tests/test_a.py",
    "backend/tests/test_b.py",
    "README.md",
    "tests/helpers.py",
    "src/pkg/helpers.py",
}


def ws_with(tmp_path, text: str, name: str = "PLAN.md", bare: bool = False):
    (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text(text if bare else f"## Bugs\n{text}")
    return SimpleNamespace(root=tmp_path, tracked=lambda: frozenset(TRACKED))


def test_an_open_item_with_path_and_line_is_a_finding(tmp_path):
    ws = ws_with(tmp_path, "- [ ] `src/a.py:42` crashes on empty input\n")
    (f,) = plan.collect(ws)
    assert (f.kind, f.rule, f.path, f.line) == ("plan", "plan", "src/a.py", 42)
    assert f.message == "`src/a.py:42` crashes on empty input"
    assert f.title.endswith("(src/a.py:42)")
    assert f.fingerprint.startswith("plan:")


@pytest.mark.parametrize(
    ("token", "line"),
    [
        ("src/a.py", 0),
        ("src/a.py:273-278", 273),
        ("src/a.py:~305", 305),
        ("src/a.py:7", 7),
        ("src/a.py:98,155", 98),
        ("src/a.py:42-52", 42),
    ],
)
def test_the_line_is_the_first_number_of_the_suffix(tmp_path, token, line):
    (f,) = plan.collect(ws_with(tmp_path, f"- [ ] bug in `{token}`\n"))
    assert f.path == "src/a.py" and f.line == line


@pytest.mark.parametrize(
    "item",
    [
        "no path at all",
        "`README.md:3` not python",
        "`src/zzz.py:3` not tracked",
        "`dup.py:3` two files end with it",
        "`tests/test_a.py:19` a test file",
        "`test_a.py` a test file by its basename",
        "`backend/tests/test_b.py:215` a test file",
        "not confirmed live `src/a.py`",
        "#7 ✅ 2026-11-05 half done `src/a.py`",
        "two files `src/a.py:1`, `src/b.py:2`",
        "#4, #5 two bugs in `src/a.py`",
        "`helpers.py` is ambiguous with its test twin",
        "`src/a.py:3` вопрос владельцу",
        "`src/a.py:3` the Owner decides",
        "`src/a.py:3` unconfirmed claim",
        "`src/a.py:3` не подтверждено",
    ],
)
def test_items_without_a_tracked_python_path_or_with_a_skip_word_are_skipped(tmp_path, item):
    assert plan.collect(ws_with(tmp_path, f"- [ ] {item}\n")) == []


def test_ticked_items_tables_and_numbered_lists_are_not_parsed(tmp_path):
    text = "- [x] `src/a.py:1` done\n| 1 | `src/a.py:2` bug |\n1. `src/a.py:3` bug\n"
    assert plan.collect(ws_with(tmp_path, text)) == []


def test_items_come_in_document_order_and_may_be_indented(tmp_path):
    text = "- [ ] second `src/b.py`\n  - [ ] first `src/a.py`\n"
    found = plan.collect(ws_with(tmp_path, text))
    assert [f.path for f in found] == ["src/b.py", "src/a.py"]


def test_docs_plan_is_read_when_there_is_no_root_plan(tmp_path):
    ws = ws_with(tmp_path, "- [ ] bug `src/a.py:1`\n", "docs/PLAN.md")
    assert len(plan.collect(ws)) == 1


def test_no_plan_file_no_findings(tmp_path):
    assert plan.collect(SimpleNamespace(root=tmp_path, tracked=lambda: frozenset(TRACKED))) == []


def test_fingerprint_is_stable_and_follows_the_text(tmp_path):
    (a,) = plan.collect(ws_with(tmp_path, "- [ ] bug `src/a.py:1`\n"))
    (same,) = plan.collect(ws_with(tmp_path, "\n\n-   [ ]   bug  `src/a.py:1`  \n"))
    (reworded,) = plan.collect(ws_with(tmp_path, "- [ ] worse bug `src/a.py:1`\n"))
    assert a.fingerprint == same.fingerprint != reworded.fingerprint


def test_tick_rewrites_only_the_item_found_by_its_fingerprint(tmp_path):
    text = "- [ ] other `src/b.py`\n\n  - [ ] bug `src/a.py:1`\n"
    ws = ws_with(tmp_path, text)
    f = plan.collect(ws)[1]
    # the line moved since the baseline: the fingerprint still finds it
    (tmp_path / "PLAN.md").write_text("## Bugs\nnew line\n" + text)
    assert plan.tick(tmp_path, f.fingerprint, "2026-12-10") == "PLAN.md"
    assert (tmp_path / "PLAN.md").read_text() == (
        "## Bugs\nnew line\n- [ ] other `src/b.py`\n\n  - [x] ✅ 2026-12-10 bug `src/a.py:1`\n"
    )


def test_tick_of_a_missing_item_changes_nothing(tmp_path):
    ws_with(tmp_path, "- [ ] bug `src/a.py:1`\n")
    assert plan.tick(tmp_path, "plan:nope", "2026-12-10") is None
    assert (tmp_path / "PLAN.md").read_text() == "## Bugs\n- [ ] bug `src/a.py:1`\n"


def test_a_basename_or_path_tail_names_the_one_tracked_file_ending_with_it(tmp_path):
    (f,) = plan.collect(ws_with(tmp_path, "- [ ] bug in `b.py:4`\n"))
    assert (f.path, f.line) == ("src/b.py", 4)
    (f,) = plan.collect(ws_with(tmp_path, "- [ ] bug in `pkg/dup.py`\n"))
    assert f.path == "src/pkg/dup.py"


def test_a_test_path_or_an_ambiguous_token_is_passed_over_for_the_next_one(tmp_path):
    text = "- [ ] `tests/test_a.py:1` and `dup.py` and `a.py:9`\n"
    (f,) = plan.collect(ws_with(tmp_path, text))
    assert (f.path, f.line) == ("src/a.py", 9)


def test_only_items_under_a_bugs_heading_are_read(tmp_path):
    text = (
        "# Plan\n- [ ] `src/a.py` top\n## Plans and features\n- [ ] `src/a.py` feature\n"
        "## Баги\n- [ ] `src/b.py` bug\n### Details\n- [ ] `src/b.py:2` deeper\n"
        "## Ideas\n- [ ] `src/a.py` idea\n# Bugs again\n- [ ] `src/a.py:5` last\n"
    )
    found = plan.collect(ws_with(tmp_path, text, bare=True))
    assert [f.line for f in found] == [0, 5]  # a deeper heading ends the section too
    assert plan.collect(ws_with(tmp_path, "# Plan\n- [ ] `src/a.py` x\n", bare=True)) == []


def test_fenced_lines_are_not_items_or_headings(tmp_path):
    text = "```\n- [ ] `src/a.py` in a fence\n```\n~~~\n## Ideas\n~~~\n- [ ] `src/b.py` real\n"
    found = plan.collect(ws_with(tmp_path, text))
    assert [f.path for f in found] == ["src/b.py"]


def test_tick_keeps_every_other_byte_crlf_stray_bytes_and_unicode_separators(tmp_path):
    body = (
        b"## Bugs\r\nlatin-1 \xe9 here\r\n- [ ] first `src/a.py:1` has a\xe2\x80\xa8separator\r\n"
        b"- [ ] second `src/b.py`\r\n\x0c\r\n"
    )
    (tmp_path / "PLAN.md").write_bytes(body)
    ws = SimpleNamespace(root=tmp_path, tracked=lambda: frozenset(TRACKED))
    found = plan.collect(ws)
    assert [f.path for f in found] == ["src/a.py", "src/b.py"]
    assert plan.tick(tmp_path, found[0].fingerprint, "2026-12-10") == "PLAN.md"
    want = body.replace(b"- [ ] first", "- [x] ✅ 2026-12-10 first".encode())
    assert (tmp_path / "PLAN.md").read_bytes() == want


@pytest.mark.parametrize(
    "text",
    [
        "## Debugging notes\n- [ ] `src/a.py` x\n",
        "## Ideas (not bugs)\n- [ ] `src/a.py` x\n",
        "# Plan: bugs, features, ideas\n- [ ] `src/a.py` x\n",
        "# Bugs\n## Ideas\n- [ ] `src/a.py` x\n",
        "## Bugs\n### Sub\n- [ ] `src/a.py` deeper section ends the bugs one\n",
        "## Bugs\nIdeas\n-----\n- [ ] `src/a.py` setext heading ends it\n",
        "## Bugs\n<!--\n- [ ] `src/a.py` commented out\n-->\n",
        "## Bugs\n<!-- one line -->\n## Ideas\n- [ ] `src/a.py` x\n",
    ],
)
def test_only_a_heading_that_starts_with_the_bugs_word_opens_a_section(tmp_path, text):
    assert plan.collect(ws_with(tmp_path, text, bare=True)) == []


@pytest.mark.parametrize("heading", ["## Known bugs", "# Баги", "### Open bug", "## **Bugs**"])
def test_bugs_headings_of_any_level_open_a_section(tmp_path, heading):
    text = f"{heading}\n- [ ] `src/a.py` x\n- [ ] `src/b.py` y\n"
    assert len(plan.collect(ws_with(tmp_path, text, bare=True))) == 2


def test_an_item_after_a_comment_block_is_still_read_and_ticked(tmp_path):
    text = "## Bugs\n<!--\n- [ ] `src/a.py` hidden\n-->\n- [ ] `src/b.py` shown\n"
    (f,) = plan.collect(ws_with(tmp_path, text, bare=True))
    assert f.path == "src/b.py"
    hidden = plan._fingerprint("`src/a.py` hidden")
    assert plan.tick(tmp_path, hidden, "2026-12-10") is None


@pytest.mark.parametrize(
    "item",
    [
        "Risks: нет блокировки `src/a.py`",
        "MEDIUM (риск): `src/a.py:3` x",
        "гонка безвредна `src/a.py`",
        "Known false positive: `src/a.py` recheck when more cash data arrives",
        "harmless `src/a.py`",
    ],
)
def test_risks_and_harmless_notes_are_not_bugs(tmp_path, item):
    assert plan.collect(ws_with(tmp_path, f"- [ ] {item}\n")) == []


def test_tick_leaves_a_stray_byte_in_the_ticked_line_alone(tmp_path):
    (tmp_path / "PLAN.md").write_bytes(b"## Bugs\n- [ ] caf\xe9 bug `src/a.py:3`\n")
    ws = SimpleNamespace(root=tmp_path, tracked=lambda: frozenset(TRACKED))
    (f,) = plan.collect(ws)
    assert plan.tick(tmp_path, f.fingerprint, "2026-12-10") == "PLAN.md"
    assert (tmp_path / "PLAN.md").read_bytes() == (
        b"## Bugs\n- [x] \xe2\x9c\x85 2026-12-10 caf\xe9 bug `src/a.py:3`\n"
    )
