# SPDX-FileCopyrightText: 2021-2026 Alliander N.V.
#
# SPDX-License-Identifier: MPL-2.0

"""Range-based and continuous AROME ingestion into a separate storage repository."""

import re
import tarfile
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from threading import RLock
from time import monotonic

import requests
import xarray as xr
from loguru import logger
from weather_provider_api.weather.base_models.repository import (
    RepoDataFetchResult,
    RepoUpdateResult,
    WeatherRepositoryBase,
    WeatherRepositoryConfiguration,
)
from weather_provider_api.weather.sources.knmi.client.downloads import DownloadedFile, KDPDownloads
from weather_provider_api.weather.sources.knmi.client.kdp import (
    KDPDataset,
    KDPFile,
    KDPQuotaError,
    KNMIDataPlatformClient,
)
from weather_provider_api.weather.sources.knmi.client.notifications import KDPNotification, KDPNotificationSubscriber
from weather_provider_api.weather.sources.knmi.models.arome.processing import (
    FORECAST_HORIZON_DAYS,
    forecast_cycle,
    process_archive,
)
from weather_provider_api.weather.utils.date_helpers import subtract_months

AROME_DATASET = KDPDataset("harmonie_arome_cy43_p1", "1.0")
_UPDATE_ERRORS = (OSError, ValueError, KeyError, RuntimeError, tarfile.TarError, requests.RequestException)


class HarmonieAromeRepository(WeatherRepositoryBase):
    """Store four daily AROME forecast runs, using one ingestion owner per storage path."""

    def __init__(
            self,
            *,
            storage_path: Path = Path("knmi/arome_kdp"),
            downloads: KDPDownloads | None = None,
            start: datetime | None = None,
            end: datetime | None = None,
            retention_months: int = 36,
            maximum_runtime_seconds: float = 60 * 60 * 3,
    ) -> None:
        """Configure an inclusive cycle-time window, defaulting to the legacy rolling three years."""
        if retention_months <= 0 or maximum_runtime_seconds <= 0:
            raise ValueError("AROME retention and maximum runtime must be positive")
        for bound in (start, end):
            if bound is not None and bound.utcoffset() is None:
                raise ValueError("AROME storage range bounds must be timezone-aware")
        if start is not None and end is not None and start > end:
            raise ValueError("AROME storage start must not be after end")
        self._start = start.astimezone(UTC) if start is not None else None
        self._end = end.astimezone(UTC) if end is not None else None
        self.retention_months = retention_months
        self._downloads = downloads
        self._lock = RLock()
        self._subscriber: KDPNotificationSubscriber | None = None
        super().__init__(
            WeatherRepositoryConfiguration(
                identifier="KNMI Harmonie Arome (KDP)",
                storage_path=storage_path,
                storage_states={"raw", "processed"},
                maximum_runtime_seconds=maximum_runtime_seconds,
                temporal_file_identifier="%Y%m%d%H",
                affiliated_source_and_model=("knmi", "arome"),
            )
        )
        # Validate combinations of fixed bounds and the rolling defaults as well.
        _ = self.storage_time_range

    @property
    def downloads(self) -> KDPDownloads:
        """Initialize KDP access lazily; model construction and queries require no API key."""
        with self._lock:
            if self._downloads is None:
                self._downloads = KDPDownloads(
                    KNMIDataPlatformClient(), storage_root=self.absolute_storage_path / "raw"
                )
            return self._downloads

    @property
    def storage_time_range(self) -> tuple[datetime, datetime]:
        """Return the current inclusive range of forecast issue times."""
        today = datetime.now(UTC).date()
        start = self._start or datetime.combine(subtract_months(today, self.retention_months), time.min, UTC)
        end = self._end or datetime.combine(today, time.max, UTC)
        if start > end:
            raise ValueError("AROME storage start must not be after end")
        return start, end

    @property
    def oldest_date_available(self) -> date:
        """Return the earliest configured forecast cycle date."""
        return self.storage_time_range[0].date()

    @property
    def newest_date_available(self) -> date:
        """Return the latest configured forecast cycle date."""
        return self.storage_time_range[1].date()

    def _in_scope(self, metadata: KDPFile) -> bool:
        cycle = forecast_cycle(metadata.filename)
        start, end = self.storage_time_range
        return cycle is not None and start <= cycle <= end

    def _processed_path(self, cycle: datetime) -> Path:
        return self.absolute_storage_path / f"knmi_arome_{cycle:%Y%m%d%H}.nc"

    def _process_file(self, raw: DownloadedFile) -> bool:
        cycle = forecast_cycle(raw.metadata.filename)
        if cycle is None or not self._in_scope(raw.metadata):
            raise ValueError(f"Cannot process an out-of-scope AROME archive: {raw.metadata.filename}")
        destination = self._processed_path(cycle)
        revision: dict[str, str | int] = {
            "kdp_dataset": AROME_DATASET.name,
            "kdp_version": AROME_DATASET.version,
            "kdp_filename": raw.metadata.filename,
            "kdp_size": raw.metadata.size,
            "kdp_last_modified": raw.metadata.last_modified.astimezone(UTC).isoformat(),
        }
        existing: KDPFile | None = None
        if destination.exists():
            try:
                with xr.open_dataset(destination, engine="netcdf4") as dataset:
                    if not dataset.data_vars or not {"time", "time_of_prediction"} <= set(dataset.dims):
                        raise ValueError("Processed AROME file has no forecast data")
                    if (
                            all(name in dataset.attrs for name in revision)
                            and dataset.attrs["kdp_dataset"] == AROME_DATASET.name
                            and dataset.attrs["kdp_version"] == AROME_DATASET.version
                    ):
                        existing = KDPFile(
                            filename=dataset.attrs["kdp_filename"],
                            size=dataset.attrs["kdp_size"],
                            last_modified=dataset.attrs["kdp_last_modified"],
                        )
            except (OSError, ValueError) as error:
                logger.warning("Rebuilding unreadable AROME output {}: {}", destination, error)
        if existing is not None:
            if existing.last_modified > raw.metadata.last_modified:
                logger.info("Skipping older AROME revision: {}", raw.metadata.filename)
                return False
            if existing.last_modified == raw.metadata.last_modified:
                if existing.filename != raw.metadata.filename:
                    raise ValueError(f"Ambiguous AROME archives for cycle {cycle.isoformat()}")
                if existing.size == raw.metadata.size:
                    return False
        process_archive(raw.path, destination, cycle, revision)
        logger.info("Processed AROME revision {} into {}", raw.metadata.filename, destination)
        return True

    def update(self, *, run_in_testmode: bool = False) -> tuple[RepoUpdateResult, str]:
        """Synchronize the storage window and process every current raw revision, including retryable failures."""
        with self._lock:
            deadline = monotonic() + self.config.maximum_runtime_seconds
            processed = 0

            def timestamp(metadata: KDPFile) -> datetime | None:
                if monotonic() >= deadline:
                    raise TimeoutError("AROME update reached its maximum runtime")
                return forecast_cycle(metadata.filename)

            def process(raw: DownloadedFile) -> None:
                nonlocal processed
                if monotonic() >= deadline:
                    raise TimeoutError("AROME update reached its maximum runtime")
                processed += int(self._process_file(raw))

            try:
                start, end = self.storage_time_range
                if run_in_testmode:
                    count = 0
                    for metadata in self.downloads.client.iter_files(AROME_DATASET):
                        cycle = timestamp(metadata)
                        count += int(cycle is not None and start <= cycle <= end)
                    return RepoUpdateResult.SUCCESS, f"Test mode: {count} eligible AROME archives; storage unchanged."
                downloaded = self.downloads.synchronize(AROME_DATASET, start, end, timestamp, on_file=process)
                cleanup = self.cleanup_storage()
                if cleanup == RepoUpdateResult.FAILURE:
                    return RepoUpdateResult.PARTIAL_SUCCESS, f"Processed {processed} AROME runs, but cleanup failed."
                return (
                    RepoUpdateResult.SUCCESS,
                    f"Downloaded {len(downloaded)} archives; processed {processed} AROME runs.",
                )
            except (KDPQuotaError, TimeoutError) as error:
                logger.warning("AROME update stopped after {} conversions: {}", processed, error)
                return RepoUpdateResult.TIMEOUT, str(error)
            except _UPDATE_ERRORS as error:
                logger.error("AROME update failed after {} conversions: {}", processed, error)
                result = RepoUpdateResult.PARTIAL_SUCCESS if processed else RepoUpdateResult.FAILURE
                return result, str(error)

    def _handle_notification(self, notification: KDPNotification) -> None:
        if notification.dataset != AROME_DATASET:
            raise ValueError("AROME repository received a notification for a different dataset")
        cycle = forecast_cycle(notification.data.filename)
        start, end = self.storage_time_range
        if cycle is None or not start <= cycle <= end:
            logger.info("Ignoring out-of-scope AROME notification: {}", notification.data.filename)
            return
        with self._lock:
            self.downloads.download_notified_file(
                AROME_DATASET, notification.data.filename, on_file=self._process_notification_file
            )
            if self.cleanup_storage() == RepoUpdateResult.FAILURE:
                raise RuntimeError("AROME cleanup failed after processing a notification")

    def _process_notification_file(self, raw: DownloadedFile) -> None:
        self._process_file(raw)

    def run_continuous(self, *, client_id: str, token: str | None = None) -> None:
        """Recover pending local conversions, then ingest and process notifications until stopped.

        No server listing is performed. Use update() separately for backfills or
        outages exceeding the broker's 24-hour replay period. Failures propagate to
        the process supervisor, leaving failed notifications unacknowledged.
        """
        with self._lock:
            if self._subscriber is not None:
                raise RuntimeError("AROME continuous ingestion is already running")
            subscriber = KDPNotificationSubscriber(
                self.downloads,
                [AROME_DATASET],
                client_id=client_id,
                token=token,
                on_notification=self._handle_notification,
            )
            self._subscriber = subscriber
        try:
            with self._lock:
                for raw in self.downloads.available_files(AROME_DATASET):
                    if self._in_scope(raw.metadata):
                        if raw.matches(raw.metadata):
                            self._process_file(raw)
                        else:
                            self.downloads.download_notified_file(
                                AROME_DATASET, raw.metadata.filename, on_file=self._process_notification_file
                            )
            subscriber.run()
        finally:
            with self._lock:
                self._subscriber = None

    def stop_continuous(self) -> None:
        """Request a graceful stop after the current conversion, preserving queued events for replay."""
        subscriber = self._subscriber
        if subscriber is not None:
            subscriber.stop()

    def cleanup_storage(self) -> RepoUpdateResult:
        """Remove only owned processed/raw files outside the configured cycle-time window."""
        with self._lock:
            removed = 0
            try:
                start, end = self.storage_time_range
                for path in self.absolute_storage_path.glob("knmi_arome_*.nc"):
                    match = re.fullmatch(r"knmi_arome_(\d{10})\.nc", path.name)
                    if match is None:
                        logger.warning("Ignoring unrecognized AROME storage file: {}", path)
                        continue
                    cycle = datetime.strptime(match[1], "%Y%m%d%H").replace(tzinfo=UTC)
                    if not start <= cycle <= end:
                        path.unlink()
                        removed += 1
                if self._downloads is not None or (self.absolute_storage_path / "raw").exists():
                    removed += self.downloads.prune(AROME_DATASET, self._in_scope)
            except (OSError, ValueError) as error:
                logger.error("AROME cleanup failed: {}", error)
                return RepoUpdateResult.FAILURE
            return RepoUpdateResult.PARTIAL_SUCCESS if removed else RepoUpdateResult.SUCCESS

    def retrieve_data(
            self, from_date: date, to_date: date, locations: list[tuple[float, float]], factors: list[str]
    ) -> tuple[xr.Dataset | None, RepoDataFetchResult]:
        """Read paired nearest locations, retaining separate overlapping forecast runs."""
        if from_date > to_date or not locations:
            raise ValueError("AROME queries require an ordered date range and at least one location")
        datasets: list[xr.Dataset] = []
        start = datetime.combine(from_date, time.min)
        end = datetime.combine(to_date, time.max)
        try:
            scope_start, scope_end = self.storage_time_range
            for path in sorted(self.absolute_storage_path.glob("knmi_arome_*.nc")):
                match = re.fullmatch(r"knmi_arome_(\d{10})\.nc", path.name)
                if match is None:
                    continue
                cycle = datetime.strptime(match[1], "%Y%m%d%H").replace(tzinfo=UTC)
                if (
                        not scope_start <= cycle <= scope_end
                        or not from_date - timedelta(days=FORECAST_HORIZON_DAYS) <= cycle.date() <= to_date
                ):
                    continue
                with xr.open_dataset(path, engine="netcdf4") as dataset:
                    names = [
                        name
                        for name in dataset.data_vars
                        if not factors
                           or name in factors
                           or any(
                            str(name).endswith(factor if factor.startswith("_") else f"_{factor}") for factor in factors
                        )
                    ]
                    if not names:
                        continue
                    selected = (
                        dataset[names]
                        .sel(
                            latitude=xr.DataArray([lat for lat, _ in locations], dims="location"),
                            longitude=xr.DataArray([lon for _, lon in locations], dims="location"),
                            method="nearest",
                        )
                        .sel(time=slice(start, end))
                    )
                    if selected.sizes["time"]:
                        datasets.append(selected.load())
            if not datasets:
                return None, RepoDataFetchResult.NO_DATA_AVAILABLE
            combined = xr.concat(
                datasets,
                dim="time_of_prediction",
                join="outer",
                data_vars="all",
                coords="minimal",
                compat="no_conflicts",
                combine_attrs="drop_conflicts",
            ).sortby(["time_of_prediction", "time"])
            return combined, RepoDataFetchResult.SUCCESS
        except (OSError, ValueError, KeyError, IndexError, RuntimeError) as error:
            logger.error("AROME data retrieval failed: {}", error)
            return None, RepoDataFetchResult.FAILURE
