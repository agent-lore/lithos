"""Chroma's anonymized usage telemetry stays off for every client Lithos opens.

Chroma itself disables telemetry whenever ``pytest`` is imported, so these
tests check the settings Lithos passes, not whether PostHog was called.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

from lithos.search import ChromaIndex


def test_chroma_index_client_has_telemetry_off(tmp_path: Path) -> None:
    index = ChromaIndex(tmp_path / "chroma")

    assert index.client.get_settings().anonymized_telemetry is False


def test_probe_subprocess_client_has_telemetry_off(tmp_path: Path) -> None:
    """The probe opens its own client in a subprocess: run the probe script
    with a line added that prints the setting it opened the store with."""
    index = ChromaIndex(tmp_path / "chroma")
    index.chroma_path.mkdir(parents=True)
    scripts: list[str] = []

    def capture(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        scripts.append(args[-1])
        return subprocess.CompletedProcess(args, 0, "", "")

    with patch("lithos.search.subprocess.run", capture):
        index.probe_store()

    (script,) = scripts
    completed = subprocess.run(
        [sys.executable, "-c", script + "\nprint(client.get_settings().anonymized_telemetry)"],
        check=True,
        capture_output=True,
        text=True,
        env={"LITHOS_CHROMA_PATH": str(index.chroma_path), "PATH": ""},
        timeout=60,
    )
    assert completed.stdout.strip().splitlines()[-1] == "False"
