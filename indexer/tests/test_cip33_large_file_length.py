"""Counterparty stamp files over 65,535 bytes decode to the real file.

The stampchain.io encoder writes ``len.toString(16).padStart(4, "0") + file_hex``
and pads the result with zeros to whole 32-byte P2WSH outputs. Up to 65,535 bytes
that is the 2-byte length every stamp has used. Above it the length takes 5 or 6
hex digits. Two ECX stamps (blocks 985880 and 986912) were minted that way and
used to be stored as a few KB of half-byte-shifted data.
"""

import os
import random
from collections import namedtuple
from unittest.mock import MagicMock, patch

import pytest

from index_core.cip33 import decode_cip33_file


def encode_like_stampchain(file_bytes: bytes) -> bytes:
    """Mirror FileToAddressUtils.fileToAddresses: hex length (>= 4 digits) + file, zero-padded."""
    hex_str = format(len(file_bytes), "x").rjust(4, "0") + file_bytes.hex()
    if len(hex_str) % 64:
        hex_str += "0" * (64 - len(hex_str) % 64)
    return bytes.fromhex(hex_str)


def sample_file(size: int, seed: int = 7) -> bytes:
    rng = random.Random(seed)
    body = bytes(rng.getrandbits(8) for _ in range(size))
    # Real files rarely end in a zero byte; keep it deterministic and non-zero.
    return body[:-1] + b"\x3b"


@pytest.mark.parametrize("size", [1, 31, 32, 4_096, 58_770, 65_535])
def test_up_to_65535_bytes_is_the_legacy_2_byte_reading(size):
    data = encode_like_stampchain(sample_file(size))
    legacy = data[2 : 2 + int.from_bytes(data[:2], "big")]
    assert decode_cip33_file(data) == legacy == sample_file(size)


@pytest.mark.parametrize("size", [65_536, 65_620, 74_000, 0xFFFFF, 0x100000, 0x100123])
def test_large_files_decode_to_the_real_file(size):
    file_bytes = sample_file(size)
    data = encode_like_stampchain(file_bytes)
    # The old reading took only the first 4 hex digits and returned a wrong-size slice.
    assert int.from_bytes(data[:2], "big") != size
    assert decode_cip33_file(data) == file_bytes


def test_ecx_985880_png_header_shape():
    """The 74,000-byte PNG at ECX block 985880 starts 12110 89504e47..."""
    png = b"\x89PNG\r\n\x1a\n" + sample_file(74_000 - 8)
    data = encode_like_stampchain(png)
    assert data[:5].hex() == "1211089504"
    out = decode_cip33_file(data)
    assert len(out) == 74_000 and out.startswith(b"\x89PNG")


def test_legacy_file_ending_in_zero_bytes_is_unchanged():
    file_bytes = b"GIF89a" + b"\x01" * 100 + b"\x00\x00\x00"
    data = encode_like_stampchain(file_bytes)
    assert decode_cip33_file(data) == file_bytes


@pytest.mark.parametrize(
    "data",
    [
        # Length claims more than the outputs hold: legacy truncates, still does.
        bytes.fromhex("01cc") + b"\x11" * 254,
        # Non-padding data after the declared end, and no wider length fits.
        bytes.fromhex("0021") + b"\x22" * 94,
        # Too short for any wider reading.
        b"\x00",
        b"",
    ],
)
def test_nothing_fits_falls_back_to_legacy(data):
    legacy_len = int.from_bytes(data[:2], "big")
    assert decode_cip33_file(data) == data[2 : 2 + legacy_len]


def test_5_digit_reading_needs_a_length_over_65535():
    """A 5-digit length that would fit in 4 digits is never what the encoder wrote."""
    hex_str = "0ffff" + "ab" * 0xFFFF
    hex_str += "0" * (-len(hex_str) % 64)
    data = bytes.fromhex(hex_str)
    legacy_len = int.from_bytes(data[:2], "big")
    assert decode_cip33_file(data) == data[2 : 2 + legacy_len]


def test_get_tx_info_uses_the_decoder_for_cp_stamps():
    from index_core import transaction_utils

    file_bytes = sample_file(74_000)
    data = encode_like_stampchain(file_bytes)
    chunks = [data[i : i + 32] for i in range(0, len(data), 32)]
    VOut = namedtuple(
        "vOutInfo",
        ["pubkeys_compiled", "keyburn", "is_op_return", "fee", "fee_rate_sat_vb", "is_olga", "p2wsh_data_chunks"],
    )
    vout = VOut(chunks, None, True, 1000, 1.0, True, [])
    with patch.object(transaction_utils, "backend_instance", MagicMock()), patch.object(
        transaction_utils, "process_vout", return_value=vout
    ):
        info = transaction_utils.get_tx_info("00", block_index=985880, stamp_issuance={"asset": "A1"})
    assert info.is_olga is True
    assert info.p2wsh_data == file_bytes


if os.environ.get("CIP33_REAL_TX_DIR"):
    # Optional: replay real joined P2WSH payloads (hex files named <txid>.hex).
    REAL = sorted(os.listdir(os.environ["CIP33_REAL_TX_DIR"]))

    @pytest.mark.parametrize("name", REAL)
    def test_real_payloads_decode_to_a_known_file_type(name):
        with open(os.path.join(os.environ["CIP33_REAL_TX_DIR"], name)) as fh:
            out = decode_cip33_file(bytes.fromhex(fh.read().strip()))
        assert out[:4] in (b"\x89PNG", b"GIF8"), out[:8]
