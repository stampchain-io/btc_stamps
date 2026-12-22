"""
MARKET_DATA_JOBS and MARKET_DATA_STAMP_MIN_BLOCK.

Both settings default to today's behaviour: every scheduler job runs and the
stamp job selects every stamp with unchanged SQL. Set, they let a chain run
only the stamp job, and only for stamps at or after a given block.
"""

from unittest.mock import MagicMock, patch

import pytest

import config
from index_core.activity_calculator import StampActivityCalculator
from index_core.database import get_stamps_needing_market_update
from index_core.market_data_jobs import MarketDataJobScheduler


class TestParseMarketDataJobs:
    def test_unset_or_blank_means_every_job(self):
        everything = frozenset({"stamp", "src20", "collection"})
        assert config.parse_market_data_jobs(None) == everything
        assert config.parse_market_data_jobs("") == everything
        assert config.parse_market_data_jobs("  ") == everything

    def test_subset_is_trimmed_and_lowercased(self):
        assert config.parse_market_data_jobs("stamp") == frozenset({"stamp"})
        assert config.parse_market_data_jobs(" Stamp , COLLECTION ") == frozenset({"stamp", "collection"})

    def test_unknown_job_raises(self):
        with pytest.raises(ValueError, match="stmap"):
            config.parse_market_data_jobs("stmap")


class TestParseStampMinBlock:
    def test_unset_or_blank_means_zero(self):
        assert config.parse_stamp_min_block(None) == 0
        assert config.parse_stamp_min_block("") == 0

    def test_value(self):
        assert config.parse_stamp_min_block(" 973728 ") == 973728

    def test_negative_or_non_integer_raises(self):
        with pytest.raises(ValueError):
            config.parse_stamp_min_block("-1")
        with pytest.raises(ValueError):
            config.parse_stamp_min_block("abc")


def _run_one_scheduler_pass(scheduler: MarketDataJobScheduler) -> list:
    """Run the schedule loop once with every job due; return the job names submitted."""
    submitted = []

    def submit(job_name, _fn):
        submitted.append(job_name)
        scheduler.running = False  # stop after this pass

    scheduler.running = True
    with (
        patch("index_core.market_data_jobs.is_rate_limited", return_value=False),
        patch.object(scheduler, "_is_job_due", return_value=True),
        patch.object(scheduler, "_submit_job", side_effect=submit),
        patch.object(scheduler, "_cleanup_completed_jobs"),
        patch.object(scheduler.shutdown_event, "wait", return_value=False),
    ):
        scheduler._schedule_loop()
    return submitted


class TestSchedulerJobSelection:
    def test_all_jobs_by_default(self):
        scheduler = MarketDataJobScheduler()
        with patch.object(config, "MARKET_DATA_JOBS", config.parse_market_data_jobs(None)):
            assert _run_one_scheduler_pass(scheduler) == ["stamp_update", "src20_update", "collection_update"]

    def test_stamp_only(self):
        scheduler = MarketDataJobScheduler()
        with patch.object(config, "MARKET_DATA_JOBS", frozenset({"stamp"})):
            assert _run_one_scheduler_pass(scheduler) == ["stamp_update"]

    def test_src20_and_collection_without_stamp(self):
        scheduler = MarketDataJobScheduler()
        with patch.object(config, "MARKET_DATA_JOBS", frozenset({"src20", "collection"})):
            assert _run_one_scheduler_pass(scheduler) == ["src20_update", "collection_update"]


def _cursor_db():
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    db = MagicMock()
    db.cursor.return_value.__enter__.return_value = cursor
    return db, cursor


class TestActivitySelectionBlockFloor:
    def test_no_floor_by_default(self):
        db, cursor = _cursor_db()
        StampActivityCalculator.get_stamps_needing_update(db, limit=100)
        calls = cursor.execute.call_args_list
        assert len(calls) == 2
        for call in calls:
            sql, params = call[0]
            assert "block_index >=" not in sql
            assert "{block_floor" not in sql
        assert calls[0][0][1] == (80,)
        assert calls[1][0][1] == (100,)

    def test_floor_applies_to_both_phases(self):
        db, cursor = _cursor_db()
        StampActivityCalculator.get_stamps_needing_update(db, limit=100, min_block=973728)
        calls = cursor.execute.call_args_list
        assert len(calls) == 2
        for call in calls:
            sql, params = call[0]
            assert "AND s.block_index >= %s" in sql
            assert sql.count("%s") == len(params)
            assert params[0] == 973728
        assert calls[0][0][1] == (973728, 80)
        assert calls[1][0][1] == (973728, 100)


class TestLegacySelectionBlockFloor:
    def test_no_floor_by_default(self):
        db, cursor = _cursor_db()
        get_stamps_needing_market_update(db, update_interval_minutes=15, limit=50)
        sql, params = cursor.execute.call_args[0]
        assert "block_index >=" not in sql
        assert "{block_floor}" not in sql
        assert params == (15, 50)

    def test_floor(self):
        db, cursor = _cursor_db()
        get_stamps_needing_market_update(db, update_interval_minutes=15, limit=50, min_block=973728)
        sql, params = cursor.execute.call_args[0]
        assert "AND s.block_index >= %s" in sql
        assert params == (973728, 15, 50)
        assert sql.count("%s") == len(params)


class TestStampJobPassesFloor:
    def test_scheduler_passes_configured_floor(self):
        scheduler = MarketDataJobScheduler()
        with (
            patch.object(config, "MARKET_DATA_STAMP_MIN_BLOCK", 973728),
            patch.object(StampActivityCalculator, "get_stamps_needing_update", return_value={}) as select,
        ):
            assert scheduler._get_stamps_needing_update(MagicMock()) == []
        assert select.call_args.kwargs["min_block"] == 973728

    def test_scheduler_default_floor_is_zero(self):
        scheduler = MarketDataJobScheduler()
        with (
            patch.object(config, "MARKET_DATA_STAMP_MIN_BLOCK", 0),
            patch.object(StampActivityCalculator, "get_stamps_needing_update", return_value={}) as select,
        ):
            scheduler._get_stamps_needing_update(MagicMock())
        assert select.call_args.kwargs["min_block"] == 0
