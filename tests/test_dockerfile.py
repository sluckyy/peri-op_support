"""Every data file the app reads from the repo at runtime must be copied
into the Docker image. The test suite runs from a full checkout, so a
missing COPY line is invisible to every other test -- it broke all
answers in production once (docs/clinical/ was missing)."""
import pathlib

from periop_core.dataset import DEFAULT_DATASET_CSV, REPO_ROOT
from periop_core.equivalence import DEFAULT_EQUIVALENCE_MAP_CSV
from periop_core.escalation import DEFAULT_ESCALATION_MAP_CSV
from periop_core.migrations import migration_files
from periop_core.skip_map import DEFAULT_SKIP_MAP_CSV
from periop_core.source_authority import DEFAULT_MATRIX_CSV

RUNTIME_DATA_FILES = [
    DEFAULT_DATASET_CSV,
    DEFAULT_MATRIX_CSV,
    DEFAULT_SKIP_MAP_CSV,
    DEFAULT_ESCALATION_MAP_CSV,
    DEFAULT_EQUIVALENCE_MAP_CSV,
    *migration_files(),
]


def _copied_sources() -> list[str]:
    sources = []
    for line in (REPO_ROOT / "Dockerfile").read_text().splitlines():
        parts = line.split()
        if parts and parts[0] == "COPY" and not any(p.startswith("--from") for p in parts):
            sources.extend(parts[1:-1])
    return sources


def test_every_runtime_data_file_is_copied_into_the_image():
    sources = _copied_sources()
    for path in RUNTIME_DATA_FILES:
        rel = pathlib.Path(path).relative_to(REPO_ROOT).as_posix()
        covered = any(rel == s or (s.endswith("/") and rel.startswith(s)) for s in sources)
        assert covered, f"{rel} is read at runtime but not COPY'd in the Dockerfile"
