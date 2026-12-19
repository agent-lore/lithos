"""Process-lifecycle validation for server startup and shutdown."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path


class TestServerLifecycleValidation:
    """Validation checks that catch process-exit regressions from leaked handles."""

    def test_initialize_shutdown_exits_cleanly_in_subprocess(self, temp_dir: Path) -> None:
        """A real server init/shutdown cycle should let the interpreter exit promptly.

        Regression guard for #172: persistent aiosqlite connections can leave
        worker threads alive after test completion if shutdown misses a handle.
        Running the lifecycle in a subprocess lets this test fail on the exact
        symptom CI saw: the process never exits even though the test body ended.
        """
        repo_root = Path(__file__).resolve().parents[1]
        script = textwrap.dedent(
            f"""
            import asyncio
            from pathlib import Path

            from lithos.config import LithosConfig, StorageConfig
            from lithos.server import LithosServer


            class DummySearch:
                def ensure_semantic_backend_healthy(self):
                    return True, None

                def needs_initial_rebuild(self):
                    return False


            async def main() -> None:
                root = Path({str(temp_dir)!r})
                for index in range(3):
                    config = LithosConfig(
                        storage=StorageConfig(data_dir=root / f"run-{{index}}")
                    )
                    config.ensure_directories()
                    server = LithosServer(config)
                    server.search = DummySearch()
                    server.graph.load_cache = lambda: True
                    server._enrich_worker = None

                    await server.initialize()

                    assert server.memory._stats_store._db is not None
                    assert server.edge_store._db is not None

                    await server.memory._stats_store.increment_node_stats(node_id=f"node-{{index}}")
                    await server.edge_store.upsert(
                        from_id=f"from-{{index}}",
                        to_id=f"to-{{index}}",
                        edge_type="related",
                        weight=0.5,
                        namespace="default",
                    )

                    await server.shutdown()

                    assert server.memory._stats_store._db is None
                    assert server.edge_store._db is None

                print("lifecycle-ok")


            asyncio.run(main())
            """
        )
        env = os.environ.copy()
        src_path = str(repo_root / "src")
        existing_pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            src_path
            if not existing_pythonpath
            else os.pathsep.join((src_path, existing_pythonpath))
        )

        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert "lifecycle-ok" in result.stdout

    def test_serve_exits_when_the_startup_rebuild_fails(self, temp_dir: Path) -> None:
        """`lithos serve` must exit, not hang, when startup fails after the stores opened.

        With index.rebuild_on_start a rebuild that fails stops the server. The
        stores opened before the failure hold aiosqlite worker threads; unless
        the CLI shuts the server down, the interpreter waits on them forever and
        a supervisor sees a live process that never serves.
        """
        repo_root = Path(__file__).resolve().parents[1]
        knowledge = temp_dir / "knowledge"
        knowledge.mkdir(parents=True)
        (knowledge / "note.md").write_text(
            "---\n"
            "id: 11111111-1111-4111-8111-111111111111\n"
            "title: Rebuild Failure\n"
            "author: test\n"
            "---\n"
            "A note to embed.\n"
        )
        script = textwrap.dedent(
            f"""
            from unittest.mock import MagicMock, patch

            from lithos.cli import cli
            from lithos.search import ChromaIndex

            with (
                patch("lithos.search.SentenceTransformer", return_value=MagicMock()),
                patch.object(
                    ChromaIndex, "add_document", side_effect=RuntimeError("out of memory")
                ),
            ):
                cli(["--data-dir", {str(temp_dir)!r}, "serve", "--no-watch"])
            """
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith("LITHOS_")}
        src_path = str(repo_root / "src")
        existing_pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            src_path
            if not existing_pythonpath
            else os.pathsep.join((src_path, existing_pythonpath))
        )
        env["LITHOS_INDEX__REBUILD_ON_START"] = "true"
        env["LITHOS_OTEL_ENABLED"] = "false"

        # A hang surfaces as subprocess.TimeoutExpired.
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=repo_root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

        assert result.returncode == 1, result.stderr
        assert "rebuild did not complete" in result.stderr
