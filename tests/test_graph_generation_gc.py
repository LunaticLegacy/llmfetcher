"""Regression coverage for graph generation collection (review L-01).

A graph checkpoint commit spans three steps: write an immutable graph
generation, commit the durable head, then publish the pointer that references
it. Two properties keep that commit atomic and self-consistent:

- the pointer-rename retry never releases the checkpoint lock, so no second
  writer can commit a newer generation in the middle of the first commit;
- the generation sweep never deletes the generation the canonical head
  references, so a commit that was overtaken anyway (another process) cannot
  leave the database pointing at a graph file that no longer exists.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from llmfetcher.context_handlers.base import checkpoint_lock
from llmfetcher.context_handlers.durable import DurableContextStore
from llmfetcher.graph_memory.handler import (
    GraphContextHandler,
    stale_graph_generations,
)

# Captured before any test patches ``os.replace`` through the context handler
# module, so the side effect below can still perform the real rename.
_REAL_REPLACE = os.replace
_GRAPH_SUFFIX = ".graph.json"
# Long enough for the probing writer below to observe the retry window.
_RETRY_DELAY = 0.5


def _handler() -> GraphContextHandler:
    """Build a graph handler whose compaction fetcher is never called."""
    return GraphContextHandler(compacting_fetcher=MagicMock())


def _database(path: Path) -> Path:
    """Return the durable sidecar database of ``path``."""
    return path.with_suffix(path.suffix + ".sqlite3")


def _head_graph(path: Path) -> str | None:
    """Return the graph generation the durable head currently references."""
    head = DurableContextStore(_database(path)).head()
    graph = head.handler_state.get("graph_checkpoint")
    return graph if isinstance(graph, str) else None


class GraphGenerationCollectionTests(unittest.TestCase):
    def test_overtaken_save_keeps_the_committed_generation(self) -> None:
        """A denied pointer rename holds its lock and keeps the head graph."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "context.json"
            first = _handler()
            self.assertTrue(first.save(path))
            second = _handler()
            self.assertTrue(second.load(path))

            denied = threading.Event()

            def replace(temporary, target, *args, **kwargs):
                if Path(target) == path and not denied.is_set():
                    denied.set()
                    raise PermissionError(13, "denied once")
                return _REAL_REPLACE(temporary, target, *args, **kwargs)

            results: dict[str, bool] = {}

            def save_first() -> None:
                results["first"] = first.save(path)

            def save_second() -> None:
                self.assertTrue(second.load(path))
                results["second"] = second.save(path)

            with patch(
                "llmfetcher.context_handlers.base.os.replace", side_effect=replace
            ), patch(
                "llmfetcher.context_handlers.base._REPLACE_DELAY", _RETRY_DELAY
            ):
                writer = threading.Thread(target=save_first)
                writer.start()
                self.assertTrue(denied.wait(10))
                # The writer is now inside the rename backoff of a commit whose
                # head is already durable. It must still own the checkpoint
                # lock, otherwise a second writer commits its own generation in
                # the middle of this commit.
                probe = checkpoint_lock(path)
                acquired = probe.acquire(True, 0.05)
                if acquired:
                    probe.release()
                self.assertFalse(
                    acquired,
                    "the pointer rename retry released the checkpoint lock",
                )
                overtaker = threading.Thread(target=save_second)
                overtaker.start()
                overtaker.join(20)
                writer.join(20)

            self.assertEqual({"first": True, "second": True}, results)
            committed = _head_graph(path)
            self.assertIsNotNone(committed)
            generations = sorted(
                item.name
                for item in Path(directory).glob(f"{path.name}{_GRAPH_SUFFIX}.*")
            )
            # The head's generation is reachable and the sweep left no orphan.
            self.assertEqual([committed], generations)
            # A fresh handler restores the pair the head describes.
            restored = _handler()
            self.assertTrue(restored.load(path))

    def test_stale_generations_keep_the_committed_and_published(self) -> None:
        """Only generations no head references are collection candidates."""
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "context.json"
            committed = target.with_name(f"{target.name}{_GRAPH_SUFFIX}.{'a' * 32}")
            published = target.with_name(f"{target.name}{_GRAPH_SUFFIX}.{'b' * 32}")
            orphan = target.with_name(f"{target.name}{_GRAPH_SUFFIX}.{'c' * 32}")
            legacy = target.with_name(f"{target.name}{_GRAPH_SUFFIX}")
            for item in (committed, published, orphan, legacy):
                item.write_text("{}", encoding="utf-8")

            stale = stale_graph_generations(
                target,
                _GRAPH_SUFFIX,
                published=published,
                committed=committed.name,
            )

            self.assertEqual([orphan], stale)

    def test_committed_graph_checkpoint_reads_the_durable_head(self) -> None:
        """The reachable generation comes from the head, not the pointer mirror."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "context.json"
            first = _handler()
            self.assertTrue(first.save(path))
            stale_mirror = json.loads(path.read_text(encoding="utf-8"))

            second = _handler()
            self.assertTrue(second.load(path))
            # The mirror write fails after the database head committed, which
            # is the state a commit leaves behind when its pointer publish is
            # denied past the retry budget.
            with patch(
                "llmfetcher.context_handlers.linear.handler.replace_checkpoint",
                side_effect=PermissionError(13, "denied"),
            ):
                self.assertTrue(second.save(path))

            mirror = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                stale_mirror["checkpoint_generation"],
                mirror["checkpoint_generation"],
            )
            committed = second.linear.committed_graph_checkpoint(path)
            self.assertEqual(_head_graph(path), committed)
            self.assertTrue((Path(directory) / committed).exists())


if __name__ == "__main__":
    unittest.main()
