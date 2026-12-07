"""NO_CURSED_FROM_BLOCK: a fork can number every stamp positively.

Bitcoin leaves the setting unset, so its cursed classification (and with it
Bitcoin Stamps numbering) is untouched. A fork such as ECX sets it to its fork
block; from there a stamp the Bitcoin rules would curse is numbered as a
regular stamp.
"""

import pytest

import config
from index_core import models
from index_core.models import StampData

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
