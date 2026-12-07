"""A validator-invalid SRC-20 must appear once in the block list.

``parse_src20`` returns the dict and the block processor appends it
(``BlocksProcessor.process_transaction_results``). ``Src20Processor.process``
used to append the same dict as well when the validator rejected it, so each
such transaction produced two SRC20 rows and shifted the positional row-id
prefix of everything after it in the block.
"""

from unittest.mock import MagicMock

from index_core.src20 import Src20Processor, parse_src20


def _invalid_mint(tx_hash="aa" * 32):
    # "amt" fails the numeric regex -> validator status "NN: INVALID NUM"
    return {
        "tx_hash": tx_hash,
        "tx_index": 1,
        "block_index": 900000,
        "p": "src-20",
        "op": "mint",
        "tick": "test",
        "amt": "not-a-number",
        "creator": "bc1qcreator",
        "destination": "bc1qdest",
    }


def test_process_does_not_append_validator_invalid_dict():
    block_list = []
    processor = Src20Processor(MagicMock(), _invalid_mint(), block_list)

    processor.process()

    assert processor.is_valid is False
    assert "NN: INVALID NUM" in processor.src20_dict["status"]
    assert block_list == [], "process() must leave the append to its caller"


def test_validator_invalid_dict_is_listed_once_by_the_caller():
    block_list = []
    lock = MagicMock()

    # Same two steps as BlocksProcessor.process_transaction_results.
    is_valid, src20_dict = parse_src20(MagicMock(), _invalid_mint(), block_list, lock)
    block_list.append(src20_dict)

    assert is_valid is False
    assert len(block_list) == 1
    assert [d["tx_hash"] for d in block_list] == ["aa" * 32]


def test_row_id_prefix_is_contiguous_after_an_invalid_transaction():
    block_list = []
    for n, tx_hash in enumerate(["aa" * 32, "bb" * 32, "cc" * 32]):
        tx = _invalid_mint(tx_hash)
        tx["tx_index"] = n
        _, src20_dict = parse_src20(MagicMock(), tx, block_list)
        block_list.append(src20_dict)

    # insert_into_src20_tables builds ids as f"{i}_{tx_index}_{tx_hash}".
    ids = [f"{i}_{d['tx_index']}_{d['tx_hash']}" for i, d in enumerate(block_list)]
    assert ids == [f"{n}_{n}_{h * 32}" for n, h in enumerate(["aa", "bb", "cc"])]
