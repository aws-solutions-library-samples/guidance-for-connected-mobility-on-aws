"""Tests for services/lks_ingest/snappy_raw.py.

Run:
    python3 -m pytest -q services/lks_ingest/tests/test_snappy_raw.py

The test suite covers:
  - Round-trip decompression of all cramjam-generated fixture files
  - A hand-built copy-4 vector (the reference compressor never emits copy-4,
    so this exercises that code path and also anchors the copy-4 mutation test)
  - All error paths enumerated in the spec (truncation, offset 0, offset past
    output, output overrun, final-length mismatch)
  - An explicit overlapping-copy assertion (offset < length)

Mutation coverage (each mutant must cause at least one test to fail):
  M1  no max_output bound           → test_error_max_output_exceeded
  M2  offset 0 accepted             → test_error_offset_zero_copy1
  M3  copy-4 read as copy-2         → test_copy4
  M4  final length not checked      → test_error_final_length_mismatch
  M5  overlapping copy as one slice → test_overlapping_copy_explicit
"""

from __future__ import annotations

import os
import struct
import sys

# Make services/lks_ingest importable without installing anything.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from snappy_raw import SnappyError, decompress

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "snappy")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _varint(n: int) -> bytes:
    """Encode *n* as a LEB128 varint (Snappy preamble format)."""
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _load_pair(name: str) -> tuple[bytes, bytes]:
    """Return (raw_bytes, snappy_bytes) for a fixture pair."""
    with open(os.path.join(FIXTURES, f"{name}.raw"), "rb") as fh:
        raw = fh.read()
    with open(os.path.join(FIXTURES, f"{name}.snappy"), "rb") as fh:
        compressed = fh.read()
    return raw, compressed


# --------------------------------------------------------------------------- #
# Fixture round-trip tests (cramjam-generated vectors)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "name",
    [
        "empty",
        "short_literal",
        "long_literal",
        "repetitive",
        "run_of_one_byte",
        "mixed_100k",
        "lks_proto",
        "literal_300",
        "lks_vehicle_status",
    ],
)
def test_fixture_round_trip(name: str) -> None:
    """decompress(compress_raw(x)) == x for every fixture."""
    raw, compressed = _load_pair(name)
    result = decompress(compressed, max_output=max(len(raw), 1))
    assert result == raw


# --------------------------------------------------------------------------- #
# Hand-built copy-4 vector
# (The reference compressor never emits copy-4; built by hand to exercise it.)
# Mutation M3: if copy-4 is read as copy-2, the stream is mis-parsed and the
# final-length check raises SnappyError — test_copy4 fails with an exception.
# --------------------------------------------------------------------------- #

def test_copy4() -> None:
    """copy-4 element: 'hello world ' repeated twice via a 4-byte-offset copy."""
    # Stream: varint(24) | literal(12, "hello world ") | copy-4(len=12, offset=12)
    preamble = _varint(24)
    # Literal tag: type=00, len60=11 (len=12) → tag = (11 << 2) | 0x00 = 0x2C
    lit = bytes([0x2C]) + b"hello world "
    # Copy-4 tag: type=11, len-1=11 (len=12) → tag = (11 << 2) | 0x03 = 0x2F
    # offset = 12, little-endian 4 bytes
    copy4 = bytes([0x2F]) + struct.pack("<I", 12)
    compressed = preamble + lit + copy4
    assert decompress(compressed) == b"hello world " * 2


# --------------------------------------------------------------------------- #
# Explicit overlapping-copy test
# Mutation M5: slice-based copy truncates when offset < length.
# --------------------------------------------------------------------------- #

def test_overlapping_copy_explicit() -> None:
    """copy-1 with offset=1, length=8 starting from "ab" → "ab" + "b"*8."""
    # After literal "ab" (2 bytes), copy-1: offset=1, len=8.
    # start = 2 - 1 = 1; byte-by-byte: appends output[1], output[2], … output[8]
    # (each newly appended 'b' is immediately visible), producing "abbbbbbbbb".
    preamble = _varint(10)
    # Literal tag: len60=1 (len=2) → tag = (1 << 2) | 0x00 = 0x04
    lit = bytes([0x04]) + b"ab"
    # Copy-1 tag: bits[4:2]=4 → (tag>>2)&7=4 → len=4+4=8; bits[7:5]=0 → offset_hi=0
    #   tag = (0 << 5) | (4 << 2) | 0x01 = 0x11; next byte = 1 (offset_lo)
    copy1 = bytes([0x11, 0x01])
    result = decompress(preamble + lit + copy1)
    assert result == b"ab" + b"b" * 8


# --------------------------------------------------------------------------- #
# Error-path tests
# --------------------------------------------------------------------------- #

def test_error_max_output_exceeded() -> None:
    """Declared length > max_output raises SnappyError before allocation.
    Mutation M1: removing the bound check causes a 'final length' error
    instead of a 'max_output' error — test fails because match="max_output".
    """
    max_out = 100
    preamble = _varint(max_out + 1)  # declares 101, limit is 100
    with pytest.raises(SnappyError, match="max_output"):
        decompress(preamble + bytes(50), max_output=max_out)


def test_error_offset_zero_copy1() -> None:
    """copy-1 with offset byte == 0 raises SnappyError("copy offset is zero").
    Mutation M2: accepting offset 0 causes read from before the buffer start,
    raising IndexError or returning wrong data — test fails either way.
    """
    # Literal "abc" (3 bytes), then copy-1 with offset=0, len=4.
    # tag for copy-1: bits[4:2]=0 → len=4; bits[7:5]=0 → hi=0;
    #   tag = 0x01; next byte = 0x00 → offset = (0<<8)|0 = 0
    preamble = _varint(7)
    lit = bytes([0x08]) + b"abc"  # len60=2 → len=3
    copy1_zero_offset = bytes([0x01, 0x00])
    with pytest.raises(SnappyError, match="zero"):
        decompress(preamble + lit + copy1_zero_offset)


def test_error_offset_zero_copy2() -> None:
    """copy-2 with offset == 0 also raises SnappyError."""
    preamble = _varint(7)
    lit = bytes([0x08]) + b"abc"
    # copy-2 tag: type=10, len-1=0 → len=1; offset=0 (2 bytes LE)
    copy2_zero_offset = bytes([0x02, 0x00, 0x00])
    with pytest.raises(SnappyError, match="zero"):
        decompress(preamble + lit + copy2_zero_offset)


def test_error_offset_zero_copy4() -> None:
    """copy-4 with offset == 0 raises SnappyError."""
    preamble = _varint(7)
    lit = bytes([0x08]) + b"abc"
    # copy-4 tag: type=11, len-1=0 → len=1; offset=0 (4 bytes LE)
    copy4_zero_offset = bytes([0x03]) + struct.pack("<I", 0)
    with pytest.raises(SnappyError, match="zero"):
        decompress(preamble + lit + copy4_zero_offset)


def test_error_offset_past_output() -> None:
    """copy offset exceeding bytes already written raises SnappyError."""
    # 3 bytes written ("abc"), copy-1 offset=10 > 3 → error.
    preamble = _varint(7)
    lit = bytes([0x08]) + b"abc"  # len=3
    # copy-1: len=4, offset=10; tag = (0<<5)|(0<<2)|0x01 = 0x01; next=10
    copy1_far = bytes([0x01, 0x0A])
    with pytest.raises(SnappyError, match="offset"):
        decompress(preamble + lit + copy1_far)


@pytest.mark.parametrize(
    "overflow",
    [
        bytes([0x01, 0x05]),                          # copy-1, len 4, offset 5
        bytes([(4 - 1) << 2 | 0x02, 0x05, 0x00]),     # copy-2, len 4, offset 5
        bytes([(4 - 1) << 2 | 0x03]) + struct.pack("<I", 5),  # copy-4, len 4, offset 5
        bytes([0x00]) + b"x",                         # literal, len 1
    ],
    ids=["copy1", "copy2", "copy4", "literal"],
)
def test_error_output_exceeds_declared(overflow: bytes) -> None:
    """Every element kind refuses to grow the output past the declared length while decoding (review cycle 3, N5).

    The match is the per-element message: the final-length message also contains "declared", and a decoder without the
    per-element check would only reach that after writing past the bound.
    """
    # Declared = 5; the literal fills it exactly; the next element would add more.
    preamble = _varint(5)
    lit = bytes([0x10]) + b"hello"  # literal len 5: tag (4 << 2) | 0
    with pytest.raises(SnappyError, match="would exceed declared"):
        decompress(preamble + lit + overflow)


def test_error_final_length_mismatch() -> None:
    """Stream ending before the declared length raises SnappyError.
    Mutation M4: removing the final check silently returns short output — test
    fails on the assert or because no exception is raised.
    """
    # Preamble declares 10 bytes; only 5 bytes of literal follow.
    preamble = _varint(10)
    # Literal tag: len60=4 → len=5
    lit = bytes([0x10]) + b"hello"
    with pytest.raises(SnappyError, match="final output length|declared"):
        decompress(preamble + lit)


def test_error_truncated_varint() -> None:
    """More-bit set in the last varint byte with no successor raises SnappyError."""
    with pytest.raises(SnappyError, match="truncated"):
        decompress(bytes([0x80]))  # single byte, more-bit set, no continuation


def test_error_truncated_literal_data() -> None:
    """Literal whose data bytes are cut short raises SnappyError."""
    preamble = _varint(5)
    # Literal tag for 5 bytes, but only 3 bytes follow.
    lit_tag = bytes([0x10])  # len60=4 → len=5
    with pytest.raises(SnappyError, match="truncated"):
        decompress(preamble + lit_tag + b"hel")


def test_error_truncated_copy1_offset() -> None:
    """copy-1 tag with no offset byte raises SnappyError."""
    preamble = _varint(10)
    lit = bytes([0x08]) + b"abc"
    with pytest.raises(SnappyError, match="truncated"):
        decompress(preamble + lit + bytes([0x01]))  # tag only, no offset byte


def test_error_truncated_copy2_offsets() -> None:
    """copy-2 with only one offset byte raises SnappyError."""
    preamble = _varint(10)
    lit = bytes([0x08]) + b"abc"
    with pytest.raises(SnappyError, match="truncated"):
        decompress(preamble + lit + bytes([0x06, 0x01]))  # tag + 1 byte only


def test_error_truncated_copy4_offsets() -> None:
    """copy-4 with only two offset bytes raises SnappyError."""
    preamble = _varint(10)
    lit = bytes([0x08]) + b"abc"
    with pytest.raises(SnappyError, match="truncated"):
        decompress(preamble + lit + bytes([0x07, 0x01, 0x00]))  # tag + 2 bytes


# --------------------------------------------------------------------------- #
# Edge cases
# --------------------------------------------------------------------------- #

def test_empty_input_bytes() -> None:
    """decompress(b'') raises SnappyError (no preamble)."""
    with pytest.raises(SnappyError, match="truncated"):
        decompress(b"")


def test_exact_max_output_allowed() -> None:
    """declared length == max_output is accepted (boundary: not strictly greater)."""
    # Build a 1-byte literal stream.
    preamble = _varint(1)
    lit = bytes([0x00]) + b"x"  # len60=0 → len=1
    result = decompress(preamble + lit, max_output=1)
    assert result == b"x"


def test_declared_zero_no_elements() -> None:
    """Preamble of 0 with no elements is valid — returns empty bytes."""
    result = decompress(_varint(0))
    assert result == b""


# --------------------------------------------------------------------------- #
# Review cycle 1 (Group 1) additions: bound before allocation, default bound,
# code-60 literal, copy-1 offset >= 256, past-output for every copy kind.
# --------------------------------------------------------------------------- #

def _tags(compressed: bytes) -> list[tuple[str, int]]:
    """Walk a raw Snappy stream and list (kind, value): literal length or copy offset."""
    pos = 0
    while compressed[pos] & 0x80:
        pos += 1
    pos += 1
    out = []
    while pos < len(compressed):
        tag = compressed[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:
            len60 = tag >> 2
            if len60 < 60:
                n = len60 + 1
            else:
                extra = len60 - 59
                n = int.from_bytes(compressed[pos:pos + extra], "little") + 1
                pos += extra
            out.append(("literal", n))
            pos += n
        elif kind == 1:
            out.append(("copy1", ((tag >> 5) << 8) | compressed[pos]))
            pos += 1
        elif kind == 2:
            out.append(("copy2", int.from_bytes(compressed[pos:pos + 2], "little")))
            pos += 2
        else:
            out.append(("copy4", int.from_bytes(compressed[pos:pos + 4], "little")))
            pos += 4
    return out


def test_default_max_output_is_one_mib() -> None:
    """The default bound is 1 MiB (spec D8 step 2): 2 MiB declared with the default is refused."""
    import inspect

    assert inspect.signature(decompress).parameters["max_output"].default == 1 << 20
    with pytest.raises(SnappyError, match="max_output"):
        decompress(_varint(2 << 20))
    with pytest.raises(SnappyError, match="max_output"):
        decompress(_varint((1 << 20) + 1))


def test_bound_checked_before_allocation() -> None:
    """A 5-byte stream declaring 2**32-1 (or exactly the bound) never allocates the declared size."""
    import tracemalloc

    tracemalloc.start()
    try:
        with pytest.raises(SnappyError):
            decompress(_varint(0xFFFFFFFF), max_output=0xFFFFFFFF)
        with pytest.raises(SnappyError):
            decompress(_varint(1 << 20))  # declared == default bound, no elements: final length mismatch
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 64 * 1024, f"peak {peak} bytes: the decoder allocated the declared length up front"


def test_bound_checked_before_any_element() -> None:
    """The bound fires on the preamble: a copy element after it must never be reached (review cycle 2, N1).

    If the check moved after the decode loop, this stream would raise "copy offset is zero" instead.
    """
    with pytest.raises(SnappyError, match="max_output"):
        decompress(_varint(2 << 20) + b"\x01\x00")


@pytest.mark.parametrize(
    "copy",
    [
        bytes([0x01, 0x04]),                          # copy-1, len 4, offset 4 (written + 1)
        bytes([(4 - 1) << 2 | 0x02, 0x04, 0x00]),     # copy-2
        bytes([(4 - 1) << 2 | 0x03]) + struct.pack("<I", 4),  # copy-4
    ],
    ids=["copy1", "copy2", "copy4"],
)
def test_error_offset_one_past_output(copy: bytes) -> None:
    """offset == bytes written + 1 is the first value negative indexing would silently wrap; it must be refused."""
    stream = _varint(7) + bytes([0x08]) + b"abc" + copy
    with pytest.raises(SnappyError, match="offset"):
        decompress(stream)


def test_fixtures_cover_extended_literals() -> None:
    """The committed fixtures exercise the literal paths real LKS payloads take (code 60 and code 61).

    A copy-1 with an offset >= 256 isn't produced by the reference compressor on these inputs; it is hand-built in
    test_hand_built_copy1_far_offset.
    """
    _, long_lit = _load_pair("long_literal")
    assert any(k == "literal" and 61 <= n <= 256 for k, n in _tags(long_lit))
    _, lit300 = _load_pair("literal_300")
    assert any(k == "literal" and n > 256 for k, n in _tags(lit300))
    _, vs = _load_pair("lks_vehicle_status")
    assert any(k == "literal" and n > 60 for k, n in _tags(vs))


def test_hand_built_code60_literal() -> None:
    """Tag 0xF0 (len60 == 60) takes its length-1 from the next byte."""
    payload = bytes(range(100))
    stream = _varint(100) + bytes([0xF0, 99]) + payload
    assert decompress(stream) == payload


def test_hand_built_copy1_far_offset() -> None:
    """copy-1 offset 300 uses the tag's high 3 bits (300 >> 8 == 1)."""
    import random

    lit = random.Random(3).randbytes(300)  # distinct bytes: offset 300 and offset 44 read different data
    assert lit[:8] != lit[256:264]
    # literal of 300: code 61 (2 extra bytes hold 299)
    stream = _varint(308) + bytes([61 << 2]) + (299).to_bytes(2, "little") + lit
    stream += bytes([(1 << 5) | ((8 - 4) << 2) | 0x01, 300 & 0xFF])
    assert decompress(stream) == lit + lit[:8]


@pytest.mark.parametrize(
    "copy",
    [
        bytes([0x01, 0x0A]),                          # copy-1, len 4, offset 10
        bytes([(4 - 1) << 2 | 0x02, 0x0A, 0x00]),     # copy-2, len 4, offset 10
        bytes([(4 - 1) << 2 | 0x03]) + struct.pack("<I", 10),  # copy-4, len 4, offset 10
    ],
    ids=["copy1", "copy2", "copy4"],
)
def test_error_offset_past_output_every_kind(copy: bytes) -> None:
    """Offset 10 with 3 bytes written is refused for every copy kind (never wraps to negative indexes)."""
    stream = _varint(7) + bytes([0x08]) + b"abc" + copy
    with pytest.raises(SnappyError, match="offset"):
        decompress(stream)
