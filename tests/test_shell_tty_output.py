"""Tests for TTY redraw collapsing in shell output capture (#2777).

Commands like ``gh run watch`` or ``docker pull`` repaint a progress region
with carriage returns and ANSI cursor sequences. Captured verbatim, every
refresh frame becomes another line and floods the tool result / context.
The capture layer (``StreamCollector``) normalizes such streams: carriage
returns overwrite the current line buffer, ANSI cursor/erase sequences are
applied or stripped, and consecutive identical finished lines collapse.
"""

import pytest

from decafclaw.tools.shell_tools import _execute_command
from decafclaw.tty_output import TtyRedrawCollapser


# -- unit: the collapser itself ------------------------------------------------


def test_carriage_return_overwrites_line_buffer():
    c = TtyRedrawCollapser()
    out = c.feed("progress 10%\rprogress 50%\rprogress 100%\n")
    assert out == "progress 100%\n"


def test_shorter_final_frame_keeps_terminal_overwrite_semantics():
    # A terminal does not erase trailing characters on \r alone: the old
    # frame's tail survives unless an erase sequence clears it.
    c = TtyRedrawCollapser()
    out = c.feed("aaaaaaaa\rbb\n")
    assert out == "bbaaaaaa\n"


def test_erase_line_sequence_clears_stale_frame_tail():
    c = TtyRedrawCollapser()
    out = c.feed("progress 100%\r\x1b[Kprogress 50%\n")
    assert out == "progress 50%\n"


def test_ansi_cursor_and_color_sequences_are_stripped():
    c = TtyRedrawCollapser()
    out = c.feed("\x1b[2K\x1b[1;32m✓ done\x1b[0m\n")
    assert out == "✓ done\n"


def test_consecutive_identical_lines_collapse():
    c = TtyRedrawCollapser()
    out = c.feed("status: waiting\nstatus: waiting\nstatus: waiting\nfinal\n")
    assert out == "status: waiting\nfinal\n"


def test_state_survives_chunk_boundaries():
    c = TtyRedrawCollapser()
    assert c.feed("frame one\rfram") == ""
    assert c.feed("e two\n") == "frame two\n"


def test_finish_flushes_open_line_without_newline():
    c = TtyRedrawCollapser()
    assert c.feed("partial\rsettled") == ""
    assert c.finish() == "settled"


def test_finish_is_idempotent():
    c = TtyRedrawCollapser()
    c.feed("done\rfinished\n")
    assert c.finish() == ""
    assert c.finish() == ""


def test_plain_text_passes_through_unchanged():
    c = TtyRedrawCollapser()
    text = "line one\nline two\nline three\n"
    assert c.feed(text) == text
    assert c.finish() == ""


def test_blank_lines_still_break_duplicate_runs():
    c = TtyRedrawCollapser()
    out = c.feed("same\n\nsame\n")
    assert out == "same\n\nsame\n"


# -- end-to-end: the shell tool's capture path ---------------------------------


@pytest.mark.asyncio
async def test_execute_command_collapses_cr_redraw_frames(ctx):
    # Real redraw commands erase the stale frame tail (\x1b[K), like
    # gh run watch / docker pull do when their repaint lands on one line.
    command = "printf 'status: running\\r\\033[Kstatus: waiting\\r\\033[Kstatus: done\\n'"
    result = await _execute_command(ctx, command)
    assert result.text.strip() == "status: done"
    assert "running" not in result.text
    assert "waiting" not in result.text


@pytest.mark.asyncio
async def test_execute_command_collapses_repeated_frames(ctx):
    command = "printf 'X building 1/3\\nX building 2/3\\nX building 2/3\\nX building 3/3\\n'"
    result = await _execute_command(ctx, command)
    assert result.text.count("X building 2/3") == 1
    assert "X building 3/3" in result.text


@pytest.mark.asyncio
async def test_execute_command_strips_ansi_from_output(ctx):
    result = await _execute_command(ctx, "printf '\\033[1;32mok\\033[0m\\n'")
    assert result.text.strip() == "ok"
