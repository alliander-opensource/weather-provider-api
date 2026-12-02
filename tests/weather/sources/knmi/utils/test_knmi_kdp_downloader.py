# SPDX-FileCopyrightText: 2021-2026 Alliander N.V.
#
# SPDX-License-Identifier: MPL-2.0

from pathlib import Path

import pytest
from weather_provider_api.weather.sources.__old_knmi_sources.knmi.client import (
    knmi_data_platform_downloader,
)
from weather_provider_api.weather.sources.__old_knmi_sources.knmi.client.knmi_data_platform_downloader import (
    KNMIDataPlatFormDownloadClient,
)


def test_initialization_requires_access_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KNMI_DATA_PLATFORM_KEY", raising=False)

    with pytest.raises(ValueError, match="missing an access key"):
        KNMIDataPlatFormDownloadClient()


def test_initialization_uses_environment_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    download_folder = tmp_path / "from-env"
    monkeypatch.setenv("KNMI_DATA_PLATFORM_URL", "https://knmi.example")
    monkeypatch.setenv("KNMI_DATA_PLATFORM_KEY", "environment-key")
    monkeypatch.setenv("KNMI_DATA_PLATFORM_DOWNLOAD_FOLDER", str(download_folder))

    downloader = KNMIDataPlatFormDownloadClient()

    assert downloader.data_platform_url == "https://knmi.example"
    assert downloader.data_platform_key == "environment-key"
    assert downloader.download_folder == download_folder
    assert download_folder.is_dir()


def test_initialization_uses_default_url_and_download_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("KNMI_DATA_PLATFORM_KEY", "environment-key")
    monkeypatch.delenv("KNMI_DATA_PLATFORM_URL", raising=False)
    monkeypatch.delenv("KNMI_DATA_PLATFORM_DOWNLOAD_FOLDER", raising=False)
    monkeypatch.setattr(knmi_data_platform_downloader.tempfile, "gettempdir", lambda: str(tmp_path))

    downloader = KNMIDataPlatFormDownloadClient()

    assert downloader.data_platform_url == "https://api.dataplatform.knmi.nl/open-data"
    assert downloader.download_folder == tmp_path / "knmi_data_platform_downloads"
    assert downloader.download_folder.is_dir()


def test_file_access_url_uses_configured_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("KNMI_DATA_PLATFORM_URL", "https://knmi.example")
    monkeypatch.setenv("KNMI_DATA_PLATFORM_KEY", "environment-key")
    monkeypatch.setenv("KNMI_DATA_PLATFORM_DOWNLOAD_FOLDER", str(tmp_path))

    downloader = KNMIDataPlatFormDownloadClient()

    assert downloader.get_dataplatform_access_url("dataset", "1.0") == (
        "https://knmi.example/v1/datasets/dataset/versions/1.0/files"
    )
