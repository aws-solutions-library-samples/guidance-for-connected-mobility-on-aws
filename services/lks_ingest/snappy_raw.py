# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pure-Python decoder for the RAW Snappy format (no framing).

This is what FWE's ``snappy::Compress`` / ``snappy::RawCompress`` writes.
It is **not** the framed format (magic identifier chunk + compressed chunks).

References
----------
https://github.com/google/snappy/blob/main/format_description.txt
"""

from __future__ import annotations

__all__ = ["SnappyError", "decompress"]


class SnappyError(ValueError):
    """Raised for any malformed or out-of-bounds Snappy input."""


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    """Read a little-endian base-128 (LEB128) varint from *data* at *pos*.

    The Snappy preamble encodes a 32-bit uncompressed length, requiring at
    most 5 bytes.

    Returns
    -------
    (value, new_pos)

    Raises
    ------
    SnappyError
        On truncated input, more than 5 bytes, or value > 2**32-1.
    """
    result = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise SnappyError("truncated input: varint preamble incomplete")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            break
        shift += 7
        if shift >= 35:  # already consumed 5 bytes and more-bit still set
            raise SnappyError("varint preamble exceeds 5 bytes")
    if result > 0xFFFFFFFF:
        raise SnappyError(
            f"declared uncompressed length {result} exceeds maximum 2**32-1"
        )
    return result, pos


def decompress(data: bytes, max_output: int = 1 << 20) -> bytes:
    """Decompress *data* from raw (un-framed) Snappy format.

    Parameters
    ----------
    data:
        Raw Snappy-compressed bytes as written by the C++ reference
        implementation's ``snappy::Compress`` / ``snappy::RawCompress``.
    max_output:
        Maximum permitted uncompressed length.  The check is performed
        **before** any allocation, guarding against decompression bombs.
        Defaults to 1 MiB (1 << 20), which comfortably exceeds FWE's
        128 KB payload cap (spec D8 step 2).

    Returns
    -------
    bytes
        The decompressed payload.

    Raises
    ------
    SnappyError
        * ``declared uncompressed length … exceeds max_output`` — before
          any allocation when the preamble is too large.
        * ``truncated input`` — when the stream ends unexpectedly.
        * ``copy offset is zero`` — zero-offset copy is always invalid.
        * ``copy offset … exceeds bytes written`` — back-reference out of
          range.
        * ``output would exceed declared uncompressed length`` — element
          would produce more bytes than the preamble promised.
        * ``final output length … != declared uncompressed length`` — stream
          ended with fewer bytes than the preamble promised.
    """
    pos = 0

    # ------------------------------------------------------------------ #
    # Preamble: LEB128-encoded uncompressed length (≤5 bytes, ≤2^32-1)
    # ------------------------------------------------------------------ #
    uncompressed_length, pos = _read_varint(data, pos)
    if uncompressed_length > max_output:
        raise SnappyError(
            f"declared uncompressed length {uncompressed_length} exceeds "
            f"max_output {max_output}"
        )

    output = bytearray()

    # ------------------------------------------------------------------ #
    # Main decode loop
    # ------------------------------------------------------------------ #
    while pos < len(data):
        tag = data[pos]
        pos += 1
        element_type = tag & 0x03

        if element_type == 0x00:
            # ---- Literal ------------------------------------------------
            # bits [7:2] = len60
            #   < 60  → length = len60 + 1
            #  == 60  → next 1 byte holds length-1
            #  == 61  → next 2 bytes LE hold length-1
            #  == 62  → next 3 bytes LE hold length-1
            #  == 63  → next 4 bytes LE hold length-1
            len60 = tag >> 2
            if len60 < 60:
                length = len60 + 1
            else:
                extra = len60 - 59  # 1 for code 60, 2 for 61, 3 for 62, 4 for 63
                if pos + extra > len(data):
                    raise SnappyError(
                        "truncated input: literal extended-length bytes missing"
                    )
                length = int.from_bytes(data[pos : pos + extra], "little") + 1
                pos += extra
            if pos + length > len(data):
                raise SnappyError("truncated input: literal data missing")
            if len(output) + length > uncompressed_length:
                raise SnappyError(
                    "output would exceed declared uncompressed length"
                )
            output.extend(data[pos : pos + length])
            pos += length

        elif element_type == 0x01:
            # ---- Copy-1 (1-byte offset) ---------------------------------
            # bits [4:2] → length adjustment: len = 4 + ((tag>>2)&7)  → 4..11
            # bits [7:5] → high 3 bits of offset
            # next byte  → low  8 bits of offset
            length = 4 + ((tag >> 2) & 7)
            if pos >= len(data):
                raise SnappyError("truncated input: copy-1 offset byte missing")
            offset = ((tag >> 5) << 8) | data[pos]
            if offset == 0:
                raise SnappyError("copy offset is zero")
            pos += 1
            if offset > len(output):
                raise SnappyError(
                    f"copy offset {offset} exceeds bytes written so far "
                    f"({len(output)})"
                )
            if len(output) + length > uncompressed_length:
                raise SnappyError(
                    "output would exceed declared uncompressed length"
                )
            start = len(output) - offset
            for i in range(length):  # byte-by-byte to handle overlapping copies
                output.append(output[start + i])

        elif element_type == 0x02:
            # ---- Copy-2 (2-byte offset) ---------------------------------
            # bits [7:2] → len - 1: len = (tag>>2) + 1  → 1..64
            # next 2 bytes LE → offset
            length = (tag >> 2) + 1
            if pos + 2 > len(data):
                raise SnappyError(
                    "truncated input: copy-2 offset bytes missing"
                )
            offset = int.from_bytes(data[pos : pos + 2], "little")
            if offset == 0:
                raise SnappyError("copy offset is zero")
            pos += 2
            if offset > len(output):
                raise SnappyError(
                    f"copy offset {offset} exceeds bytes written so far "
                    f"({len(output)})"
                )
            if len(output) + length > uncompressed_length:
                raise SnappyError(
                    "output would exceed declared uncompressed length"
                )
            start = len(output) - offset
            for i in range(length):
                output.append(output[start + i])

        else:  # element_type == 0x03
            # ---- Copy-4 (4-byte offset) ---------------------------------
            # bits [7:2] → len - 1: len = (tag>>2) + 1  → 1..64
            # next 4 bytes LE → offset
            length = (tag >> 2) + 1
            if pos + 4 > len(data):
                raise SnappyError(
                    "truncated input: copy-4 offset bytes missing"
                )
            offset = int.from_bytes(data[pos : pos + 4], "little")
            if offset == 0:
                raise SnappyError("copy offset is zero")
            pos += 4
            if offset > len(output):
                raise SnappyError(
                    f"copy offset {offset} exceeds bytes written so far "
                    f"({len(output)})"
                )
            if len(output) + length > uncompressed_length:
                raise SnappyError(
                    "output would exceed declared uncompressed length"
                )
            start = len(output) - offset
            for i in range(length):
                output.append(output[start + i])

    # ------------------------------------------------------------------ #
    # Final sanity check
    # ------------------------------------------------------------------ #
    if len(output) != uncompressed_length:
        raise SnappyError(
            f"final output length {len(output)} != declared uncompressed "
            f"length {uncompressed_length}"
        )

    return bytes(output)
