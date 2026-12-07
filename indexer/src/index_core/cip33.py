"""Decoding of the file carried in a Counterparty stamp's P2WSH outputs (CIP33)."""


def decode_cip33_file(data: bytes) -> bytes:
    """Return the file carried in a Counterparty stamp's joined P2WSH outputs.

    The file is prefixed with its length. Files up to 65,535 bytes use a 2-byte
    big-endian length and decode exactly as they always have.

    Larger files were written by encoders that format the length as hex padded to
    at least 4 digits, so a 65,536 to 1,048,575 byte file has a 5-digit length
    (and the file starts half a byte in), and a larger one has 6 digits. Reading
    such a length as 2 bytes leaves file data after the declared end, which never
    happens with a real 2-byte length, where only zero padding follows the file.
    In that case the 5- and 6-digit readings are tried, each accepted only when
    its length needs that many digits and only zero padding follows the file.

    When nothing fits, the result is the legacy 2-byte reading, unchanged.
    """
    legacy_len = int.from_bytes(data[:2], byteorder="big")
    legacy = data[2 : 2 + legacy_len]
    if len(legacy) == legacy_len and not data[2 + legacy_len :].strip(b"\x00"):
        return legacy

    digits = data.hex()
    for width, smallest in ((5, 0x10000), (6, 0x100000)):
        if len(digits) < width:
            break
        length = int(digits[:width], 16)
        end = width + 2 * length
        if length >= smallest and end <= len(digits) and not digits[end:].strip("0"):
            return bytes.fromhex(digits[width:end])

    return legacy
