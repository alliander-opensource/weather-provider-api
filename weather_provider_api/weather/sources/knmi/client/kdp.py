# SPDX-FileCopyrightText: 2021-2026 Alliander N.V.
#
# SPDX-License-Identifier: MPL-2.0

"""Typed, paginated KDP access using the existing client's configuration and quota handling."""

import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import requests
from loguru import logger
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from weather_provider_api.weather.sources.__old_knmi_sources.knmi.client.knmi_data_platform_downloader import (
    KNMIDataPlatFormDownloadClient,
)


def validate_component(value: str) -> str:
    """Reject path components and MQTT wildcards in dataset identifiers and filenames."""
    if value in {".", ".."} or re.fullmatch(r"[A-Za-z0-9_.-]+", value) is None:
        raise ValueError(f"Invalid KDP path component: {value!r}")
    return value


def validate_filename(value: str) -> str:
    """Validate a raw filename without allowing it to overwrite the inventory."""
    if value == ".kdp-inventory.json":
        raise ValueError("KDP filename conflicts with the download inventory")
    return validate_component(value)


@dataclass(frozen=True)
class KDPDataset:
    """Identify one KDP dataset version, independently of a weather source or model."""

    name: str
    version: str

    def __post_init__(self) -> None:
        """Validate identifiers before using them in paths or subscriptions."""
        validate_component(self.name)
        validate_component(self.version)

    @property
    def notification_topic(self) -> str:
        """Return the subscription covering file creation and update events."""
        return f"dataplatform/file/v1/{self.name}/{self.version}/#"


class KDPFile(BaseModel):
    """Server metadata needed to detect changes, including same-size replacements."""

    model_config = ConfigDict(frozen=True, populate_by_name=True)

    filename: str
    size: int = Field(ge=0)
    last_modified: AwareDatetime = Field(alias="lastModified")
    created: AwareDatetime | None = None

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, value: str) -> str:
        """Validate the local storage filename."""
        return validate_filename(value)


class _FilePage(BaseModel):
    files: list[KDPFile]
    next_page_token: str | None = Field(default=None, alias="nextPageToken")
    is_truncated: bool = Field(default=False, alias="isTruncated")


class KDPDownloadInformation(BaseModel):
    """Metadata and temporary URL obtained for one specific file."""

    size: int = Field(ge=0)
    last_modified: AwareDatetime = Field(alias="lastModified")
    url: str = Field(min_length=1, alias="temporaryDownloadUrl")

    def file_metadata(self, filename: str) -> KDPFile:
        """Build comparable metadata without requiring a dataset listing."""
        return KDPFile(filename=filename, size=self.size, last_modified=self.last_modified)


class KDPQuotaError(RuntimeError):
    """Report when KDP access must wait until the quota timeout expires."""

    def __init__(self, retry_at: datetime) -> None:
        """Expose the retry deadline to schedulers and notification workers."""
        self.retry_at = retry_at
        super().__init__(f"KDP quota timeout until {retry_at.isoformat()}")


class KNMIDataPlatformClient(KNMIDataPlatFormDownloadClient):
    """Reusable KDP transport preserving legacy configuration without changing legacy consumers."""

    @property
    def request_headers(self) -> dict[str, str | bytes]:
        """Authenticate API calls, but never requests to temporary download URLs."""
        return {"Authorization": self.data_platform_key}

    def _check_quota(self) -> None:
        if self.on_quota_timeout:
            raise KDPQuotaError(self.data_platform_quota_timeout)

    def _check_response(self, response: requests.Response) -> None:
        if response.status_code != 200:
            self._process_irregular_response(response)
            self._check_quota()
            response.raise_for_status()

    def _get_json(self, url: str, params: dict[str, str | int] | None = None) -> object:
        self._check_quota()
        with requests.get(url, params=params, headers=self.request_headers, timeout=10) as response:
            self._check_response(response)
            if message := response.headers.get("X-KNMI-Deprecation"):
                logger.warning("KDP deprecation: {}", message)
            return response.json()

    def iter_files(self, dataset: KDPDataset) -> Iterator[KDPFile]:
        """List every page without the legacy 2,000-file cap or data-time assumptions."""
        params: dict[str, str | int] = {"maxKeys": 1000, "orderBy": "filename", "sorting": "asc"}
        tokens: set[str] = set()
        while True:
            page = _FilePage.model_validate(
                self._get_json(self.get_dataplatform_access_url(dataset.name, dataset.version), params)
            )
            yield from page.files
            token = page.next_page_token
            if not token:
                if page.is_truncated:
                    raise ValueError("KDP returned a truncated file list without a nextPageToken")
                return
            if token in tokens:
                raise ValueError("KDP returned a repeated pagination token")
            tokens.add(token)
            params["nextPageToken"] = token

    def download_information(self, dataset: KDPDataset, filename: str) -> KDPDownloadInformation:
        """Target one filename directly; notification downloads never list the dataset."""
        validate_filename(filename)
        url = self.get_dataplatform_access_url(dataset.name, dataset.version) + f"/{quote(filename, safe='')}/url"
        return KDPDownloadInformation.model_validate(self._get_json(url))

    def download(self, information: KDPDownloadInformation, destination: Path) -> Path:
        """Stream and validate bytes before atomically replacing a destination, regardless of its size."""
        self._check_quota()
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with requests.get(information.url, stream=True, timeout=60) as response:
                self._check_response(response)
                with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".part", delete=False) as temporary:
                    temporary_path = Path(temporary.name)
                    transferred = 0
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        temporary.write(chunk)
                        transferred += len(chunk)
                if transferred != information.size:
                    raise EOFError(
                        f"KDP download size mismatch for {destination.name}: "
                        f"expected {information.size}, received {transferred}"
                    )
                temporary_path.replace(destination)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        return destination
