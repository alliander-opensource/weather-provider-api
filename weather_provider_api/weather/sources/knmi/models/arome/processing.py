# SPDX-FileCopyrightText: 2021-2026 Alliander N.V.
#
# SPDX-License-Identifier: MPL-2.0

"""AROME archive conversion preserving forecast runs, levels and legacy factor names."""

import json
import re
import shutil
import tarfile
import tempfile
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from math import ceil
from pathlib import Path
from typing import Any

import cfgrib  # type: ignore[import-untyped]
import numpy as np
import pandas as pd
import xarray as xr
from loguru import logger
from netCDF4 import Dataset as NetCDFDataset  # type: ignore[import-untyped]
from pydantic import TypeAdapter
from weather_provider_api.weather.utils.file_helpers import get_var_map_file_location

FORECAST_HORIZON_HOURS = 60
FORECAST_HORIZON_DAYS = ceil(FORECAST_HORIZON_HOURS / 24)
_SPATIAL_CHUNK_SIZE = 256
_VARIABLE_CHUNK_CACHE_BYTES = 2 * 1024 * 1024
_FIELD_DIMENSIONS = ("time_of_prediction", "time", "latitude", "longitude")

with get_var_map_file_location("arome_var_map.json").open(encoding="utf-8") as _mapping_file:
    AROME_FACTORS = TypeAdapter(dict[str, str]).validate_python(json.load(_mapping_file))


def forecast_cycle(filename: str) -> datetime | None:
    """Extract a UTC forecast cycle from an AROME tar filename, excluding non-six-hour cycles."""
    if not filename.endswith((".tar", ".tar.gz")):
        return None
    matches = re.findall(r"(?<!\d)(\d{10})(?!\d)", filename)
    if len(matches) != 1:
        raise ValueError(f"AROME archive must contain exactly one YYYYMMDDHH cycle: {filename}")
    cycle = datetime.strptime(matches[0], "%Y%m%d%H").replace(tzinfo=UTC)
    return cycle if cycle.hour in {0, 6, 12, 18} else None


def _message_dataset(message: Mapping[str, Any], cycle: datetime, unmapped_parameters: Counter[str]) -> xr.Dataset:
    """Decode a regular grid using actual scanning coordinates and forecast lead metadata."""
    parameter_name = str(message["parameterName"])
    factor_code = str(message.get("indicatorOfParameter", parameter_name))
    factor = AROME_FACTORS.get(factor_code, AROME_FACTORS.get(parameter_name))
    if factor is None:
        unmapped_parameters[factor_code] += 1
        factor = f"unknown_code_{factor_code}"
    if factor.startswith("_"):
        factor = f"{message['stepType']}{factor}"
    level_type = str(message["typeOfLevel"])
    level = str(message["level"])
    if level == "0" and level_type in {"heightAboveGround", "surface"}:
        name = f"surface_{factor}"
    else:
        legacy_level = "_".join(re.findall("[A-Z][^A-Z]*", level_type)).lower() or level_type
        name = f"{level}m_{legacy_level}_{factor}"

    if int(message["stepUnits"]) != 1:
        raise ValueError("AROME forecast lead time must be expressed in hours")
    lead = float(message["endStep"])
    if not 0 <= lead <= FORECAST_HORIZON_HOURS:
        raise ValueError(f"AROME forecast lead is outside the supported {FORECAST_HORIZON_HOURS} hours: {lead}")
    reference = datetime.strptime(f"{int(message['dataDate']):08d}{int(message['dataTime']):04d}", "%Y%m%d%H%M")
    if reference.replace(tzinfo=UTC) != cycle:
        raise ValueError("AROME GRIB reference time does not match its archive cycle")
    valid_time = cycle + timedelta(hours=lead)
    coordinates = xr.Coordinates.from_pandas_multiindex(
        pd.MultiIndex.from_arrays([message["latitudes"], message["longitudes"]], names=["latitude", "longitude"]),
        "point",
    )
    data = xr.DataArray(np.asarray(message["values"]), dims="point", coords=coordinates).unstack("point")
    data.attrs["units"] = str(message["units"])
    data = data.expand_dims(
        time_of_prediction=[np.datetime64(cycle.replace(tzinfo=None))],
        time=[np.datetime64(valid_time.replace(tzinfo=None))],
    )
    return data.to_dataset(name=name)


def _convert_grib(grib_path: Path, output: Path, cycle: datetime, unmapped_parameters: Counter[str]) -> None:
    first = True
    names: set[str] = set()
    for _, message in cfgrib.FileStream(str(grib_path)).items():
        if message["gridType"] != "regular_ll":
            raise ValueError(f"Unsupported AROME GRIB grid: {message['gridType']}")
        dataset = _message_dataset(message, cycle, unmapped_parameters)
        name = str(next(iter(dataset.data_vars)))
        if name in names:
            raise ValueError(f"Duplicate AROME GRIB field in {grib_path.name}: {name}")
        names.add(name)
        dataset.to_netcdf(output, engine="netcdf4", format="NETCDF4", mode="w" if first else "a")
        first = False
    if first:
        raise ValueError(f"AROME GRIB file contains no fields: {grib_path.name}")


def _compress_hourly_files(files: list[Path], destination: Path, provenance: dict[str, str | int]) -> None:
    """Stream one hourly field at a time with bounded, output-local HDF5 chunk caches."""
    hours: list[tuple[int, Path]] = []
    coordinates: dict[str, np.ndarray] = {}
    coordinate_attributes: dict[str, dict[str, Any]] = {}
    for path in files:
        with xr.open_dataset(path, engine="netcdf4") as dataset:
            if dataset.sizes.get("time") != 1 or dataset.sizes.get("time_of_prediction") != 1:
                raise ValueError(f"Expected a single forecast hour in {path.name}")
            current = {
                name: np.asarray(dataset[name].values) for name in ("time_of_prediction", "latitude", "longitude")
            }
            if not coordinates:
                coordinates = current
                coordinate_attributes = {name: dict(dataset[name].attrs) for name in current}
            elif any(not np.array_equal(coordinates[name], value) for name, value in current.items()):
                raise ValueError(f"AROME forecast reference or spatial grid differs in {path.name}")
            hour = int(dataset["time"].values.astype("datetime64[s]").astype(np.int64)[0])
            hours.append((hour, path))
    hours.sort()
    if len({hour for hour, _ in hours}) != len(hours):
        raise ValueError("AROME archive contains duplicate forecast hours")

    with NetCDFDataset(destination, "w", format="NETCDF4") as output:
        output.createDimension("time", len(hours))
        for name, values in coordinates.items():
            output.createDimension(name, len(values))
        for name in ("time", "time_of_prediction"):
            variable = output.createVariable(name, "i8", (name,))
            variable.setncatts({"units": "seconds since 1970-01-01", "calendar": "proleptic_gregorian"})
            variable[:] = (
                [hour for hour, _ in hours]
                if name == "time"
                else coordinates[name].astype("datetime64[s]").astype(np.int64)
            )
        for name in ("latitude", "longitude"):
            values = coordinates[name]
            variable = output.createVariable(name, values.dtype, (name,))
            variable.setncatts(coordinate_attributes[name])
            variable[:] = values
        output.setncatts(provenance)

        chunks = (
            1,
            1,
            min(len(coordinates["latitude"]), _SPATIAL_CHUNK_SIZE),
            min(len(coordinates["longitude"]), _SPATIAL_CHUNK_SIZE),
        )
        for index, (_, path) in enumerate(hours):
            with NetCDFDataset(path, "r") as source:
                source.set_auto_maskandscale(False)
                for name, variable in source.variables.items():
                    if name in coordinates or name == "time":
                        continue
                    if variable.dimensions != _FIELD_DIMENSIONS:
                        raise ValueError(f"Unexpected AROME dimensions for {name}: {variable.dimensions}")
                    if name not in output.variables:
                        attributes = {attribute: variable.getncattr(attribute) for attribute in variable.ncattrs()}
                        fill_value = attributes.pop("_FillValue", None)
                        stored = output.createVariable(
                            name,
                            variable.datatype,
                            _FIELD_DIMENSIONS,
                            zlib=True,
                            complevel=6,
                            chunksizes=chunks,
                            fill_value=fill_value,
                        )
                        stored.setncatts(attributes)
                        # These settings affect this variable only, not other sources or reader threads.
                        stored.set_var_chunk_cache(
                            size=_VARIABLE_CHUNK_CACHE_BYTES,
                            nelems=1009,
                            preemption=1.0,
                        )
                    else:
                        stored = output.variables[name]
                        if stored.datatype != variable.datatype:
                            raise ValueError(f"AROME field datatype changes across hours: {name}")
                    stored[0, index, :, :] = variable[0, 0, :, :]


def process_archive(archive: Path, destination: Path, cycle: datetime, provenance: dict[str, str | int]) -> Path:
    """Convert an archive and atomically commit NetCDF bytes together with their KDP revision."""
    unmapped_parameters: Counter[str] = Counter()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".arome-") as temporary:
        work = Path(temporary)
        inputs = work / "grib"
        inputs.mkdir()
        with tarfile.open(archive, mode="r:*") as tar:
            for member in tar:
                if not member.isfile():
                    continue
                name = Path(member.name).name
                if name in {"", ".", ".."} or (inputs / name).exists():
                    raise ValueError(f"Unsafe or duplicate AROME archive member: {member.name}")
                source = tar.extractfile(member)
                if source is None:
                    raise ValueError(f"AROME archive member has no file contents: {member.name}")
                with source, (inputs / name).open("wb") as target:
                    shutil.copyfileobj(source, target)
        gribs = sorted(path for path in inputs.iterdir() if path.is_file() and path.suffix in {"", ".grib", ".grb"})
        if not gribs:
            raise ValueError("AROME archive contains no GRIB files")
        outputs: list[Path] = []
        for index, grib in enumerate(gribs):
            output = work / f"{index}.nc"
            logger.debug("Processing AROME hourly file {} from archive {}", grib.name, archive.name)
            _convert_grib(grib, output, cycle, unmapped_parameters)
            outputs.append(output)
        merged = work / destination.name
        logger.info(
            "Compressing {} hourly AROME files from {} into {} (zlib level 6)",
            len(outputs),
            archive.name,
            destination,
        )
        _compress_hourly_files(outputs, merged, provenance)
        merged.replace(destination)
    if unmapped_parameters:
        listing = ", ".join(f"{parameter}: {count}" for parameter, count in sorted(unmapped_parameters.items()))
        logger.warning("Unmapped AROME GRIB parameter occurrences in {}: {}", archive.name, listing)
    return destination
