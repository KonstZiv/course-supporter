"""Zone 2 No. 2 (= zone 3 No. 16): a small tar.gz exhausts worker memory.

``_extract_tar_gz`` calls ``tarfile.open`` + ``getmembers()`` before any of
its four measures (declared total, member count, total ratio, byte budget).
``tarfile`` reads GNU long-name and PAX header bodies whole into memory, and
those bytes are counted by none of the measures.

Measured in a separate interpreter, so the peak RSS belongs to this one call
and not to the test session.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.repro_wave1._builders import tar_gz_with_huge_header

pytestmark = pytest.mark.slow

_MEASURE = r"""
import json, resource, sys
def rss():
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r if sys.platform == "darwin" else r * 1024  # Linux reports KiB
data = open(sys.argv[1], "rb").read()
from course_supporter.security.exceptions import SecurityRejectedError
from course_supporter.security.stage1 import run_stage1
before = rss()
try:
    result = run_stage1(filename="work.tar.gz", content=data, context="homework")
    outcome = {"accepted": True, "entries": [
        [e.arcname, getattr(getattr(e, "verdict", None), "value", None)]
        for e in result.archive_entries or ()]}
except SecurityRejectedError as exc:
    outcome = {"accepted": False, "category": exc.category.value}
m = {"size": len(data), "rss_before": before, "rss_peak": rss()}
print(json.dumps({**m, **outcome}))
"""

# The four measures of ``_extract_tar_gz`` all raise one of these two.
_MEASURE_CATEGORIES = {"archive_violation", "archive_bomb"}


@pytest.mark.parametrize("kind", ["gnulong", "pax"])
def test_repro_zone2_02_tar_header_memory(kind: str, tmp_path: Path) -> None:
    archive = tmp_path / f"{kind}.tgz"
    archive.write_bytes(tar_gz_with_huge_header(kind, body_mib=300))

    proc = subprocess.run(  # noqa: S603 -- fixed argv: this interpreter + own script
        [sys.executable, "-c", _MEASURE, str(archive)],
        capture_output=True,
        text=True,
        check=True,
        timeout=600,
    )
    m = json.loads(proc.stdout.strip().splitlines()[-1])
    growth = m["rss_peak"] - m["rss_before"]
    print(f"\n{kind}: {json.dumps(m)} growth/size={growth / m['size']:.0f}x")

    # Found more than zero: a real archive of a few hundred KiB was measured.
    assert 100_000 < m["size"] < 1_000_000
    # The defect: memory grows hundreds of times the upload size ...
    assert growth > 100 * m["size"]
    # ... and none of the four measures stopped it.
    assert m.get("category") not in _MEASURE_CATEGORIES
