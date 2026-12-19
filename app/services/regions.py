from functools import lru_cache
import json
from pathlib import Path
from typing import Any

DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "district_zipcodes.json"


@lru_cache(maxsize=1)
def all_regions() -> tuple[dict[str, Any], ...]:
    with DATA_PATH.open(encoding="utf-8") as stream:
        data = json.load(stream)
    return tuple(data)


@lru_cache(maxsize=1)
def _regions_by_code() -> dict[str, dict[str, Any]]:
    return {str(region["code"]): region for region in all_regions()}


def get_region(code: str) -> dict[str, Any] | None:
    return _regions_by_code().get(code)


def region_list() -> list[dict[str, Any]]:
    return [dict(region) for region in all_regions()]
