"""Select the suite's fixture wheel or build one for a standalone proof."""

import os
from pathlib import Path
import sys

from http_oracle import require


def fixture_wheel(run, scratch):
    supplied = os.environ.get("LATTICE_REFERENCE_WHEEL")
    if supplied is not None:
        wheel = Path(supplied)
        require(wheel.is_absolute() and wheel.suffix == ".whl" and wheel.is_file(),
                f"Invalid LATTICE_REFERENCE_WHEEL: {supplied!r}")
        return wheel

    wheels = scratch / "wheels"
    run("build", "--wheel", "--out-dir", wheels, "--python", sys.executable)
    wheel, = wheels.glob("*.whl")
    return wheel
