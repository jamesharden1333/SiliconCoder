from pathlib import Path
import pytest
from magic_workload.runner import InputError,execute
def test_rejects_non_magic(tmp_path:Path):
 p=tmp_path/"x.mag";p.write_text("bad")
 with pytest.raises(InputError): execute(p,tmp_path/"out")
def test_rejects_extension(tmp_path:Path):
 p=tmp_path/"x.txt";p.write_text("magic\n")
 with pytest.raises(InputError): execute(p,tmp_path/"out")
