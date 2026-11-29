"""Tests for the bundled pure-Python zstd decoder and the stored-frame writer.

The fixtures were made with the zstd 1.5.7 command-line tool (levels 1 and
19), so they exercise Huffman literals and FSE-compressed sequence tables.
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess

import pytest

from conftest import FIXTURES, zstd


def test_fixture_level_19():
    data = bytes.fromhex((FIXTURES / "status_report.zst19.hex").read_text().strip())
    assert zstd.decompress_pure(data) == (FIXTURES / "status_report.json").read_bytes()


def test_fixture_level_1():
    data = bytes.fromhex((FIXTURES / "status_report.zst1.hex").read_text().strip())
    assert zstd.decompress_pure(data) == (FIXTURES / "status_report.json").read_bytes()


@pytest.mark.parametrize("size", [0, 1, 255, 256, 65791, 65792, 200_000])
def test_stored_round_trip(size):
    data = os.urandom(size)
    assert zstd.decompress_pure(zstd.compress_stored(data), 1 << 20) == data


def test_size_limit():
    with pytest.raises(zstd.ZstdError):
        zstd.decompress_pure(zstd.compress_stored(b"x" * 1000), 100)


def test_rejects_garbage():
    with pytest.raises(zstd.ZstdError):
        zstd.decompress_pure(b"not zstd at all")


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd command-line tool not installed")
@pytest.mark.parametrize("level", ["-1", "-3", "-9", "-19", "--ultra -22", "--fast=5"])
def test_against_reference_encoder(level):
    rng = random.Random(level)
    words = ["probe", "cooking", "ready", "temperature", "1342", '"', ":", ","]
    samples = [
        b"",
        b"a",
        os.urandom(5000),
        b"ab" * 5000,
        " ".join(rng.choice(words) for _ in range(20000)).encode(),
        (FIXTURES / "status_report.json").read_bytes() * 30,
    ]
    for data in samples:
        compressed = subprocess.run(
            ["zstd", "-q", "-c", *level.split()], input=data, capture_output=True, check=True
        ).stdout
        assert zstd.decompress_pure(compressed, 1 << 22) == data


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd command-line tool not installed")
def test_reference_decoder_accepts_stored_frames():
    data = (FIXTURES / "status_report.json").read_bytes()
    result = subprocess.run(
        ["zstd", "-q", "-d", "-c"], input=zstd.compress_stored(data), capture_output=True, check=True
    )
    assert result.stdout == data
