"""NO_CURSED_FROM_BLOCK: a fork can number every stamp positively.

Bitcoin leaves the setting unset, so its cursed classification (and with it
Bitcoin Stamps numbering) is untouched. A fork such as ECX sets it to its fork
block; from there a stamp the Bitcoin rules would curse is numbered as a
regular stamp.
"""

import base64
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import config
import index_core.stamp as stamp_module
from index_core import models
from index_core.caching import cache_manager, clear_all_caches
from index_core.models import StampData
from index_core.reparse.validator import InMemoryBlockProcessor

FORK_BLOCK = 973728


def _classify(monkeypatch, setting, *, block_index, cpid, ident="STAMP", file_suffix="png", is_op_return=False):
    monkeypatch.setattr(models, "NO_CURSED_FROM_BLOCK", setting)
    stamp = StampData(
        tx_hash="ab" * 32,
        source="bc1qsource",
        destination="bc1qdest",
        btc_amount=0,
        fee=0,
        data="",
        prev_tx_hash="cd" * 32,
        destination_nvalue=0,
        decoded_tx={},
        keyburn=1,
        tx_index=1,
        block_index=block_index,
        block_time=0,
        is_op_return=is_op_return,
        p2wsh_data=b"",
    )
    stamp.cpid = cpid
    stamp.ident = ident
    stamp.file_suffix = file_suffix
    ident_known = ident != "UNKNOWN"
    cpid_starts_with_a = bool(cpid and cpid.startswith("A"))
    stamp.process_all_stamps(ident_known, cpid_starts_with_a)
    stamp.promote_cursed_if_disabled()
    return stamp


# The four ways a post-subasset stamp gets cursed on Bitcoin.
CURSED_CASES = {
    "unrecognised file type": dict(cpid="A14275552864804098000", file_suffix="octet-stream"),
    "named asset": dict(cpid="LORDFUN"),
    "op_return": dict(cpid="A9544380082280580000", is_op_return=True),
    "unknown ident": dict(cpid="A9544380082280580001", ident="UNKNOWN"),
}


@pytest.mark.parametrize("case", CURSED_CASES.values(), ids=CURSED_CASES.keys())
def test_unset_keeps_bitcoin_cursed_rules(monkeypatch, case):
    stamp = _classify(monkeypatch, None, block_index=FORK_BLOCK + 10, **case)

    assert stamp.is_cursed is True
    assert stamp.is_btc_stamp is False
    assert stamp.promoted_from_cursed is False


@pytest.mark.parametrize("case", CURSED_CASES.values(), ids=CURSED_CASES.keys())
def test_would_be_cursed_stamp_is_numbered_as_a_stamp_from_the_block(monkeypatch, case):
    stamp = _classify(monkeypatch, FORK_BLOCK, block_index=FORK_BLOCK, **case)

    assert stamp.is_cursed is False
    assert stamp.is_btc_stamp is True
    assert stamp.promoted_from_cursed is True


@pytest.mark.parametrize("case", CURSED_CASES.values(), ids=CURSED_CASES.keys())
def test_blocks_before_the_setting_stay_cursed(monkeypatch, case):
    stamp = _classify(monkeypatch, FORK_BLOCK, block_index=FORK_BLOCK - 1, **case)

    assert stamp.is_cursed is True
    assert stamp.is_btc_stamp is False


def test_named_asset_keeps_its_posh_label_when_promoted(monkeypatch):
    stamp = _classify(monkeypatch, FORK_BLOCK, block_index=FORK_BLOCK + 1, cpid="LORDFUN")

    assert stamp.is_posh is True
    assert stamp.is_btc_stamp is True


def test_regular_stamp_is_not_marked_promoted(monkeypatch):
    stamp = _classify(monkeypatch, FORK_BLOCK, block_index=FORK_BLOCK + 1, cpid="A14275552864804098000")

    assert stamp.is_btc_stamp is True
    assert stamp.promoted_from_cursed is False


def test_setting_is_unset_by_default():
    assert config._optional_block_height("NO_CURSED_FROM_BLOCK_NOT_SET_ANYWHERE") is None


def test_setting_rejects_a_non_numeric_value(monkeypatch):
    monkeypatch.setenv("NO_CURSED_FROM_BLOCK_TEST", "fork")
    with pytest.raises(ValueError):
        config._optional_block_height("NO_CURSED_FROM_BLOCK_TEST")


def test_setting_reads_a_block_height(monkeypatch):
    monkeypatch.setenv("NO_CURSED_FROM_BLOCK_TEST", "973728")
    assert config._optional_block_height("NO_CURSED_FROM_BLOCK_TEST") == 973728


# --- End to end: classification -> number -> ValidStamp, through the real entry points ---

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
BINARY = bytes([0, 159, 146, 150, 1, 2, 3, 250, 251]) * 5  # detected as application/octet-stream
ECX_BLOCK = 985880


def _issuance(cpid, payload, tx_hash, block_index=ECX_BLOCK):
    data = {
        "cpid": cpid,
        "description": "stamp:" + base64.b64encode(payload).decode(),
        "quantity": 1,
        "locked": 1,
        "divisible": 0,
    }
    return StampData(
        tx_hash=tx_hash,
        source="bc1qsource",
        destination="bc1qdest",
        btc_amount=0,
        fee=0,
        data=json.dumps(data),
        prev_tx_hash="cd" * 32,
        destination_nvalue=0,
        decoded_tx={},
        keyburn=None,
        tx_index=1,
        block_index=block_index,
        block_time=0,
        is_op_return=False,
        p2wsh_data=None,
    )


def _process_block(monkeypatch, setting, issuances):
    """Run issuances through StampProcessor.process_stamp with counters at 1000 / -500."""
    monkeypatch.setattr(models, "NO_CURSED_FROM_BLOCK", setting)
    monkeypatch.setattr(stamp_module, "store_files", lambda db, filename, data, mime: ("md5", filename))
    clear_all_caches()
    cache_manager.set_cache_value("stamp", "stamp", 1000)
    cache_manager.set_cache_value("stamp", "cursed", -500)
    db = MagicMock()
    db.cursor.return_value.__enter__.return_value.fetchone.return_value = None
    valid_stamps_in_block = []
    stamps = []
    try:
        for issuance in issuances:
            _, stamp_data, valid_stamp, _ = stamp_module.StampProcessor(db, valid_stamps_in_block).process_stamp(issuance)
            if valid_stamp:
                valid_stamps_in_block.append(valid_stamp)
            stamps.append(stamp_data)
    finally:
        clear_all_caches()
    return stamps, valid_stamps_in_block


def _block():
    return [
        _issuance("A1000000000000000001", PNG, "01" * 32),
        _issuance("A1000000000000000002", BINARY, "02" * 32),  # cursed on Bitcoin
        _issuance("A1000000000000000003", PNG, "03" * 32),
    ]


def test_process_stamp_unset_gives_the_cursed_stamp_a_negative_number(monkeypatch):
    stamps, valid = _process_block(monkeypatch, None, _block())

    assert [s.stamp for s in stamps] == [1001, -501, 1002]
    assert stamps[1].is_cursed is True
    # A cursed "A" asset emits no ValidStamp on Bitcoin.
    assert [v["stamp_number"] for v in valid] == [1001, 1002]


def test_process_stamp_numbers_the_would_be_cursed_stamp_in_sequence(monkeypatch):
    stamps, valid = _process_block(monkeypatch, FORK_BLOCK, _block())

    assert [s.stamp for s in stamps] == [1001, 1002, 1003]
    assert stamps[1].is_cursed is False
    assert stamps[1].is_btc_stamp is True
    assert [(v["stamp_number"], v["is_btc_stamp"], v["is_cursed"]) for v in valid] == [
        (1001, True, False),
        (1002, True, False),
        (1003, True, False),
    ]


def test_process_stamp_drops_a_same_block_reissue_of_a_promoted_stamp(monkeypatch):
    issuances = [
        _issuance("A1000000000000000002", BINARY, "02" * 32),
        _issuance("A1000000000000000002", BINARY, "04" * 32),  # same asset again
        _issuance("A1000000000000000003", PNG, "03" * 32),
    ]

    stamps, valid = _process_block(monkeypatch, FORK_BLOCK, issuances)

    assert [v["stamp_number"] for v in valid] == [1001, 1002]
    assert [v["tx_hash"] for v in valid] == ["02" * 32, "03" * 32]


def _reparse_verdict(monkeypatch, setting):
    monkeypatch.setattr(models, "NO_CURSED_FROM_BLOCK", setting)
    data = {
        "cpid": "A1000000000000000002",
        "description": "stamp:" + base64.b64encode(BINARY).decode(),
        "quantity": 1,
        "locked": 1,
        "divisible": 0,
    }
    result = SimpleNamespace(data=data, tx_hash="02" * 32, block_index=ECX_BLOCK, block_time=0, keyburn=None)
    clear_all_caches()
    try:
        return InMemoryBlockProcessor()._classify_stamp(result, data)
    finally:
        clear_all_caches()


def test_reparse_validator_matches_production_when_unset(monkeypatch):
    verdict = _reparse_verdict(monkeypatch, None)

    assert isinstance(verdict, tuple)
    assert verdict[0] is False  # cursed


def test_reparse_validator_promotes_like_production(monkeypatch):
    verdict = _reparse_verdict(monkeypatch, FORK_BLOCK)

    assert isinstance(verdict, tuple)
    assert verdict[0] is True  # numbered as a stamp


def _import_config_with(value):
    env = {**os.environ, "NO_CURSED_FROM_BLOCK": value, "PYTHONPATH": os.path.dirname(config.__file__)}
    return subprocess.run([sys.executable, "-c", "import config"], env=env, capture_output=True, text=True)


def test_setting_below_the_subasset_block_stops_the_indexer_at_startup():
    result = _import_config_with(str(config.CP_SUBASSET_FEAT_BLOCK_START - 1))

    assert result.returncode != 0
    assert "NO_CURSED_FROM_BLOCK must be at least" in result.stderr


def test_setting_at_the_fork_block_is_accepted_at_startup():
    result = _import_config_with(str(FORK_BLOCK))

    assert result.returncode == 0, result.stderr
