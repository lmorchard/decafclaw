"""Collapse TTY redraw output to its final frames (#2777).

Commands like ``gh run watch`` or ``docker pull`` repaint a progress region
with carriage returns and ANSI cursor sequences. Captured verbatim, every
refresh frame becomes another line, flooding tool results and the context
window. :class:`TtyRedrawCollapser` normalizes such streams as they are
captured, with terminal-like semantics:

- Carriage returns overwrite the current line buffer (a shorter final frame
  keeps the older frame's tail, exactly like a terminal, unless an erase
  sequence clears it).
- CSI/OSC escape sequences are consumed: erase (``K``/``J``) and cursor
  position (``G``/``H``/``f``) sequences are applied to the line model,
  everything else (colors, cursor movement, mode switches) is stripped.
- Consecutive identical finished lines collapse (``uniq``-style), so a
  redraw region that ends in repeated frames keeps only one.

The normalizer is stateful and per-stream: feed it decoded text chunks in
order, call :meth:`finish` at EOF to flush the trailing open line.
"""

from __future__ import annotations


class TtyRedrawCollapser:
    """Stateful, per-stream normalizer for CR-driven TTY redraw output.

    Feed decoded text chunks with :meth:`feed`; it returns the normalized
    text ready for accumulation (usually empty while a line is still being
    redrawn). Call :meth:`finish` once at EOF to flush the trailing open
    line; it is idempotent.
    """

    def __init__(self) -> None:
        self._buf: list[str] = []  # current line buffer (terminal row model)
        self._col = 0  # cursor column within the buffer
        self._last_line: str | None = None  # for duplicate-run collapsing
        self._finished = False
        # Escape-sequence state machine (None when outside a sequence).
        self._esc: str | None = None
        self._csi_params = ""

    # -- public API ------------------------------------------------------------

    def feed(self, text: str) -> str:
        """Normalize one decoded chunk; returns the settled text so far."""
        out: list[str] = []
        for ch in text:
            settled = self._step(ch)
            if settled:
                out.append(settled)
        return "".join(out)

    def finish(self) -> str:
        """Flush the trailing open line at EOF (idempotent)."""
        if self._finished:
            return ""
        self._finished = True
        if self._buf:
            return self._end_line(terminate=False)
        return ""

    # -- internals ---------------------------------------------------------------

    def _step(self, ch: str) -> str:
        if ch == "\x1b":
            self._esc = "next"
            self._csi_params = ""
            return ""
        if self._esc is not None:
            self._step_escape(ch)
            return ""
        if ch == "\r":
            self._col = 0
        elif ch == "\n":
            return self._end_line(terminate=True)
        elif ch == "\b":
            self._col = max(0, self._col - 1)
        elif ch == "\x0c":  # form feed: a full-screen redraw drops the row
            self._buf = []
            self._col = 0
        elif ord(ch) < 0x20 and ch != "\t":
            pass  # other control characters carry no text
        else:
            self._write_char(ch)
        return ""

    def _step_escape(self, ch: str) -> None:
        state = self._esc
        if state == "next":
            if ch == "[":
                self._esc = "csi"
            elif ch == "]":
                self._esc = "osc"
            elif ord(ch) >= 0x20:
                self._esc = None  # two-character escape (e.g. ESC M)
            # else: stay in "next" (control sequence introducers)
        elif state == "csi":
            if ch == ";":
                self._csi_params += ch
            elif "0" <= ch <= "9" or ch in "<=>?":
                self._csi_params += ch
            elif 0x40 <= ord(ch) <= 0x7E:
                self._apply_csi(ch)
                self._esc = None
                self._csi_params = ""
            else:
                self._esc = "next"  # unrecognized; resync on the next ESC
        elif state == "osc":
            if ch == "\x07":  # BEL terminates
                self._esc = None
            elif ch == "\x1b":
                self._esc = "st"  # string terminator may follow
        elif state == "st":
            self._esc = None  # consumed whatever follows (usually "\\")

    def _apply_csi(self, final: str) -> None:
        params = [p for p in self._csi_params.split(";")]
        if "?" in self._csi_params or "<" in self._csi_params:
            return  # private mode (e.g. ?25l hide cursor): nothing to model
        nums = [int(p) if p.isdigit() else None for p in params]

        if final == "K":  # erase in line: 0 = to end, 1 = to start, 2 = all
            mode = nums[0] if nums and nums[0] is not None else 0
            if mode == 0:
                del self._buf[self._col :]
            elif mode == 1:
                for _ in range(min(self._col, len(self._buf))):
                    self._buf.pop(0)
                self._col = 0
            else:
                self._buf = []
                self._col = 0
        elif final == "J":  # erase in display: model the settled row only
            mode = nums[0] if nums and nums[0] is not None else 0
            if mode == 1:
                for _ in range(min(self._col, len(self._buf))):
                    self._buf.pop(0)
                self._col = 0
            elif mode in (0, 2, 3):
                self._buf = []
                self._col = 0
        elif final in ("G", "H", "f"):  # cursor position (column matters here)
            if final == "G":
                col = nums[0] if nums and nums[0] is not None else 1
            else:
                col = nums[1] if len(nums) > 1 and nums[1] is not None else 1
            self._col = max(0, col - 1)

    def _write_char(self, ch: str) -> None:
        if self._col < len(self._buf):
            self._buf[self._col] = ch
        else:
            while len(self._buf) < self._col:
                self._buf.append(" ")
            self._buf.append(ch)
        self._col += 1

    def _end_line(self, terminate: bool) -> str:
        line = "".join(self._buf)
        self._buf = []
        self._col = 0
        if line:
            if line == self._last_line:
                return ""  # duplicate redraw frame: collapse
            self._last_line = line
        else:
            self._last_line = None  # a blank line breaks duplicate runs
        return line + ("\n" if terminate else "")
