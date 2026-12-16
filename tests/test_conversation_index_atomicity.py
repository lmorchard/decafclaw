"""ConversationIndex save atomicity under concurrent readers (#958 CI flake).

The browser scenarios seed conversations from the pytest thread while the
server thread serves requests; a truncate-then-write index save exposed an
empty-file window and the canvas route 404'd. Kept in its own file so the
(ratcheted) tests/test_web_conversations.py does not grow.
"""

import json
import threading

from decafclaw.web.conversations import ConversationIndex


def test_index_save_is_atomic_under_concurrent_read(config):
    """A concurrent reader must never observe a truncated index."""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    seed = index.create("alice", title="Atomicity probe")

    # A payload large enough that each save has an observable write window.
    payload = [
        {
            "conv_id": seed.conv_id,
            "user_id": "alice",
            "title": "x" * 300_000,
            "created_at": seed.created_at,
            "updated_at": seed.updated_at,
        }
    ]

    problems: list[str] = []
    reads = 0
    done = threading.Event()

    def read_loop():
        nonlocal reads
        while not done.is_set():
            try:
                data = json.loads(index.path.read_text())
            except (json.JSONDecodeError, OSError) as e:
                # Record, do not raise: an assert in a thread only kills the
                # thread silently instead of failing the test.
                problems.append(f"{type(e).__name__}: {e}")
            else:
                if not any(d.get("conv_id") == seed.conv_id for d in data):
                    problems.append("index parsed without the seeded conversation")
            reads += 1

    reader = threading.Thread(target=read_loop)
    reader.start()
    try:
        for _ in range(300):
            index._save(payload)
    finally:
        done.set()
        reader.join(timeout=30)

    assert not reader.is_alive(), "reader thread hung"
    assert reads > 0, "reader never observed the index"
    assert not problems, problems[:3]
