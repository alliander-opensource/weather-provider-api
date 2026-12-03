# SPDX-FileCopyrightText: 2021-2026 Alliander N.V.
#
# SPDX-License-Identifier: MPL-2.0

"""Isolated KDP-backed AROME model; the active legacy source is not changed."""

from datetime import UTC, datetime, time, timedelta

import xarray as xr
from loguru import logger
from weather_provider_api.weather.base_models.model import WeatherModelBase
from weather_provider_api.weather.base_models.repository import RepoDataFetchResult
from weather_provider_api.weather.sources.knmi.models.arome.processing import (
    AROME_FACTORS,
    FORECAST_HORIZON_DAYS,
    FORECAST_HORIZON_HOURS,
)
from weather_provider_api.weather.sources.knmi.models.arome.repository import AROME_DATASET, HarmonieAromeRepository
from weather_provider_api.weather.units import OutputUnit
from weather_provider_api.weather.utils.date_helpers import datetime_to_numpy_datetime64, validate_begin_and_end
from weather_provider_api.weather.utils.geo_position import GeoPosition


class HarmonieAromeModel(WeatherModelBase):
    """Expose hourly, 60-hour AROME forecasts from the model's processed repository."""

    def __init__(self, repository: HarmonieAromeRepository | None = None) -> None:
        """Construct a query-only model without starting downloads or MQTT."""
        super().__init__()
        self.id = "arome"
        self.name = AROME_DATASET.name
        self.version = AROME_DATASET.version
        self.dataset_name = AROME_DATASET.name
        self.dataset_version = AROME_DATASET.version
        self.url = "https://dataplatform.knmi.nl/dataset/harmonie-arome-cy43-p1-1-0"
        self.predictive = True
        self.time_step_size_minutes = 60
        self.num_time_steps = FORECAST_HORIZON_HOURS
        self.async_model = False
        self.repository = repository if repository is not None else HarmonieAromeRepository()
        self.to_si = {factor: {"name": factor, "convert": self.no_conversion} for factor in AROME_FACTORS.values()}
        self.to_human = {
            factor: {
                "name": factor,
                "convert": self.kelvin_to_celsius if factor == "temperature" else self.no_conversion,
            }
            for factor in AROME_FACTORS.values()
        }

    def _request_weather_factors(self, factors: list[str] | None = None) -> list[str]:
        """Translate legacy GRIB codes or canonical names, keeping qualified level names intact."""
        if not factors:
            return list(dict.fromkeys(AROME_FACTORS.values()))
        requested: list[str] = []
        canonical = set(AROME_FACTORS.values())
        for factor in factors:
            name = AROME_FACTORS.get(factor, factor.lower())
            if name in canonical or any(
                    name.endswith(value if value.startswith("_") else f"_{value}") for value in canonical
            ):
                if name not in requested:
                    requested.append(name)
            else:
                logger.warning("Ignoring unknown AROME weather factor: {}", factor)
        if not requested:
            raise ValueError("No supported AROME weather factors were requested")
        return requested

    def get_weather(
            self,
            coords: list[GeoPosition],
            begin: datetime | None = None,
            end: datetime | None = None,
            weather_factors: list[str] | None = None,
    ) -> xr.Dataset:
        """Query valid forecast times, including forecasts issued up to three calendar days earlier."""
        today = datetime.now(UTC).date()
        begin = begin or datetime.combine(today, time.min, UTC)
        end = end or datetime.combine(today + timedelta(days=1), time.max, UTC)
        begin, end = validate_begin_and_end(
            begin,
            end,
            self.repository.oldest_date_available,
            self.repository.newest_date_available + timedelta(days=FORECAST_HORIZON_DAYS),
        )
        factors = self._request_weather_factors(weather_factors) if weather_factors else []
        dataset, result = self.repository.retrieve_data(
            begin.date(), end.date(), [coord.as_wgs84 for coord in coords], factors
        )
        if result == RepoDataFetchResult.FAILURE:
            raise RuntimeError("AROME repository failed to retrieve weather data; see repository logs")
        if result == RepoDataFetchResult.NO_DATA_AVAILABLE or dataset is None:
            logger.info("No AROME forecasts available from {} to {}", begin, end)
            return xr.Dataset()
        return dataset.sel(time=slice(datetime_to_numpy_datetime64(begin), datetime_to_numpy_datetime64(end)))

    def is_async(self) -> bool:
        """Return False; queries read local processed storage."""
        return False

    def convert_names_and_units(self, weather_data: xr.Dataset, unit: OutputUnit) -> xr.Dataset:
        """Keep legacy level-qualified names and convert temperature fields for human output."""
        if unit not in {OutputUnit.original, OutputUnit.si, OutputUnit.human}:
            raise TypeError("Invalid OutputUnit")
        if unit != OutputUnit.human:
            return weather_data
        result = weather_data.copy()
        for name in result.data_vars:
            if name == "temperature" or str(name).endswith("_temperature"):
                result[name] = self.kelvin_to_celsius(result[name])
                result[name].attrs["units"] = "degC"
        return result
