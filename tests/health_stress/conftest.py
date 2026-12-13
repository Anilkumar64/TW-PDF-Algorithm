import os
from pathlib import Path
import pytest
from harness import Rig


@pytest.fixture
def rig(tmp_path, request):
    """Provide an isolated worker harness and collect its evidence after the scenario."""
    if "HEALTH_STRESS_OUTPUT" not in os.environ:
        pytest.skip("Use python scripts/health_stress.py for the process stress suite")
    r = Rig(tmp_path)
    yield r
    r.finish(Path(os.environ["HEALTH_STRESS_OUTPUT"]) / request.node.name)
