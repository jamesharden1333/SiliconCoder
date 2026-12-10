"""Offline test fixtures.

No test may reach the network. Agents are built from the real
``configs/profiles.json`` — so a broken profile fails the suite — and then have
their model overridden with ``FunctionModel``.
"""

from __future__ import annotations

import pytest

from foundry.contracts.atoms import Chunk
from foundry.settings import FoundrySettings

CHUNK_CONTENT = """\
ghdl -a [options] file...
The --std=STD option selects the VHDL standard. Accepted values are 87, 93,
02, 08 and 19; the default is 93.
If a design unit is not found in the library, GHDL reports
"error: cannot find design unit" and exits with a non-zero status.
"""


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> FoundrySettings:
    monkeypatch.setenv("FOUNDRY_BASE_URL", "http://127.0.0.1:65535/v1")
    monkeypatch.setenv("K3_API_KEY", "test-key-not-a-credential")
    monkeypatch.setenv("QWEN_API_KEY", "test-key-not-a-credential")
    return FoundrySettings.load()


@pytest.fixture
def chunk() -> Chunk:
    return Chunk(
        chunk_id="guide::ghdl/analysis.html#3",
        chunk_sequence=3,
        software="ghdl",
        page="ghdl/analysis.html",
        section_path=["Invoking GHDL", "Analysis"],
        content=CHUNK_CONTENT,
        content_chars=len(CHUNK_CONTENT),
    )
