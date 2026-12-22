"""
Market Data Job Scheduler for Bitcoin Stamps Indexer

This module provides background job scheduling for market data updates,
following the existing indexer patterns using concurrent.futures and
integrating with the existing database and API infrastructure.
"""

import concurrent.futures
import logging
import os
import threading
import time
import unicodedata
from datetime import datetime
from typing import Dict, List, Optional, Set

import config
from index_core.database_manager import DatabaseManager
from index_core.fetch_utils import RateLimiter, is_rate_limited
from index_core.holder_count_catchup_job import holder_count_catchup_job
from index_core.market_data_service import market_data_service
from index_core.sales_history_processor import sales_history_processor
from index_core.src20_worker import SRC20_EXCHANGE_MAPPINGS, SRC20Worker
from index_core.stamp_worker import StampWorker

logger = logging.getLogger(__name__)

# Configuration constants for job scheduling - can be overridden by environment variables
STAMP_UPDATE_INTERVAL = int(os.getenv("MARKET_DATA_STAMP_UPDATE_INTERVAL", "900"))  # 15 minutes default
SRC20_UPDATE_INTERVAL = int(os.getenv("MARKET_DATA_SRC20_UPDATE_INTERVAL", "300"))  # 5 minutes default
COLLECTION_UPDATE_INTERVAL = int(os.getenv("MARKET_DATA_COLLECTION_UPDATE_INTERVAL", "1800"))  # 30 minutes default
HOLDER_COUNT_UPDATE_INTERVAL = int(os.getenv("MARKET_DATA_HOLDER_UPDATE_INTERVAL", "300"))  # 5 minutes default

# Batch processing configuration - optimized for production
STAMP_BATCH_SIZE = int(os.getenv("MARKET_DATA_STAMP_BATCH_SIZE", "50"))  # Reduced for database efficiency
SRC20_BATCH_SIZE = int(os.getenv("MARKET_DATA_SRC20_BATCH_SIZE", "25"))  # Reduced for exchange API stability

# Selection limits - how many items to process per cycle
STAMP_SELECTION_LIMIT = int(os.getenv("MARKET_DATA_STAMP_SELECTION_LIMIT", "500"))  # Reduced for production
SRC20_SELECTION_LIMIT = int(os.getenv("MARKET_DATA_SRC20_SELECTION_LIMIT", "150"))  # Reduced for production

# Commit chunk size - how often to commit database changes
COMMIT_CHUNK_SIZE = int(os.getenv("MARKET_DATA_COMMIT_CHUNK_SIZE", "10"))  # Commit every N updates

# Rate limiting configuration
MAX_WORKERS = int(os.getenv("MARKET_DATA_MAX_WORKERS", "3"))
DEFAULT_RATE_LIMIT = float(os.getenv("MARKET_DATA_RATE_LIMIT", "1.5"))  # requests per second for Counterparty API

# Rate limiting for external APIs (workers have their own rate limiters)
COUNTERPARTY_RATE_LIMITER = RateLimiter(calls_per_second=DEFAULT_RATE_LIMIT)


class MarketDataJobScheduler:
    """
    Job scheduler for market data updates using concurrent.futures.

    Follows the existing indexer pattern from update_cpids_async and integrates
    with the existing database and API infrastructure.
    """

    def __init__(self):
        self.executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self.running = False
        self.shutdown_event = threading.Event()
        self.job_futures: Dict[str, concurrent.futures.Future] = {}
        self.last_run_times: Dict[str, datetime] = {}
        self._lock = threading.Lock()
        self.database_manager = DatabaseManager()

    def start(self, max_workers: int = MAX_WORKERS):
        """Start the job scheduler with the specified number of workers."""
        if self.running:
            logger.warning("Job scheduler is already running")
            return

        logger.info(f"Starting market data job scheduler with {max_workers} workers")
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
        logger.debug(f"ThreadPoolExecutor created with max_workers={self.executor._max_workers}")
        self.running = True
        self.shutdown_event.clear()

        # Check if sales history catchup is needed and start it
        self._check_and_start_sales_catchup()

        # Start the main scheduling loop
        self.schedule_loop_future = self.executor.submit(self._schedule_loop)

    def stop(self, timeout: int = 30):
        """Stop the job scheduler and wait for running jobs to complete."""
        if not self.running:
            logger.warning("Job scheduler is not running")
            return

        logger.info("Stopping market data job scheduler...")
        self.running = False
        self.shutdown_event.set()

        # Wait for the scheduling loop to finish
        if hasattr(self, "schedule_loop_future"):
            try:
                self.schedule_loop_future.result(timeout=5)
            except concurrent.futures.TimeoutError:
                logger.warning("Schedule loop did not finish within timeout")

        # Wait for running jobs to complete
        with self._lock:
            running_jobs = list(self.job_futures.values())

        for future in running_jobs:
            try:
                future.result(timeout=timeout // len(running_jobs) if running_jobs else timeout)
            except concurrent.futures.TimeoutError:
                logger.warning(f"Job did not complete within timeout: {future}")
            except Exception as e:
                logger.error(f"Error waiting for job completion: {e}")

        # Shutdown the executor
        if self.executor:
            self.executor.shutdown(wait=True)
            self.executor = None

        logger.info("Market data job scheduler stopped")

    def _check_and_start_sales_catchup(self):
        """Check if sales history catchup is needed and start it if necessary."""
        # Check if sales history catchup is enabled (single source of truth in config.py)
        if not config.ENABLE_SALES_HISTORY_CATCHUP:
            logger.info("Sales history catchup is disabled via ENABLE_SALES_HISTORY_CATCHUP=false")
            return

        try:
            logger.debug("Checking if sales history catchup is needed...")

            # The sales history processor will automatically determine if catchup is needed
            # based on how far behind we are from the tip
            mode = sales_history_processor.determine_processing_mode()

            if mode == "FULL_CATCHUP":
                logger.info("Sales history is >50 blocks behind tip, starting Full Catchup Mode")

                # Update CPID cache first
                sales_history_processor.update_cpid_cache()

                # Start catchup mode with the determined mode to avoid race conditions
                if not sales_history_processor.catchup_running:
                    sales_history_processor.start_catchup_mode(mode=mode)
                    logger.debug("Sales history catchup mode started in background")
                else:
                    logger.debug("Sales history catchup already running")
            else:
                logger.debug(f"Sales history in {mode} mode, no bulk catchup needed")

        except Exception as e:
            logger.error(f"Error checking/starting sales history catchup: {e}")
            # Don't fail the market data jobs if catchup check fails

    def _schedule_loop(self):
        """Main scheduling loop that runs jobs at their specified intervals."""
        logger.debug("Market data job scheduler loop started")

        while self.running and not self.shutdown_event.is_set():
            try:
                # Skip market data cycle when CP nodes are rate-limited
                # This preserves rate budget for critical per-block indexing queries
                if is_rate_limited():
                    logger.debug("Rate limiting active on CP nodes - skipping market data cycle")
                    self.shutdown_event.wait(timeout=10)
                    continue

                current_time = datetime.now()

                # MARKET_DATA_JOBS limits which jobs run (all of them when unset)
                enabled_jobs = config.MARKET_DATA_JOBS

                # Check if stamp market data update is due
                if "stamp" in enabled_jobs and self._is_job_due("stamp_update", STAMP_UPDATE_INTERVAL, current_time):
                    self._submit_job("stamp_update", self._update_stamp_market_data_job)

                # Check if SRC-20 market data update is due
                if "src20" in enabled_jobs and self._is_job_due("src20_update", SRC20_UPDATE_INTERVAL, current_time):
                    self._submit_job("src20_update", self._update_src20_market_data_job)

                # Check if collection market data update is due
                if "collection" in enabled_jobs and self._is_job_due(
                    "collection_update", COLLECTION_UPDATE_INTERVAL, current_time
                ):
                    self._submit_job("collection_update", self._update_collection_market_data_job)

                # TEMPORARILY DISABLED: Holder count catchup causing lock contention
                # TODO: Re-enable after optimizing query performance
                # if self._is_job_due("holder_count_catchup", HOLDER_COUNT_UPDATE_INTERVAL, current_time):
                #     self._submit_job("holder_count_catchup", self._update_holder_count_catchup_job)

                # Clean up completed jobs
                self._cleanup_completed_jobs()

                # Track active jobs (without verbose logging)
                active_jobs = []
                for job_name, future in self.job_futures.items():
                    if not future.done():
                        active_jobs.append(job_name)

                # Sleep for a short interval before checking again
                self.shutdown_event.wait(timeout=5)  # Check every 5 seconds for faster updates

            except Exception as e:
                logger.error(f"Error in job scheduler loop: {e}")
                if not self.shutdown_event.is_set():
                    time.sleep(60)  # Wait before retrying

        logger.debug("Market data job scheduler loop finished")

    def _is_job_due(self, job_name: str, interval: int, current_time: datetime) -> bool:
        """Check if a job is due to run based on its interval."""
        last_run = self.last_run_times.get(job_name)
        if last_run is None:
            logger.debug(f"Job {job_name} has never run before, marking as due")
            return True  # Never run before

        time_since_last_run = (current_time - last_run).total_seconds()
        is_due = time_since_last_run >= interval
        if not is_due:
            logger.debug(f"Job {job_name} not due yet: {time_since_last_run:.1f}s since last run (interval: {interval}s)")
        return is_due

    def _submit_job(self, job_name: str, job_function):
        """Submit a job to the executor if it's not already running."""
        try:
            with self._lock:
                # Check if job is already running
                if job_name in self.job_futures:
                    future = self.job_futures[job_name]
                    if not future.done():
                        logger.debug(f"Job {job_name} is already running, skipping")
                        return

                # Submit the job
                if self.executor and self.running:
                    logger.debug(f"📋 Submitting market data job: {job_name}")

                    try:
                        # Add debug wrapper to ensure job starts
                        def job_wrapper():
                            logger.debug(f"🚀 Starting market data job: {job_name}")
                            start_time = time.time()
                            try:
                                result = job_function()
                                elapsed = time.time() - start_time
                                logger.debug(f"✅ Completed market data job: {job_name} in {elapsed:.1f}s")
                                return result
                            except Exception as job_error:
                                elapsed = time.time() - start_time
                                logger.error(f"❌ Error in market data job {job_name} after {elapsed:.1f}s: {job_error}")
                                import traceback

                                logger.error(f"Job traceback: {traceback.format_exc()}")
                                raise

                        future = self.executor.submit(job_wrapper)
                        self.job_futures[job_name] = future
                        self.last_run_times[job_name] = datetime.now()
                        logger.debug(f"📤 Job {job_name} submitted successfully")
                    except Exception as submit_error:
                        logger.error(f"Failed to submit job {job_name}: {submit_error}")
                        import traceback

                        logger.error(f"Submit traceback: {traceback.format_exc()}")
                        raise
                else:
                    logger.warning(f"Cannot submit job {job_name}: executor={self.executor}, running={self.running}")
        except Exception as e:
            logger.error(f"Error in _submit_job for {job_name}: {e}")
            import traceback

            logger.error(f"Full traceback: {traceback.format_exc()}")
            raise

    def _cleanup_completed_jobs(self):
        """Remove completed jobs from the tracking dictionary."""
        with self._lock:
            completed_jobs = []
            for job_name, future in self.job_futures.items():
                if future.done():
                    try:
                        # Check for exceptions
                        future.result()
                        logger.debug(f"Job {job_name} completed successfully")
                    except Exception as e:
                        logger.error(f"Job {job_name} failed with error: {e}")
                        import traceback

                        logger.error(f"Job {job_name} traceback: {traceback.format_exc()}")
                    completed_jobs.append(job_name)

            for job_name in completed_jobs:
                del self.job_futures[job_name]

    def _update_stamp_market_data_job(self):
        """
        Background job to update stamp market data using activity-based optimization.

        Uses activity levels to prioritize updates and reduce API calls.
        """
        from index_core.background_coordinator import BackgroundCoordinator

        coordinator = BackgroundCoordinator.get_instance()

        if not coordinator.start_task("market_data_stamps", is_heavy=True):
            logger.debug("Skipping stamp market data update - another heavy operation is running")
            return

        try:
            logger.debug("Starting stamp market data update cycle")
            start_time = time.time()

            try:
                # Use existing database connection without initialization
                task_db = self.database_manager.connect()

                try:
                    # Log current activity level distribution for monitoring
                    from index_core.activity_calculator import StampActivityCalculator

                    StampActivityCalculator.log_activity_stats(task_db)
                except Exception as e:
                    logger.warning(f"Failed to log activity stats: {e}")
                    # Continue without logging stats

                # Get stamps that need market data updates
                stamps_to_update = self._get_stamps_needing_update(task_db)

                if not stamps_to_update:
                    logger.debug("📭 No stamps need market data updates at this time")
                    return

                logger.debug(f"📊 Starting activity-based market data update for {len(stamps_to_update)} stamps")

                # Process stamps in batches to avoid overwhelming external APIs
                batches = self._split_into_batches(stamps_to_update, STAMP_BATCH_SIZE)
                total_batches = len(batches)
                logger.debug(f"🔄 Processing {len(stamps_to_update)} stamps in {total_batches} batches")

                for batch_num, batch in enumerate(batches, 1):
                    if self.shutdown_event.is_set():
                        logger.info("🛑 Shutdown requested, stopping stamp updates")
                        break

                    if batch_num % 10 == 0 or batch_num == 1 or batch_num == total_batches:
                        logger.debug(f"📈 Stamp update progress: {batch_num}/{total_batches} batches")
                    self._process_stamp_batch(task_db, batch)

                    # Rate limiting between batches
                    if not self.shutdown_event.is_set():
                        time.sleep(0.1)  # Small delay to prevent CPU spinning

                elapsed_time = time.time() - start_time
                logger.debug(
                    f"✅ Stamp market data update complete: {len(stamps_to_update)} stamps processed in {elapsed_time:.1f}s"
                )

            finally:
                task_db.close()

        except Exception as e:
            logger.error(f"Error in stamp market data update job: {e}")
            if not config.FORCE:
                raise
        finally:
            coordinator.end_task("market_data_stamps", is_heavy=True)

    def _get_src20_tokens_from_database(self, db) -> Set[str]:
        """Get all SRC-20 tokens that exist in the database."""
        try:
            with db.cursor() as cursor:
                cursor.execute("""
                    SELECT DISTINCT tick
                    FROM SRC20Valid
                    WHERE tick IS NOT NULL
                    AND tick != ''
                    ORDER BY tick
                """)

                results = cursor.fetchall()
                tokens = {row[0] for row in results}
                logger.debug(f"Found {len(tokens)} unique SRC-20 tokens in database")
                return tokens

        except Exception as e:
            logger.error(f"Error fetching SRC-20 tokens from database: {e}")
            return set()

    def _update_src20_market_data_job(self):
        """
        Background job to update SRC-20 market data with external exchange data.

        Uses exchange APIs for SRC-20 token data.
        """
        from index_core.background_coordinator import BackgroundCoordinator

        coordinator = BackgroundCoordinator.get_instance()

        if not coordinator.start_task("market_data_src20", is_heavy=True):
            logger.debug("Skipping SRC-20 market data update - another heavy operation is running")
            return

        try:
            logger.debug("Starting SRC-20 market data update cycle")
            start_time = time.time()

            # Use existing database connection without initialization
            task_db = self.database_manager.connect()

            try:
                # First, get all SRC-20 tokens that exist in our database
                database_tokens = self._get_src20_tokens_from_database(task_db)

                if not database_tokens:
                    logger.warning("No SRC-20 tokens found in database")
                    return

                # Create a single worker instance
                src20_worker = SRC20Worker()

                # Initialize lookups to avoid UnboundLocalError
                openstamp_lookup = {}

                # Define normalize_token function for case-insensitive token matching
                def normalize_token(token):
                    """Normalize token for case-insensitive comparison, handling Unicode properly."""
                    # Normalize Unicode (NFD decomposition)
                    normalized = unicodedata.normalize("NFD", token)
                    # Convert to uppercase
                    return normalized.upper()

                # Create case-insensitive mappings for database tokens early
                # This ensures database_tokens_normalized is always initialized
                database_tokens_normalized = {normalize_token(token): token for token in database_tokens}

                # Fetch ALL market data from OpenStamp in ONE call
                openstamp_tokens = src20_worker.fetch_all_openstamp_data()

                if openstamp_tokens:
                    # Convert OpenStamp data to a lookup dict by token name
                    for token_data in openstamp_tokens:
                        tick = token_data.get("name", "").upper()
                        # Filter: Only process tokens <= 5 characters (SRC-20 spec)
                        if tick and len(tick) <= 5:
                            openstamp_lookup[tick] = token_data

                    openstamp_token_set = set(openstamp_lookup.keys())
                    logger.debug(f"OpenStamp: Retrieved {len(openstamp_token_set)} tokens")

                    # Create case-insensitive mappings for matching (with Unicode normalization)
                    openstamp_tokens_normalized = {normalize_token(token): token for token in openstamp_lookup.keys()}

                    # Find intersection using normalized matching
                    matching_tokens_normalized = database_tokens_normalized.keys() & openstamp_tokens_normalized.keys()

                    # Convert back to original database case for processing
                    tokens_to_process = {database_tokens_normalized[token_norm] for token_norm in matching_tokens_normalized}

                    logger.debug(
                        f"Processing {len(tokens_to_process)} tokens (intersection of {len(database_tokens)} database and {len(openstamp_token_set)} OpenStamp tokens)"
                    )

                    # Process each token from the intersection
                    processed_count = 0
                    error_count = 0

                    for tick in tokens_to_process:
                        if self.shutdown_event.is_set():
                            logger.info("Shutdown requested, stopping SRC-20 updates")
                            break

                        try:
                            # Get the OpenStamp data for this token (using uppercase for lookup)
                            tick_upper = tick.upper()
                            token_data = openstamp_lookup[tick_upper]

                            # Transform and store the market data
                            market_data = src20_worker.transform_openstamp_data(token_data)
                            if market_data:
                                market_data_service.update_src20_market_data(tick, market_data, task_db)

                                # Store source tracking data for effectiveness analysis
                                source_data = {"openstamp": market_data}
                                src20_worker._store_source_data(tick, source_data, db=task_db)

                                processed_count += 1

                                if processed_count % 50 == 0:
                                    logger.debug(f"Processed {processed_count} tokens...")
                            else:
                                error_count += 1
                        except Exception as e:
                            error_count += 1
                            logger.warning(f"Error processing token {tick}: {e}")

                    if error_count > 0:
                        logger.warning(f"OpenStamp: Processed {processed_count} tokens ({error_count} errors)")
                    else:
                        logger.debug(f"OpenStamp: Processed {processed_count} tokens successfully")
                else:
                    logger.warning("OpenStamp: No data retrieved")

                # Fetch ALL market data from StampScan in ONE call
                stampscan_tokens = src20_worker.fetch_all_stampscan_data()
                stampscan_lookup = {}

                if stampscan_tokens:
                    # Convert StampScan data to a lookup dict by token name
                    for token_data in stampscan_tokens:
                        tick = token_data.get("tick", "").upper()
                        # Filter: Only process tokens <= 5 characters (SRC-20 spec)
                        if tick and len(tick) <= 5:
                            stampscan_lookup[tick] = token_data

                    stampscan_token_set = set(stampscan_lookup.keys())
                    logger.debug(f"StampScan: Retrieved {len(stampscan_token_set)} tokens")
                elif config.ENABLE_STAMPSCAN:
                    logger.warning("StampScan: No data retrieved")

                # Now process ALL tokens with multi-source aggregation
                # Get union of all tokens from both sources
                all_tokens = set()
                if openstamp_lookup:
                    all_tokens.update(openstamp_lookup.keys())
                if stampscan_lookup:
                    all_tokens.update(stampscan_lookup.keys())

                # Find intersection with database tokens
                all_tokens_normalized = {normalize_token(token): token for token in all_tokens}
                matching_tokens_normalized = database_tokens_normalized.keys() & all_tokens_normalized.keys()

                # Convert back to original case for processing
                tokens_to_process = {database_tokens_normalized[token_norm] for token_norm in matching_tokens_normalized}

                logger.debug(f"Processing {len(tokens_to_process)} tokens from all sources")

                # Process each token with data from ALL available sources
                processed_count = 0
                error_count = 0

                for tick in tokens_to_process:
                    if self.shutdown_event.is_set():
                        logger.info("Shutdown requested, stopping SRC-20 updates")
                        break

                    try:
                        tick_upper = tick.upper()
                        source_data = {}

                        # Collect data from OpenStamp
                        if tick_upper in openstamp_lookup:
                            openstamp_data = src20_worker.transform_openstamp_data(openstamp_lookup[tick_upper])
                            if openstamp_data:
                                source_data["openstamp"] = openstamp_data

                        # Collect data from StampScan
                        if tick_upper in stampscan_lookup:
                            stampscan_data = src20_worker.transform_stampscan_data(stampscan_lookup[tick_upper])
                            if stampscan_data:
                                source_data["stampscan"] = stampscan_data

                        # Only process if we have data from at least one source
                        if source_data:
                            # Aggregate data from all sources
                            aggregated_data = src20_worker._aggregate_multi_source_data(tick, source_data)
                            if aggregated_data:
                                market_data_service.update_src20_market_data(tick, aggregated_data, task_db)

                                # Store source tracking data for effectiveness analysis
                                src20_worker._store_source_data(tick, source_data, db=task_db)

                                processed_count += 1

                                if processed_count % 50 == 0:
                                    logger.debug(f"Processed {processed_count} tokens...")
                            else:
                                error_count += 1

                    except Exception as e:
                        error_count += 1
                        logger.warning(f"Error processing token {tick}: {e}")

                if error_count > 0:
                    logger.warning(f"Multi-source: Processed {processed_count} tokens ({error_count} errors)")
                else:
                    logger.debug(f"Multi-source: Processed {processed_count} tokens successfully")

                # Update tokens with exchange-specific data (KuCoin, BitMart)
                for tick in SRC20_EXCHANGE_MAPPINGS:
                    try:
                        token_data = src20_worker.process_src20_market_data(tick)
                        if token_data:
                            market_data_service.update_src20_market_data(tick, token_data, task_db)
                            logger.debug(f"Exchange: Updated {tick} token")
                        else:
                            logger.warning(f"Exchange: No market data returned for {tick}")
                    except Exception as e:
                        logger.error(f"Error updating {tick} from exchange: {e}")

                elapsed_time = time.time() - start_time
                logger.debug(f"SRC-20 update complete: {processed_count} tokens in {elapsed_time:.1f}s")

            finally:
                task_db.close()

        except Exception as e:
            logger.error(f"Error in SRC-20 market data update job: {e}")
            import traceback

            logger.error(f"Full traceback: {traceback.format_exc()}")
            if not config.FORCE:
                raise
        finally:
            coordinator.end_task("market_data_src20", is_heavy=True)

    def _update_collection_market_data_job(self):
        """
        Background job to update collection market data.

        Aggregates individual asset data into collection-level metrics.
        """
        from index_core.background_coordinator import BackgroundCoordinator

        coordinator = BackgroundCoordinator.get_instance()

        if not coordinator.start_task("market_data_collections", is_heavy=False):
            logger.debug("Skipping collection market data update - another operation is running")
            return

        try:
            logger.debug("Starting collection market data update cycle")
            start_time = time.time()

            try:
                # Use existing database connection without initialization
                task_db = self.database_manager.connect()

                try:
                    # Get collections that need market data updates
                    collections_to_update = self._get_collections_needing_update(task_db)

                    if not collections_to_update:
                        logger.warning("No collections need market data updates - check collections table")
                        return

                    logger.debug(f"Updating market data for {len(collections_to_update)} collections")

                    # Process collections
                    for collection_id in collections_to_update:
                        if self.shutdown_event.is_set():
                            logger.info("Shutdown requested, stopping collection updates")
                            break

                        self._process_collection_update(task_db, collection_id)

                    elapsed_time = time.time() - start_time
                    logger.debug(
                        f"Collection update complete: {len(collections_to_update)} collections in {elapsed_time:.1f}s"
                    )
                except Exception as e:
                    logger.error(f"Error processing collections: {e}")
                    raise

            finally:
                task_db.close()

        except Exception as e:
            logger.error(f"Error in collection market data update job: {e}")
            if not config.FORCE:
                raise
        finally:
            coordinator.end_task("market_data_collections", is_heavy=False)

    def _update_holder_count_catchup_job(self):
        """
        Background job to update SRC-20 holder counts that are missing or outdated.

        This job catches up tokens with NULL or stale holder_count, total_minted,
        or progress_percentage data.
        """
        logger.debug("Starting holder count catchup job")
        start_time = time.time()

        try:
            # Get current block height and tip
            task_db = self.database_manager.connect()

            try:
                # Get the current indexed block height
                with task_db.cursor() as cursor:
                    cursor.execute("SELECT MAX(block_index) FROM blocks")
                    result = cursor.fetchone()
                    current_block = result[0] if result and result[0] else 0

                # Get blockchain tip from backend
                from index_core.backend import Backend

                backend = Backend()
                tip_block = backend.getblockcount()

                # Run the holder count catchup job
                updated_count = holder_count_catchup_job.run(current_block, tip_block)

                elapsed_time = time.time() - start_time
                if updated_count > 0:
                    logger.info(f"Holder count catchup complete: {updated_count} tokens updated in {elapsed_time:.1f}s")
                else:
                    logger.debug(f"Holder count catchup complete: no updates needed (took {elapsed_time:.1f}s)")

            finally:
                task_db.close()

        except Exception as e:
            logger.error(f"Error in holder count catchup job: {e}")
            if not config.FORCE:
                raise

    def _get_stamps_needing_update(self, db) -> List[str]:
        """Get list of stamp CPIDs that need market data updates using activity-based intervals."""
        from index_core.activity_calculator import StampActivityCalculator

        try:
            # Use the activity calculator to get stamps prioritized by activity level
            stamps_dict = StampActivityCalculator.get_stamps_needing_update(
                db, limit=STAMP_SELECTION_LIMIT, min_block=config.MARKET_DATA_STAMP_MIN_BLOCK
            )

            # Extract just the CPIDs for processing
            cpids = list(stamps_dict.keys())

            # Log the activity distribution for monitoring
            if cpids:
                activity_counts: Dict[str, int] = {}
                for cpid, (stamp, activity_level) in stamps_dict.items():
                    # Handle both enum and string activity levels for compatibility
                    level_str = activity_level.value if hasattr(activity_level, "value") else str(activity_level)
                    activity_counts[level_str] = activity_counts.get(level_str, 0) + 1

                logger.debug(
                    f"Found {len(cpids)} stamps needing activity-based updates: {activity_counts} "
                    f"(limit: {STAMP_SELECTION_LIMIT})"
                )
            else:
                logger.debug("No stamps need market data updates at this time")

            return cpids

        except Exception as e:
            logger.error(f"Error getting activity-based stamps needing update: {e}")
            logger.warning("Falling back to legacy update logic...")

            # Fallback to old logic if activity calculator fails
            from index_core.database import get_stamps_needing_market_update

            cpids = get_stamps_needing_market_update(
                db,
                update_interval_minutes=STAMP_UPDATE_INTERVAL // 60,
                limit=STAMP_SELECTION_LIMIT,
                min_block=config.MARKET_DATA_STAMP_MIN_BLOCK,
            )

            logger.info(f"Found {len(cpids)} stamps using legacy logic (fallback)")
            return cpids

    def _get_collections_needing_update(self, db) -> List[str]:
        """Get list of collection IDs that need market data updates."""
        try:
            # Query for collections that haven't been updated recently
            query = """
            SELECT DISTINCT HEX(c.collection_id)
            FROM collections c
            LEFT JOIN collection_market_data cmd ON c.collection_id = cmd.collection_id
            WHERE cmd.last_updated IS NULL
               OR cmd.last_updated < DATE_SUB(NOW(), INTERVAL %s MINUTE)
            LIMIT %s
            """

            cursor = db.cursor()
            cursor.execute(query, (COLLECTION_UPDATE_INTERVAL // 60, 50))
            results = cursor.fetchall()
            cursor.close()

            return [row[0] for row in results]

        except Exception as e:
            logger.error(f"Error getting collections needing update: {e}")
            return []

    def _process_stamp_batch(self, db, stamp_cpids: List[str]):
        """Process a batch of stamps for market data updates with detailed analysis."""
        try:
            # All CPIDs are now pre-filtered as valid Counterparty assets in the SQL query
            # No need for additional Python-side filtering!
            logger.debug(f"Processing detailed market data for {len(stamp_cpids)} pre-validated stamps")

            # Use StampWorker for detailed market data processing
            # This provides comprehensive analysis: dispensers, dispenses, balances, volume metrics, etc.
            # StampWorker now uses a shared processor instance to avoid repeated initialization
            stamp_worker = StampWorker()
            processed_count = 0
            error_count = 0

            for cpid in stamp_cpids:
                if self.shutdown_event.is_set():
                    logger.info("Shutdown requested, stopping stamp processing")
                    break

                try:
                    # StampWorker.process_stamp_market_data() includes validation and comprehensive analysis
                    market_data = stamp_worker.process_stamp_market_data(cpid)

                    if market_data:
                        # Extract holder cache data if present
                        holder_cache_data = market_data.pop("_holder_cache_data", None)

                        # Debug logging for holder cache data
                        if holder_cache_data:
                            logger.debug(f"Found holder cache data for {cpid}: {len(holder_cache_data)} holders")
                        else:
                            logger.debug(f"No holder cache data found for {cpid}")

                        # Store the detailed market data using the service (reuse connection)
                        market_data_service.update_stamp_market_data(cpid, market_data, db)
                        processed_count += 1

                        if processed_count % 5 == 0:  # Log every 5 successful updates
                            logger.debug(f"✅ Processed {processed_count}/{len(stamp_cpids)} stamps in batch")

                        # Populate holder cache if we have holder data
                        if holder_cache_data and isinstance(holder_cache_data, list):
                            logger.debug(f"Populating holder cache for {cpid} with {len(holder_cache_data)} holders")
                            self._populate_holder_cache(db, cpid, holder_cache_data)
                        else:
                            logger.debug(f"Skipping holder cache population for {cpid} - no valid data")
                    else:
                        error_count += 1
                        logger.debug(f"No market data generated for {cpid}")

                except Exception as e:
                    error_count += 1
                    logger.warning(f"Error processing detailed market data for {cpid}: {e}")

            success_rate = (processed_count / len(stamp_cpids) * 100) if stamp_cpids else 0
            logger.debug(
                f"Batch complete: {processed_count}/{len(stamp_cpids)} stamps processed ({success_rate:.1f}% success)"
            )

        except Exception as e:
            logger.error(f"Error processing stamp batch: {e}")

    def _process_src20_batch(self, db, token_ticks: List[str], src20_worker: Optional["SRC20Worker"] = None):
        """Process a batch of SRC-20 tokens for market data updates."""
        try:
            logger.debug(f"Processing SRC-20 market data for {len(token_ticks)} tokens")

            # Use provided worker or create new one (for backward compatibility)
            if src20_worker is None:
                src20_worker = SRC20Worker()
            processed_count = 0
            error_count = 0

            for tick in token_ticks:
                if self.shutdown_event.is_set():
                    logger.info("Shutdown requested, stopping SRC-20 processing")
                    break

                try:
                    # SRC20Worker currently has placeholder implementation
                    # TODO: This will be enhanced with real exchange API integration
                    market_data = src20_worker.process_src20_market_data(tick)

                    if market_data:
                        market_data_service.update_src20_market_data(tick, market_data, db)
                        processed_count += 1

                        if processed_count % 5 == 0:  # Log every 5 successful updates
                            logger.debug(f"✅ Processed {processed_count}/{len(token_ticks)} SRC-20 tokens in batch")
                    else:
                        error_count += 1
                        logger.debug(f"No market data generated for SRC-20 {tick}")

                except Exception as e:
                    error_count += 1
                    logger.warning(f"Error processing SRC-20 market data for {tick}: {e}")

            success_rate = (processed_count / len(token_ticks) * 100) if token_ticks else 0
            logger.debug(
                f"SRC-20 batch complete: {processed_count}/{len(token_ticks)} tokens processed ({success_rate:.1f}% success)"
            )

        except Exception as e:
            logger.error(f"Error processing SRC-20 batch: {e}")

    def _process_collection_update(self, db, collection_id: str):
        """Process collection market data aggregation."""
        try:
            logger.debug(f"Processing collection aggregation for {collection_id}")

            # Get all stamps in this collection
            with db.cursor() as cursor:
                # Get collection stamps with their market data
                query = """
                    SELECT
                        s.cpid,
                        s.stamp,
                        smd.floor_price_btc,
                        smd.holder_count,
                        smd.volume_24h_btc,
                        smd.volume_7d_btc,
                        smd.volume_30d_btc,
                        smd.total_volume_btc
                    FROM collection_stamps cs
                    JOIN StampTableV4 s ON cs.stamp = s.stamp
                    LEFT JOIN stamp_market_data smd ON s.cpid = smd.cpid
                    WHERE cs.collection_id = UNHEX(%s)
                """
                cursor.execute(query, (collection_id,))
                stamps = cursor.fetchall()

                if not stamps:
                    logger.debug(f"No stamps found for collection {collection_id}")
                    return

                logger.debug(f"Found {len(stamps)} stamps in collection {collection_id}")

                # Calculate aggregated metrics
                floor_prices = []
                volume_24h_values = []
                volume_7d_values = []
                volume_30d_values = []
                total_volume_values = []
                total_stamps = len(stamps)
                unique_holders = set()

                for stamp in stamps:
                    cpid, stamp_num, floor_price, holder_count, vol_24h, vol_7d, vol_30d, total_vol = stamp

                    # Collect floor prices (only from stamps that have active markets)
                    if floor_price is not None and float(floor_price) > 0:
                        floor_prices.append(float(floor_price))

                    # Aggregate volume data
                    if vol_24h is not None:
                        volume_24h_values.append(float(vol_24h))
                    if vol_7d is not None:
                        volume_7d_values.append(float(vol_7d))
                    if vol_30d is not None:
                        volume_30d_values.append(float(vol_30d))
                    if total_vol is not None:
                        total_volume_values.append(float(total_vol))

                    # Get unique holders for this stamp
                    if cpid:
                        holder_query = """
                            SELECT DISTINCT address
                            FROM stamp_holder_cache
                            WHERE cpid = %s AND quantity > 0
                        """
                        cursor.execute(holder_query, (cpid,))
                        stamp_holders = cursor.fetchall()
                        for holder in stamp_holders:
                            unique_holders.add(holder[0])

                # Calculate collection metrics
                collection_data = {
                    "total_stamps": total_stamps,
                    "floor_price_btc": min(floor_prices) if floor_prices else None,
                    "avg_price_btc": sum(floor_prices) / len(floor_prices) if floor_prices else None,
                    "unique_holders": len(unique_holders) if unique_holders else 0,
                    "volume_24h_btc": sum(volume_24h_values) if volume_24h_values else 0,
                    "volume_7d_btc": sum(volume_7d_values) if volume_7d_values else 0,
                    "volume_30d_btc": sum(volume_30d_values) if volume_30d_values else 0,
                    "total_volume_btc": sum(total_volume_values) if total_volume_values else 0,
                    "listed_stamps": len(floor_prices),  # Stamps with active markets
                }

                logger.debug(
                    f"Collection {collection_id} aggregation: {len(floor_prices)} listed stamps, "
                    f"floor: {collection_data['floor_price_btc']}, holders: {collection_data['unique_holders']}"
                )

            market_data_service.update_collection_market_data(collection_id, collection_data, db)
            logger.debug(f"Updated collection market data for {collection_id}")

        except Exception as e:
            logger.error(f"Error processing collection {collection_id}: {e}")

    def _split_into_batches(self, items: List, batch_size: int) -> List[List]:
        """Split a list into batches of specified size."""
        return [items[i : i + batch_size] for i in range(0, len(items), batch_size)]

    def _populate_holder_cache(self, db, cpid: str, holder_data: List[Dict]):
        """
        Populate the stamp_holder_cache table with individual holder data.

        Args:
            db: Database connection
            cpid: Counterparty asset ID
            holder_data: List of holder dictionaries with address and quantity
        """
        try:
            if not holder_data:
                logger.debug(f"No holder data provided for {cpid}")
                return

            logger.debug(f"Populating holder cache for {cpid} with {len(holder_data)} holders")

            # Sort holders by quantity (descending) to assign rank positions
            sorted_holders = sorted(holder_data, key=lambda x: x["quantity"], reverse=True)
            total_supply = sum(holder["quantity"] for holder in holder_data)

            # Perform the database operations
            with db.cursor() as cursor:
                # Clear existing cache for this stamp
                cursor.execute("DELETE FROM stamp_holder_cache WHERE cpid = %s", (cpid,))
                deleted_count = cursor.rowcount
                logger.debug(f"Deleted {deleted_count} existing holder cache records for {cpid}")

                # Insert new holder records
                insert_values = []
                for rank, holder in enumerate(sorted_holders, 1):
                    address = holder["address"]
                    quantity = holder["quantity"]
                    percentage = (quantity / total_supply * 100) if total_supply > 0 else 0

                    insert_values.append(
                        (
                            cpid,
                            address,
                            quantity,
                            percentage,
                            rank,
                            "counterparty",  # balance_source
                            None,  # last_tx_block (can be added later if needed)
                        )
                    )

                # Batch insert all holders
                if insert_values:
                    cursor.executemany(
                        """
                        INSERT INTO stamp_holder_cache
                        (cpid, address, quantity, percentage, rank_position, balance_source, last_tx_block)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                        insert_values,
                    )

                    inserted_count = cursor.rowcount
                    logger.debug(f"Inserted {inserted_count} holder cache records for {cpid}")

                    # Verify the insertion
                    cursor.execute("SELECT COUNT(*) FROM stamp_holder_cache WHERE cpid = %s", (cpid,))
                    final_count = cursor.fetchone()[0]
                    logger.debug(f"Final holder cache count for {cpid}: {final_count}")

                    if final_count != len(insert_values):
                        logger.warning(f"Expected {len(insert_values)} records but found {final_count} for {cpid}")
                else:
                    logger.debug(f"No valid holder records to insert for {cpid}")

            # Commit the transaction if not in autocommit mode
            try:
                db.commit()
                logger.debug(f"Successfully committed holder cache for {cpid}")
            except Exception as commit_error:
                logger.debug(f"Commit not needed (likely autocommit mode) for {cpid}: {commit_error}")

        except Exception as e:
            # Rollback on error if possible
            try:
                db.rollback()
                logger.debug(f"Rolled back holder cache transaction for {cpid}")
            except Exception as rollback_error:
                logger.debug(f"Rollback not needed (likely autocommit mode) for {cpid}: {rollback_error}")

            logger.error(f"Error populating holder cache for {cpid}: {e}")
            raise


# Global job scheduler instance
market_data_job_scheduler = MarketDataJobScheduler()


def is_market_data_jobs_running() -> bool:
    """Check if market data job scheduler is running."""
    return market_data_job_scheduler.running


def has_active_market_data_jobs() -> bool:
    """Check if any market data jobs are actively processing."""
    if not market_data_job_scheduler.running:
        return False
    with market_data_job_scheduler._lock:
        for future in market_data_job_scheduler.job_futures.values():
            if not future.done():
                return True
    return False


def start_sales_history_catchup():
    """
    Start only the sales history catchup process.
    This runs independently of the full market data scheduler to ensure
    we capture sales data from the beginning, not just when near the tip.
    """
    # Check if sales history catchup is enabled (single source of truth in config.py)
    if not config.ENABLE_SALES_HISTORY_CATCHUP:
        logger.info("Sales history catchup is disabled via ENABLE_SALES_HISTORY_CATCHUP=false")
        return

    # Check if catchup is already running
    if sales_history_processor.catchup_running:
        logger.debug("Sales history catchup is already running, skipping start")
        return

    try:
        logger.debug("Starting sales history catchup independently...")

        # The sales history processor will automatically determine if catchup is needed
        # based on how far behind we are from the tip
        mode = sales_history_processor.determine_processing_mode()

        if mode == "FULL_CATCHUP":
            logger.info("Sales history is >50 blocks behind tip, starting Full Catchup Mode")

            # Update CPID cache first
            sales_history_processor.update_cpid_cache()

            # Start catchup mode with the determined mode to avoid race conditions
            sales_history_processor.start_catchup_mode(mode=mode)
            logger.debug("Sales history catchup mode started in background")
        else:
            logger.debug(f"Sales history in {mode} mode, no bulk catchup needed")

    except Exception as e:
        logger.error(f"Error starting sales history catchup: {e}")
        # Don't fail - this is a non-critical background process


def start_market_data_jobs(max_workers: int = MAX_WORKERS):
    """Start the market data job scheduler."""
    market_data_job_scheduler.start(max_workers)


def stop_market_data_jobs(timeout: int = 30):
    """Stop the market data job scheduler."""
    market_data_job_scheduler.stop(timeout)


def update_market_data_async(db):
    """
    Async function to trigger market data updates.

    This function can be called from the main indexer loop similar to update_cpids_async.
    """
    try:
        logger.debug("Triggering market data updates")

        # Submit individual job updates if scheduler is not running
        if not market_data_job_scheduler.running:
            logger.debug("Job scheduler not running, starting individual updates")

            # Create executor for one-time updates
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                # Submit stamp and SRC-20 updates
                stamp_future = executor.submit(market_data_job_scheduler._update_stamp_market_data_job)
                src20_future = executor.submit(market_data_job_scheduler._update_src20_market_data_job)

                # Wait for completion
                stamp_future.result()
                src20_future.result()

                # Update collections after individual assets
                market_data_job_scheduler._update_collection_market_data_job()
        else:
            logger.debug("Job scheduler is running, updates will be handled automatically")

    except Exception as e:
        logger.error(f"Error in update_market_data_async: {e}")
        if not config.FORCE:
            raise
