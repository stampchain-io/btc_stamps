"""
The stamp_url column must hold the longest URL the indexer can build.

A stamp URL is "https://<DOMAINNAME>/stamps/<txid>.<suffix>". With the column at
varchar(106), "stampchain.io" plus the 12-character suffix "octet-stream" fit exactly.
On ECX the domain is "ecx.stampchain.io", four characters longer, so the insert for an
octet-stream stamp at block 985880 failed with "Data too long for column 'stamp_url'"
and the indexer retried that block for 22 hours.
"""

import re
from pathlib import Path

SCHEMA = Path(__file__).resolve().parents[1] / "table_schema.sql"

TXID_LENGTH = 64
LONGEST_SUFFIX = "octet-stream"
LONGEST_SUPPORTED_DOMAIN = "ecx.stampchain.io"


def stamp_url_width() -> int:
    table = re.search(r"CREATE TABLE IF NOT EXISTS `?StampTableV4`?\s*\((.*?)\n\)", SCHEMA.read_text(), re.S)
    assert table, "StampTableV4 definition not found in table_schema.sql"
    column = re.search(r"`stamp_url`\s+varchar\((\d+)\)", table.group(1))
    assert column, "stamp_url column not found in StampTableV4"
    return int(column.group(1))


def test_stamp_url_column_holds_the_longest_url():
    longest_url = f"https://{LONGEST_SUPPORTED_DOMAIN}/stamps/{'a' * TXID_LENGTH}.{LONGEST_SUFFIX}"
    assert len(longest_url) == 110
    assert stamp_url_width() >= len(longest_url)
