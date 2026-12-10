from pathlib import Path
import pytest
from openfoam_workload.runner import InputError,validate_case
def test_rejects_incomplete(tmp_path:Path):
 with pytest.raises(InputError):validate_case(tmp_path)
def test_rejects_dynamic_code(tmp_path:Path):
 for rel in ("0/U","0/p","constant/physicalProperties","constant/momentumTransport","system/blockMeshDict","system/controlDict","system/fvSchemes","system/fvSolution"):
  p=tmp_path/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_text("solver incompressibleFluid;\n")
 (tmp_path/"0/U").write_text("#codeStream\n")
 with pytest.raises(InputError):validate_case(tmp_path)
