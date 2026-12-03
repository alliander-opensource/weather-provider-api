# SPDX-FileCopyrightText: 2021-2026 Alliander N.V.
#
# SPDX-License-Identifier: MPL-2.0

"""Shared synchronization and targeted download workflows for future sources and models."""

import tempfile
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from threading import RLock

from pydantic import BaseModel, ConfigDict, TypeAdapter
from weather_provider_api.weather.sources.knmi.client.kdp import (
    KDPDataset,
    KDPDownloadInformation,
    KDPFile,
    KNMIDataPlatformClient,
)


class DownloadedFile(BaseModel):
    """A successfully stored raw file and the server revision it represents."""

    model_config = ConfigDict(frozen=True)

    metadata: KDPFile
    path: Path

    def matches(self, remote: KDPFile) -> bool:
        """Check both revision metadata and the continued existence of the local bytes."""
        return (
                self.metadata.filename == remote.filename
                and self.metadata.size == remote.size
                and self.metadata.last_modified == remote.last_modified
                and self.path.is_file()
                and self.path.stat().st_size == remote.size
        )


_inventory_adapter = TypeAdapter(list[DownloadedFile])


class KDPDownloads:
    """Serialize both workflows and persist progress after each successful download.

    Share one instance between models and notification subscribers. Storage must have
    a single process owner; the lock coordinates threads, not multiple API workers.
    """

    def __init__(self, client: KNMIDataPlatformClient, storage_root: Path | None = None) -> None:
        """Use explicit durable storage or the client's configured download folder."""
        self.client = client
        self.storage_root = storage_root if storage_root is not None else client.download_folder
        self._lock = RLock()

    def _directory(self, dataset: KDPDataset) -> Path:
        return self.storage_root / dataset.name / dataset.version

    def available_files(self, dataset: KDPDataset) -> list[DownloadedFile]:
        """Load persisted metadata, raising if the inventory is unreadable or invalid."""
        with self._lock:
            inventory_path = self._directory(dataset) / ".kdp-inventory.json"
            if not inventory_path.exists():
                return []
            files = _inventory_adapter.validate_json(inventory_path.read_bytes())
            if len({file.metadata.filename for file in files}) != len(files):
                raise ValueError("KDP inventory contains duplicate filenames")
            return files

    def _store_inventory(self, dataset: KDPDataset, files: dict[str, DownloadedFile]) -> None:
        directory = self._directory(dataset)
        directory.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".json.part", delete=False) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(_inventory_adapter.dump_json(list(files.values())))
            temporary_path.replace(directory / ".kdp-inventory.json")
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _download(
            self,
            dataset: KDPDataset,
            filename: str,
            information: KDPDownloadInformation,
            files: dict[str, DownloadedFile],
    ) -> DownloadedFile:
        path = self.client.download(information, self._directory(dataset) / filename)
        result = DownloadedFile(metadata=information.file_metadata(filename), path=path.resolve())
        files[filename] = result
        self._store_inventory(dataset, files)
        return result

    def synchronize(
            self,
            dataset: KDPDataset,
            start: datetime,
            end: datetime,
            timestamp_for_file: Callable[[KDPFile], datetime | None],
            available_files: Iterable[DownloadedFile] | None = None,
            *,
            on_file: Callable[[DownloadedFile], None] | None = None,
    ) -> list[DownloadedFile]:
        """Download missing or changed files in the inclusive weather-data time range.

        The model supplies a timezone-aware data timestamp, or None to exclude a
        filename. Server creation dates cannot safely limit weather-data time ranges,
        so every listing page is inspected. If supplied, available_files replaces the
        persisted inventory and must describe raw KDP bytes, not processed outputs.
        Only newly downloaded files are returned. Failures raise, while completed
        downloads remain in the inventory for a later retry.

        on_file runs under the download lock for every selected local revision,
        including unchanged files, so processing failures can be retried safely.
        """
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("KDP synchronization requires timezone-aware range bounds")
        if start > end:
            raise ValueError("KDP synchronization start must not be after end")
        with self._lock:
            existing = self.available_files(dataset) if available_files is None else list(available_files)
            files = {file.metadata.filename: file for file in existing}
            if len(files) != len(existing):
                raise ValueError("KDP inventory contains duplicate filenames")
            downloaded: list[DownloadedFile] = []
            for remote in self.client.iter_files(dataset):
                timestamp = timestamp_for_file(remote)
                if timestamp is None:
                    continue
                if timestamp.utcoffset() is None:
                    raise ValueError(f"Timestamp extractor returned a naive datetime for {remote.filename}")
                if not start <= timestamp <= end:
                    continue
                local = files.get(remote.filename)
                if local is not None and local.matches(remote):
                    if on_file is not None:
                        on_file(local)
                    continue
                information = self.client.download_information(dataset, remote.filename)
                # The file may have been replaced since its listing was retrieved.
                if local is not None and local.matches(information.file_metadata(remote.filename)):
                    if on_file is not None:
                        on_file(local)
                    continue
                result = self._download(dataset, remote.filename, information, files)
                downloaded.append(result)
                if on_file is not None:
                    on_file(result)
            self._store_inventory(dataset, files)
            return downloaded

    def download_notified_file(
            self,
            dataset: KDPDataset,
            filename: str,
            *,
            on_file: Callable[[DownloadedFile], None] | None = None,
    ) -> DownloadedFile | None:
        """Fetch the latest notified revision directly, skipping duplicate or stale events.

        Notifications contain no size/revision metadata. Retrieve it from KDP rather
        than trusting the event URL or inferring that an existing filename is current.
        Return None only when matching local bytes already exist.
        on_file also runs for duplicate notifications, allowing failed processing
        to recover without downloading the raw revision again.
        """
        with self._lock:
            files = {file.metadata.filename: file for file in self.available_files(dataset)}
            information = self.client.download_information(dataset, filename)
            local = files.get(filename)
            if local is not None and local.matches(information.file_metadata(filename)):
                if on_file is not None:
                    on_file(local)
                return None
            result = self._download(dataset, filename, information, files)
            if on_file is not None:
                on_file(result)
            return result

    def prune(self, dataset: KDPDataset, keep_file: Callable[[KDPFile], bool]) -> int:
        """Remove out-of-scope raw files and inventory entries owned by this storage root."""
        with self._lock:
            existing = self.available_files(dataset)
            removed = [file for file in existing if not keep_file(file.metadata)]
            directory = self._directory(dataset).resolve()
            for file in removed:
                if file.path.resolve().parent != directory or file.path.name != file.metadata.filename:
                    raise ValueError(f"Refusing to prune a raw file outside its dataset storage: {file.path}")
            for file in removed:
                file.path.unlink(missing_ok=True)
            if removed:
                remaining = {file.metadata.filename: file for file in existing if file not in removed}
                self._store_inventory(dataset, remaining)
            return len(removed)
