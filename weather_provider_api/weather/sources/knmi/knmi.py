# SPDX-FileCopyrightText: 2021-2026 Alliander N.V.
#
# SPDX-License-Identifier: MPL-2.0

"""New KNMI source for explicitly opting into the KDP-backed models."""

from weather_provider_api.weather.base_models.source import WeatherSourceBase
from weather_provider_api.weather.sources.knmi.models.arome import HarmonieAromeModel, HarmonieAromeRepository


class KNMI(WeatherSourceBase):
    """Contain the new AROME model without replacing the controller's legacy KNMI source."""

    def __init__(self, *, arome_repository: HarmonieAromeRepository | None = None) -> None:
        """Allow ingestion and query code to share an explicitly configured repository."""
        super().__init__(
            source_id="knmi",
            name="Koninklijk Nederlands Meteorologisch Instituut (KNMI)",
            url="https://knmi.nl/",
            model_instances=[HarmonieAromeModel(arome_repository)],
        )
