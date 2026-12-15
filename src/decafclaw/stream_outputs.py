"""Bounded in-memory accumulation for subprocess stdout/stderr streams (#922, #2444).

Extracted from ``tools/shell_tools.py`` so the shell tool module stops growing
(code-health ratchet, #2442): one :class:`StreamCollector` per pipe decodes
chunks with a streaming UTF-8 incremental decoder, keeps a rolling tail of at
most ``max_bytes`` bytes in memory, and spills the full output to an artifact
file once a limit is exceeded (capped at ``disk_cap`` bytes). On close, a
spilled artifact is rewritten with high-confidence secrets scrubbed
(:func:`decafclaw.output_redaction.scrub_artifact_file`), so a command that
echoes a token never persists it to disk. Memory stays O(max_bytes), never the
full output.
"""

from __future__ import annotations

import codecs
import io
import logging
from collections.abc import Sequence
from pathlib import Path

from . import output_redaction
from .output_truncation import format_size, tail_cut_to_bytes

log = logging.getLogger(__name__)


class StreamCollector:
    """Bounded in-memory accumulator for one subprocess stream (#922).

    Decodes chunks with a streaming UTF-8 incremental decoder (multibyte
    characters split across chunk boundaries stay valid), keeps a rolling tail
    of at most ``max_bytes`` UTF-8 bytes, counts total lines/bytes, and spills
    the full output to an artifact file once a limit is exceeded (capped at
    ``disk_cap`` bytes). Memory stays O(max_bytes), never the full output.
    """

    def __init__(
        self,
        path: Path,
        max_bytes: int,
        disk_cap: int,
        max_lines: int,
        secret_values: Sequence[str] = (),
    ):
        self._path = path
        self._max_bytes = max_bytes
        self._disk_cap = disk_cap
        self._max_lines = max_lines
        self._secret_values = tuple(secret_values)
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._tail = ""  # rolling tail (decoded), bounded to max_bytes
        self._newline_count = 0
        self._open_line = False  # decoded so far doesn't end with a newline
        self.total_bytes = 0  # raw bytes read from the pipe
        self._spill: io.TextIOWrapper | None = None
        self._spilled_bytes = 0
        self.spilled = False  # spill file opened (stays true after close)
        self._spill_failed = False
        self._disk_capped = False

    @property
    def tail(self) -> str:
        return self._tail

    @property
    def total_lines(self) -> int:
        """Line count, splitlines() semantics (a trailing open line counts)."""
        return self._newline_count + (1 if self._open_line else 0)

    @property
    def spilled_path(self) -> Path | None:
        """The artifact path, or None if the stream never spilled (or the
        spill file could not be opened)."""
        return self._path if self.spilled else None

    @property
    def disk_capped(self) -> bool:
        """True once the artifact stopped growing at the disk cap (#922), so a
        reader knows the file holds only a prefix of the stream."""
        return self._disk_capped

    def feed(self, chunk: bytes) -> None:
        """Feed one raw pipe read (EOF is b"" — call finish() instead)."""
        self._feed_text(self._decoder.decode(chunk), len(chunk))

    def finish(self) -> None:
        """Flush the incremental decoder at EOF (a partial multibyte character
        at the end of the stream decodes to U+FFFD — valid, never a crash)."""
        self._feed_text(self._decoder.decode(b"", final=True), 0)

    def _feed_text(self, text: str, raw_bytes: int) -> None:
        self.total_bytes += raw_bytes
        if not text:
            return
        self._newline_count += text.count("\n")
        self._open_line = not text.endswith("\n")

        # Spill decision (once): everything decoded so far is in the tail,
        # because the tail has only been trimmed once a limit was exceeded.
        if (
            self._spill is None
            and not self._spill_failed
            and (self.total_bytes > self._max_bytes or self.total_lines > self._max_lines)
        ):
            self._open_spill()

        # Live spill writes (disk-capped — the file stops growing, the
        # preview keeps collecting).
        if self._spill is not None:
            if self._spilled_bytes >= self._disk_cap:
                if not self._disk_capped:
                    log.warning(
                        f"[stream-output] output artifact {self._path} reached the disk cap "
                        f"({format_size(self._disk_cap)}); stopping writes, preview continues"
                    )
                    self._disk_capped = True
            else:
                try:
                    self._spill.write(text)
                    self._spilled_bytes += len(text.encode("utf-8"))
                except OSError as exc:
                    log.warning(f"[stream-output] output artifact write failed ({self._path}): {exc}")
                    self.close()

        # Rolling tail (bounded to max_bytes, character-aligned).
        self._tail += text
        if len(self._tail.encode("utf-8")) > self._max_bytes:
            self._tail = tail_cut_to_bytes(self._tail, self._max_bytes)

    def _open_spill(self) -> None:
        """Open the artifact and write everything captured so far (the
        untrimmed tail); live chunks follow, so every decoded piece lands in
        the file exactly once."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._spill = open(self._path, "w", encoding="utf-8")
        except OSError as exc:
            log.warning(f"[stream-output] could not open output artifact {self._path}: {exc}")
            self._spill_failed = True
            return
        try:
            self._spill.write(self._tail)
            self._spilled_bytes = len(self._tail.encode("utf-8"))
        except OSError as exc:
            log.warning(f"[stream-output] output artifact write failed ({self._path}): {exc}")
            self.close()
        else:
            self.spilled = True

    def close(self) -> None:
        """Close the spill file (idempotent). Call on every exit path."""
        if self._spill is not None:
            try:
                self._spill.close()
            except OSError as exc:
                log.debug(f"[stream-output] closing output artifact {self._path} failed: {exc}")
            self._spill = None
            if self.spilled and self._spilled_bytes:
                output_redaction.scrub_artifact_file(self._path, self._secret_values)
