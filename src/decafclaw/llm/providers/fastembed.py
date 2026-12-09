"""Worker-isolated embedding provider backed by fastembed (ONNX Runtime on CPU).

Keeps vault text on the local machine: no HTTP request, no cloud credentials.
The model weights are downloaded from Hugging Face on first use and cached on
disk; after that the provider works offline.

ONNX Runtime memory and CPU-bound inference run inside a dedicated worker
child process instead of the main daemon process, so embedding work cannot
starve interactive chat, WebSocket streaming, or the ``/ping`` liveness canary
(#2353). The worker starts lazily on the first embedding request (never at
daemon startup) and is recycled after an idle timeout or when its peak RSS
exceeds a configurable ceiling, bounding memory on low-memory hosts.

``fastembed`` is imported lazily *inside the worker*, so a broken or missing
install surfaces as an actionable log message (and a ``None`` result) rather
than an import error at startup. The async interface (``embed``/``embed_batch``)
is unchanged, so ``embed_texts``, bulk ``reindex``, tests, and the HTTP
embedding providers behave exactly as before.
"""

import asyncio
import atexit
import logging
import multiprocessing
import threading
import time
from multiprocessing.process import BaseProcess
from typing import Any, ClassVar, Protocol

from ..types import ModelInfo

try:  # Unix-only; RSS recycling is a no-op where resource is unavailable.
    import resource as _resource
except ImportError:  # pragma: no cover - non-Unix platforms
    _resource = None

log = logging.getLogger(__name__)

# Recycle the worker after this much idle time (checked on the next request).
DEFAULT_WORKER_IDLE_TIMEOUT_SEC = 300.0
# Recycle the worker once its peak RSS exceeds this many MiB; 0 disables.
DEFAULT_WORKER_MAX_RSS_MB = 0


class _EmbeddingModel(Protocol):
    """The slice of ``fastembed.TextEmbedding`` this provider uses."""

    def embed(self, documents: list[str], **kwargs) -> Any: ...


def _load_embedding_model(model_name: str) -> _EmbeddingModel:
    """Import fastembed and load ``model_name``. Runs inside the worker child.

    Load failures are not cached, so a corrected model name or a recovered
    network retries on the next request.
    """
    from fastembed import TextEmbedding

    return TextEmbedding(model_name=model_name)


def _worker_peak_rss_bytes() -> int:
    """This process's peak RSS in bytes (0 where unavailable)."""
    if _resource is None:
        return 0
    try:
        usage = _resource.getrusage(_resource.RUSAGE_SELF)
    except (OSError, ValueError):  # pragma: no cover - defensive
        return 0
    # Linux/macOS report kilobytes; platforms reporting bytes are close enough
    # for a ceiling heuristic.
    return usage.ru_maxrss * 1024


def _worker_main(child_conn: Any, max_rss_bytes: int) -> None:
    """Serve embed requests over ``child_conn`` until the parent closes it.

    Each request is ``(model, texts)``; each response is
    ``(vectors_or_None, error_or_None, rss_exceeded)``. The child stays
    silent: the parent owns logging so worker output never bypasses the
    daemon's log configuration.
    """
    models: dict[str, _EmbeddingModel] = {}
    while True:
        try:
            model_name, texts = child_conn.recv()
        except (EOFError, OSError):
            return  # parent terminated us or closed the pipe
        error: str | None = None
        vectors: list[list[float]] | None = None
        try:
            model = models.get(model_name)
            if model is None:
                model = _load_embedding_model(model_name)
                models[model_name] = model
            vectors = [[float(value) for value in vector] for vector in model.embed(list(texts))]
        except ImportError as exc:
            error = (
                f"Embedding provider 'fastembed' is configured but the package is not installed ({exc}). "
                "Install it with 'uv sync' (it is a project dependency) or 'pip install fastembed'."
            )
        except Exception as exc:
            error = (
                f"fastembed could not load model '{model_name}': {exc}. Check the model name against "
                "fastembed's supported models (TextEmbedding.list_supported_models()) and that "
                "Hugging Face is reachable for the first-time weight download."
            )
        rss_exceeded = bool(max_rss_bytes) and _worker_peak_rss_bytes() > max_rss_bytes
        try:
            child_conn.send((vectors, error, rss_exceeded))
        except (OSError, ValueError):
            return  # parent is gone; nothing left to serve


class _SubprocessWorker:
    """A lazily started, recyclable child process that runs fastembed inference.

    One worker serves requests serially: ONNX inference is CPU-bound, so a
    single process already uses the machine's cores efficiently, and callers
    queue on ``_lock``. The spawn start method avoids forking the (threaded)
    daemon process; the worker is a daemon process, so it is terminated when
    the parent exits even without an explicit ``close()``.
    """

    def __init__(
        self,
        *,
        idle_timeout_sec: float = DEFAULT_WORKER_IDLE_TIMEOUT_SEC,
        max_rss_mb: int = DEFAULT_WORKER_MAX_RSS_MB,
    ) -> None:
        self._idle_timeout_sec = idle_timeout_sec
        self._max_rss_bytes = max(0, max_rss_mb) * 1024 * 1024
        self._ctx = multiprocessing.get_context("spawn")
        self._proc: BaseProcess | None = None
        self._parent_conn: Any = None
        self._lock = threading.Lock()
        self._last_used = 0.0
        self._recycle_pending = False
        self._atexit_registered = False

    @property
    def running(self) -> bool:
        """True while a worker child process is alive."""
        return self._proc is not None and self._proc.is_alive()

    def close(self) -> None:
        """Terminate the worker child process, if any. The next call relaunches."""
        with self._lock:
            self._stop()

    def call(self, model: str, texts: list[str]) -> list[list[float]] | None:
        """Run one embed pass in the worker; ``None`` signals failure."""
        with self._lock:
            try:
                return self._call_locked(model, texts)
            finally:
                self._last_used = time.monotonic()

    def _call_locked(self, model: str, texts: list[str]) -> list[list[float]] | None:
        self._recycle_if_idle()
        if self._recycle_pending or self._proc is None or not self._proc.is_alive():
            self._stop()
            self._start()
        assert self._parent_conn is not None
        try:
            self._parent_conn.send((model, texts))
            vectors, error, rss_exceeded = self._parent_conn.recv()
        except (EOFError, OSError) as exc:
            log.error(
                "fastembed worker process ended unexpectedly (%s); the next embed call starts a fresh worker.",
                exc,
            )
            self._stop()
            return None
        if rss_exceeded:
            log.warning(
                "fastembed worker exceeded its RSS ceiling (%d MiB); recycling before the next embed call.",
                self._max_rss_bytes // (1024 * 1024),
            )
            self._recycle_pending = True
        if error:
            log.error("%s", error)
            return None
        return vectors

    def _recycle_if_idle(self) -> None:
        if self._proc is None:
            return
        idle_sec = time.monotonic() - self._last_used
        if idle_sec > self._idle_timeout_sec:
            log.info("fastembed worker idle for %.0fs; recycling before the next embed call.", idle_sec)
            self._stop()

    def _start(self) -> None:
        parent_conn, child_conn = multiprocessing.Pipe()
        proc = self._ctx.Process(
            target=_worker_main,
            args=(child_conn, self._max_rss_bytes),
            name="decafclaw-fastembed-worker",
            daemon=True,
        )
        proc.start()
        child_conn.close()  # the parent only needs its own end
        self._parent_conn = parent_conn
        self._proc = proc
        if not self._atexit_registered:
            self._atexit_registered = True
            atexit.register(self._stop)
        log.debug("Started fastembed worker process (pid=%s)", proc.pid)

    def _stop(self) -> None:
        if self._proc is None:
            return
        if self._parent_conn is not None:
            try:
                self._parent_conn.close()
            except OSError as exc:
                log.debug("fastembed worker pipe close: %s", exc)
        self._proc.terminate()
        self._proc.join(timeout=10)
        if self._proc.is_alive():  # pragma: no cover - terminate should win
            log.warning("fastembed worker (pid=%s) ignored terminate; killing.", self._proc.pid)
            self._proc.kill()
            self._proc.join(timeout=5)
        self._proc = None
        self._parent_conn = None


class FastembedProvider:
    """Provider that embeds text locally with fastembed's ONNX models.

    Inference runs in a lazily started worker child process (#2353); the
    async interface is unchanged, so callers cannot tell the difference
    beyond the isolation.
    """

    # Not a chat model source: model-catalog discovery skips it. Declared for
    # the Provider contract; embeddings never carry inline documents (#2259).
    embedding_only = True
    inline_document_mime_types: ClassVar[frozenset[str]] = frozenset()

    def __init__(
        self,
        *,
        worker_idle_timeout_sec: float = DEFAULT_WORKER_IDLE_TIMEOUT_SEC,
        worker_max_rss_mb: int = DEFAULT_WORKER_MAX_RSS_MB,
    ) -> None:
        self._worker = _SubprocessWorker(
            idle_timeout_sec=worker_idle_timeout_sec,
            max_rss_mb=worker_max_rss_mb,
        )

    async def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        streaming: bool = False,
        on_chunk: Any = None,
        cancel_event: asyncio.Event | None = None,
        timeout: int = 300,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """fastembed is embeddings-only; completions belong to another provider."""
        raise NotImplementedError("FastembedProvider does not support chat completions")

    async def get_model_info(
        self,
        model: str,
        *,
        timeout: int = 30,
        **kwargs: Any,
    ) -> ModelInfo | None:
        """No model metadata to report — local embedding model only."""
        return None

    def default_context_window(self, model: str) -> int | None:
        """Embedding models have no context window; not a chat provider."""
        return None

    def close(self) -> None:
        """Release the worker child process; the next embed call relaunches it."""
        self._worker.close()

    def _embed_sync(self, model: str, texts: list[str]) -> list[list[float]] | None:
        return self._worker.call(model, texts)

    async def embed(
        self,
        model: str,
        text: str,
        *,
        timeout: int = 30,
        **kwargs,
    ) -> list[float] | None:
        vectors = await asyncio.to_thread(self._embed_sync, model, [text])
        if not vectors:
            return None
        return vectors[0]

    async def embed_batch(
        self,
        model: str,
        texts: list[str],
        *,
        timeout: int = 30,
        **kwargs,
    ) -> list[list[float]] | None:
        """Embed many texts in one ONNX pass. Returns ``None`` on failure."""
        if not texts:
            return []
        return await asyncio.to_thread(self._embed_sync, model, list(texts))
