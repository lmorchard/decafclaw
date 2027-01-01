"""Deterministic operation-count performance contracts (#2835).

Some regressions are not wrong answers but operation counts that grow with
input size: one scan per item instead of one scan, one frame per token
instead of one frame, one read per call instead of one read per file. The
behavioral unit tests still pass — the output is correct — while the host
pays for the growth. Wall-clock timing tests catch growth too, but they are
flaky in CI: machine load moves the needle without any code change.

These contracts count operations through a counting seam and compare the
count at two input sizes, N and 10N. A count that grows with input size is
the regression; the assertion is deterministic and runs in ordinary
unit-test time, so nothing can deselect or time it out.

Usage — wrap the seam, run the target at both scales, assert:

    from pathlib import Path

    from tests.perf_contracts import counting_seam, scale_invariant

    seam, calls = counting_seam(Path.rglob, matches=lambda self, pattern: pattern == "*.md")
    monkeypatch.setattr(Path, "rglob", seam)

    def run(scale):
        stage_items(3 * scale)
        before = len(calls)
        run_target()
        return len(calls) - before

    scale_invariant(run, issue=2324, seam='Path.rglob("*.md")')

For awaitable targets use ``async_scale_invariant``; when the count
legitimately grows linearly with input (one read per staged file), pass
``ceiling=<count at 10N>`` instead of relying on equality.

Writing rules (full guidance in ``docs/testing/testing.md``):

- Name the regression and the issue it guards — in the test docstring and
  in the driver's ``issue=`` argument, which carries both into the failure.
- Assert a count at two sizes, never elapsed time.
- Keep each contract beside its subject's existing tests, not in a
  per-subject file.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable


def counting_seam(original: Callable, matches: Callable | None = None) -> tuple[Callable, list]:
    """Wrap ``original`` so every call is recorded in the returned ``calls`` list.

    Returns ``(wrapper, calls)``. The wrapper behaves exactly like
    ``original`` — it only records. ``matches`` is an optional predicate
    receiving the same arguments; when given, only matching calls are
    recorded, which lets one seam count a kind of file read or a frame type
    while passing everything through.

    Sync and async callables both work: an ``async def`` original produces an
    ``async def`` wrapper, so awaiting the seam still awaits the original.
    """
    calls: list[tuple[tuple, dict]] = []

    def _record(args: tuple, kwargs: dict) -> None:
        if matches is None or matches(*args, **kwargs):
            calls.append((args, kwargs))

    if inspect.iscoroutinefunction(original):

        async def wrapper(*args, **kwargs):
            _record(args, kwargs)
            return await original(*args, **kwargs)

    else:

        def wrapper(*args, **kwargs):
            _record(args, kwargs)
            return original(*args, **kwargs)

    return wrapper, calls


def _assert_counts(small: int, large: int, *, issue: int, seam: str, ceiling: int | None) -> None:
    if ceiling is None:
        assert large == small, (
            f"#{issue}: {seam} grew from {small} operations at N to {large} at 10N — "
            "operation count must not scale with input size"
        )
    else:
        assert large <= ceiling, (
            f"#{issue}: {seam} recorded {large} operations at 10N, over the ceiling of "
            f"{ceiling} — operation count grew with input size"
        )


def scale_invariant(run: Callable[[int], int], *, issue: int, seam: str, ceiling: int | None = None) -> None:
    """Sync scale driver: calls ``run(1)`` then ``run(10)`` and asserts the counts.

    ``run(scale)`` performs the target's work at that scale and returns the
    number of operations it recorded. Without ``ceiling`` the two counts must
    be identical — the count must not grow with input size. With ``ceiling``
    the 10N count must be at most ``ceiling``, for counts that legitimately
    grow linearly (one read per staged file, for example).

    The failure message names the guarded issue and the seam that grew.
    """
    _assert_counts(run(1), run(10), issue=issue, seam=seam, ceiling=ceiling)


async def async_scale_invariant(
    run: Callable[[int], object], *, issue: int, seam: str, ceiling: int | None = None
) -> None:
    """Async twin of :func:`scale_invariant` for awaitable targets.

    ``run(scale)`` must be a coroutine returning the recorded count.
    """
    _assert_counts(await run(1), await run(10), issue=issue, seam=seam, ceiling=ceiling)
