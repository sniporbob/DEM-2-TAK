"""Use a shared local grid directory when provided; never commit grid binaries."""
import os
from pathlib import Path

GRIDS = Path(os.environ.get("ATAK_TEST_GRIDS", str(Path(__file__).parent/"proj_grids")))
