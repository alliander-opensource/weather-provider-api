# SPDX-FileCopyrightText: 2021-2026 Alliander N.V.
#
# SPDX-License-Identifier: MPL-2.0

import json
import math
from collections import defaultdict
from datetime import date, datetime, time
from enum import StrEnum
from typing import Any

from starlette.responses import Response as StarletteResponse


class ResponseFormat(StrEnum):
    """Enumeration of valid output file-formats for weather data responses."""

    netcdf4 = "netcdf4"
    netcdf3 = "netcdf3"
    json = "json"
    json_dataset = "json_dataset"
    csv = "csv"


class ScientificJSONResponse(StarletteResponse):
    """Custom response class for returning scientific data in JSON format."""

    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        """Render JSON with bounded float precision and support for non-finite values."""
        return json.dumps(sanitize_for_json(content), allow_nan=True).encode("utf-8")


def sanitize_for_json(obj: Any) -> Any:
    """Sanitize values before json.dumps."""
    if isinstance(obj, float):
        if math.isnan(obj):
            return None
        if math.isinf(obj):
            return "Infinity" if obj > 0 else "-Infinity"
        return round(obj, 4)

    if isinstance(obj, (datetime, date, time)):
        return obj.isoformat()

    if isinstance(obj, dict):
        return {key: sanitize_for_json(value) for key, value in obj.items()}

    if isinstance(obj, list):
        return [sanitize_for_json(value) for value in obj]

    if isinstance(obj, tuple):
        return tuple(sanitize_for_json(value) for value in obj)

    if isinstance(obj, set):
        return [sanitize_for_json(value) for value in obj]

    return obj


result_mime_types = defaultdict(
    lambda: ResponseFormat.netcdf4,
    {
        "application/netcdf": ResponseFormat.netcdf4,
        "application/netcdf4": ResponseFormat.netcdf4,
        "application/x-netcdf": ResponseFormat.netcdf4,
        "application/netcdf3": ResponseFormat.netcdf3,
        "application/x-netcdf3": ResponseFormat.netcdf3,
        "application/json": ResponseFormat.json,
        "application/json-dataset": ResponseFormat.json_dataset,
        "text/csv": ResponseFormat.csv,
    },
)
