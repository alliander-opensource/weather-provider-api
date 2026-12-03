# SPDX-FileCopyrightText: 2021-2026 Alliander N.V.
#
# SPDX-License-Identifier: MPL-2.0

"""Utilities for handling KNMI datasets."""

import locale
import re
from datetime import UTC, datetime
from io import StringIO
from typing import SupportsInt, cast

import pandas as pd
import requests  # type: ignore
import xarray as xr
from geopy.distance import great_circle  # type: ignore
from loguru import logger
from weather_provider_api.weather.sources.__old_knmi_sources.knmi.stations import (
    stations_actual,
    stations_actual_reversed,
)
from weather_provider_api.weather.utils.geo_position import GeoPosition


def find_closest_stn_list(
    stn_stations: pd.DataFrame, coords: list[GeoPosition]
) -> tuple[list[int], list[int], list[int]]:
    """Find the closest stations to the locations in the given list of GeoPositions.

    Args:
            stn_stations:   A Pandas Dataframe containing all the station data for the KNMI stations
            coords:         A list of GeoPositions with locations to find the nearest stations to.

    Returns:
            A list of coordinates for found stations
            A list of found stations in the same order
            A list of index numbers for the found in the same order
    """
    _stn_stations = stn_stations.copy(deep=True)

    # get list of relevant STNs, choose closest STN
    coords_stn = [_find_closest_stn_single(_stn_stations, coord) for coord in coords]
    stns = list(set(coords_stn))
    coords_stn_ind = [int(stns.index(x)) for x in coords_stn]
    return coords_stn, stns, coords_stn_ind


def _find_closest_stn_single(stn_stations: pd.DataFrame, coord: GeoPosition) -> int:
    """Find the closest station to a single GeoPosition.

    Args:
        stn_stations:   A Pandas Dataframe containing all the station data for the KNMI stations
        coord:          A GeoPosition to find the nearest station for
    Returns:
        A station number indicating its index in the supplied dataframe.
    """
    stn_stations["distance"] = stn_stations.apply(
        lambda x: great_circle((x["lat"], x["lon"]), coord.as_wgs84).km,
        axis=1,  # type: ignore
    )

    # Find the stn with the lowest distance to the location
    min_ind: int | str = stn_stations["distance"].idxmin()
    # Return the found stn
    stn_value = stn_stations.loc[min_ind, "STN"]
    return int(cast(SupportsInt, stn_value))


def download_actuele_waarnemingen_weather() -> xr.Dataset | None:
    """A function that downloads the current weather data from the KNMI site for the Actuele Waarnemingen model.

    And then returns it as a Xarray Dataset.
    """
    raw_ds = None

    try:
        knmi_site_response = requests.get("https://www.knmi.nl/nederland-nu/weer/waarnemingen", timeout=10)

        if knmi_site_response.ok:
            # Use pandas.read_html to extract all tables from the HTML
            tables = pd.read_html(StringIO(knmi_site_response.text))
            # Find the table that contains the expected columns (e.g., 'Station')
            knmi_site_df = None
            for table in tables:
                if "Station" in table.columns:
                    knmi_site_df = table
                    break
            if knmi_site_df is None:
                logger.error("No table with 'Station' column found in KNMI Waarnemingen page.")
                raise IndexError("No table with 'Station' column found in KNMI Waarnemingen page.")

            column_translations = {
                "Station": "station",
                "Weer": "weather_description",
                "Temp (°C)": "temperature",
                "Chill (°C)": "wind_chill",
                "RV (%)": "relative_humidity",
                "Wind (bft)": "wind_direction",
                "Wind (m/s)": "wind_speed",
                "Wind (km/uur)": "wind_speed_kmu",
                "Zicht (m)": "visibility",
                "Druk (hPa)": "air_pressure",
            }

            # Rename to the conventional naming system used for the Weather Provider API
            for dictionary_item in knmi_site_df.columns.copy(deep=True):
                if dictionary_item in column_translations:
                    knmi_site_df = knmi_site_df.rename(columns={dictionary_item: column_translations[dictionary_item]})
                else:
                    knmi_site_df = knmi_site_df.drop(dictionary_item, axis="columns")

            current_observation_moment = _retrieve_observation_moment(knmi_site_response.text)
            knmi_site_df["time"] = current_observation_moment
            knmi_site_df["time"] = (
                pd.to_datetime(knmi_site_df["time"], utc=True)
                .dt.tz_convert("UTC")
                .dt.tz_localize(None)
                .astype("datetime64[ns]")
            )
            if "wind_direction" in knmi_site_df:
                knmi_site_df["wind_direction"] = knmi_site_df["wind_direction"].str.strip("\n")

            knmi_site_df["STN"] = knmi_site_df["station"].apply(
                lambda x: stations_actual_reversed[x.upper()])  # type: ignore

            stations_actual_indexed = stations_actual.set_index("STN")

            knmi_site_df["lat"] = knmi_site_df["STN"].apply(
                lambda x: stations_actual_indexed.loc[x, "lat"])  # type: ignore
            knmi_site_df["lon"] = knmi_site_df["STN"].apply(
                lambda x: stations_actual_indexed.loc[x, "lon"])  # type: ignore
            knmi_site_df = knmi_site_df.drop("station", axis="columns")

            # Rebuild the index
            knmi_site_df = knmi_site_df.set_index(["time", "STN"])

            # The following fields get removed because they aren't currently used in this API
            if "weather_description" in knmi_site_df:
                knmi_site_df = knmi_site_df.drop("weather_description", axis="columns")
            if "wind_chill" in knmi_site_df:
                knmi_site_df = knmi_site_df.drop("wind_chill", axis="columns")

            # Generate a Xarray DataSet
            raw_ds = knmi_site_df.to_xarray()
        else:
            logger.error(
                f"Failed to retrieve KNMI Waarnemingen data. Received status code {knmi_site_response.status_code} "
                f"when trying to access the site."
            )

    except (requests.exceptions.RequestException, IndexError) as expected_error:
        logger.exception(expected_error.__str__())
        raise expected_error
    except Exception as e:
        logger.exception(f"Unexpected error in download_actuele_waarnemingen_weather: {e}")
        raise e

    logger.info("Successfully retrieved KNMI Waarnemingen data.")
    return raw_ds


def _retrieve_observation_moment(html_body: str) -> datetime:
    """A function that extracts the observation date from the supplied html body of the Actuele Waarnemingen site.

    Args:
        html_body:  The text from the body downloaded from the Actuele Waarnemingen Site.

    Returns:
        Either the matching datetime if it can be extracted, or the current datetime if it cannot.
    """
    re_match = re.search(
        r"Waarnemingen\s(\d+\s\w+\s\d{4}\s\d{2}:\d{2})\suur",
        html_body,
    )
    if re_match:
        dt_str = re_match.group(1)
        try:
            current_locale = locale.getlocale(locale.LC_TIME)
            locale.setlocale(locale.LC_TIME, "dutch")
            dt = datetime.strptime(dt_str, "%d %B %Y %H:%M")
            locale.setlocale(locale.LC_TIME, current_locale)
            return dt
        except locale.Error:
            logger.warning(
                "No locale could be determined for KNMI Waarnemingen datetime transformation. "
                "Using local datetime instead."
            )
            return datetime.now(tz=UTC)
        except (ValueError, AttributeError, TypeError) as e:
            logger.error(f"Error parsing KNMI Waarnemingen datetime: {e}. Using local datetime instead.")
            return datetime.now(tz=UTC)
    else:
        logger.warning("No date match found in KNMI Waarnemingen HTML. Using local datetime instead.")
        current_locale = locale.getlocale(locale.LC_TIME)
        locale.setlocale(locale.LC_TIME, "dutch")
        dt = datetime.now()
        locale.setlocale(locale.LC_TIME, current_locale)
        return dt
