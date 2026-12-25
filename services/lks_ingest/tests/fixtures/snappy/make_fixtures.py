#!/usr/bin/env python3
"""Generate .raw / .snappy fixture pairs for test_snappy_raw.py.

Run with the scratch venv (never a project dependency):
    /tmp/fwe-lks-snappy/venv/bin/python3 make_fixtures.py

cramjam version: 2.9.1 (released 2024-12-12)
Reference: cramjam.snappy.compress_raw implements the RAW Snappy format
           written by FWE's snappy::Compress.

Each pair:
  <case>.raw    — uncompressed original
  <case>.snappy — raw-Snappy compressed bytes from cramjam 2.9.1
"""

from __future__ import annotations

import os
import random
import subprocess
import sys

# cramjam is installed in the scratch venv; stdlib only elsewhere
from cramjam import snappy as _cramjam_snappy  # noqa: E402

FIXTURE_DIR = os.path.dirname(os.path.abspath(__file__))
# services/lks_ingest/ (3 levels up: snappy/ → fixtures/ → tests/ → lks_ingest/)
LKS_INGEST_DIR = os.path.abspath(os.path.join(FIXTURE_DIR, "..", "..", ".."))


def save_pair(name: str, raw: bytes) -> None:
    """Write *raw* and its raw-Snappy form to FIXTURE_DIR."""
    raw_path = os.path.join(FIXTURE_DIR, f"{name}.raw")
    snappy_path = os.path.join(FIXTURE_DIR, f"{name}.snappy")
    with open(raw_path, "wb") as fh:
        fh.write(raw)
    compressed = bytes(_cramjam_snappy.compress_raw(raw))
    with open(snappy_path, "wb") as fh:
        fh.write(compressed)
    print(
        f"  {name}: {len(raw):>8} raw bytes → {len(compressed):>8} snappy bytes"
    )


print("Generating fixtures …")

# 1. empty
save_pair("empty", b"")

# 2. short literal (fits in a single tag byte, no extended length)
save_pair("short_literal", b"hello, world!")

# 3. literal over 60 bytes (forces the 1-byte extended length code path:
#    len60 == 60, next byte carries len-1)
save_pair("long_literal", random.Random(1).randbytes(70) + b"B" * 70)  # 70 incompressible bytes: one code-60 literal

# 4. repetitive text (Snappy will emit copy-1 and/or copy-2 elements)
save_pair("repetitive", b"abcdefghijklmnop" * 200)

# 5. a run of one identical byte (Snappy emits an overlapping copy:
#    offset=1 with length > 1, so the copy expands in-place)
save_pair("run_of_one_byte", b"z" * 1000)

# 6. ~100 KB of mixed data (exercises long literals and varied copies)
_mixed = bytes(range(256)) * 400 + b"The quick brown fox jumps over the lazy dog. " * 100
save_pair("mixed_100k", _mixed)

# 7. serialized LastKnownStateData proto
#    Build the bytes with system python3 (which has google-protobuf);
#    then compress in this venv.
_proto_script = r"""
import sys
sys.path.insert(0, sys.argv[1])
from last_known_state_data_pb2 import (
    LastKnownStateData, CapturedStateTemplateSignals, CapturedSignal
)
msg = LastKnownStateData()
msg.collection_event_time_ms_epoch = 1700000000000
tmpl = msg.captured_state_template_signals.add()
tmpl.state_template_sync_id = "sync-id-abc123"
sig1 = tmpl.captured_signals.add()
sig1.signal_id = 42
sig1.double_value = 3.14159265358979
sig2 = tmpl.captured_signals.add()
sig2.signal_id = 7
sig2.boolean_value = True
sys.stdout.buffer.write(msg.SerializeToString())
"""

result = subprocess.run(
    ["python3", "-c", _proto_script, LKS_INGEST_DIR],
    capture_output=True,
)
if result.returncode != 0:
    print(
        "  WARNING: failed to build lks_proto fixture — skipping.\n"
        f"  stderr: {result.stderr.decode(errors='replace')}"
    )
else:
    save_pair("lks_proto", result.stdout)

# 8. a 308-byte literal (code 61: two extra length bytes). The reference compressor's skip heuristic finds no match in
#    random data, so a copy-1 with an offset >= 256 is hand-built in test_snappy_raw.py instead.
_far = random.Random(2).randbytes(300)
save_pair("literal_300", _far + _far[:8])

# 9. a realistic LKS message: the 15-signal vehicle-status built-in with a real lks: sync ID (spec D4).
_vs_script = r"""
import sys
sys.path.insert(0, sys.argv[1])
from last_known_state_data_pb2 import LastKnownStateData
msg = LastKnownStateData(collection_event_time_ms_epoch=1764640000123)
blk = msg.captured_state_template_signals.add(state_template_sync_id="lks:vehicle-status@3d1cc3c88578")
for i, sid in enumerate([66, 243, 60, 283, 59, 276, 275, 45, 257, 56, 156, 150, 210, 269, 223]):
    blk.captured_signals.add(signal_id=sid, double_value=10.0 * i + 0.25 * sid)
sys.stdout.buffer.write(msg.SerializeToString())
"""
_vs = subprocess.run(["python3", "-c", _vs_script, LKS_INGEST_DIR], capture_output=True, check=True)
save_pair("lks_vehicle_status", _vs.stdout)

print("Done.")
