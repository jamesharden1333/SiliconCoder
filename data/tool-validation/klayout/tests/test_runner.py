from pathlib import Path
import pytest
from klayout_workload.runner import InputError, inspect_layout
def test_rejects_extension(tmp_path: Path):
    source=tmp_path/"x.txt"; source.write_text("x")
    with pytest.raises(InputError): inspect_layout(source,tmp_path/"out.gds")
def test_rejects_empty(tmp_path: Path):
    source=tmp_path/"x.gds"; source.touch()
    with pytest.raises(InputError): inspect_layout(source,tmp_path/"out.gds")
