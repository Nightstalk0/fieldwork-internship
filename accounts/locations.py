from functools import lru_cache
import json
from pathlib import Path

from django.core.exceptions import ValidationError

DATA_FILE = Path(__file__).resolve().parent / "data" / "psgc_locations.json"


@lru_cache(maxsize=1)
def _load_psgc_index():
    with DATA_FILE.open("r", encoding="utf-8") as handle:
        raw = json.load(handle)

    provinces = tuple((code, name) for code, name in raw["provinces"])
    province_names = dict(provinces)
    cities_by_province = {
        province_code: tuple((code, name) for code, name in entries)
        for province_code, entries in raw["cities_by_province"].items()
    }
    city_index = {}
    for province_code, entries in cities_by_province.items():
        for city_code, city_name in entries:
            city_index[city_code] = (province_code, city_name)

    barangays_by_city = {
        city_code: tuple((code, name) for code, name in entries)
        for city_code, entries in raw["barangays_by_city"].items()
    }
    barangay_index = {}
    for city_code, entries in barangays_by_city.items():
        for barangay_code, barangay_name in entries:
            barangay_index[barangay_code] = (city_code, barangay_name)

    return {
        "provinces": provinces,
        "province_names": province_names,
        "cities_by_province": cities_by_province,
        "city_index": city_index,
        "barangays_by_city": barangays_by_city,
        "barangay_index": barangay_index,
    }


def get_provinces():
    return _load_psgc_index()["provinces"]


def get_province_name(province_code):
    code = str(province_code or "").strip()
    return _load_psgc_index()["province_names"].get(code)


def get_cities_for_province(province_code):
    code = str(province_code or "").strip()
    return _load_psgc_index()["cities_by_province"].get(code, ())


def get_city(city_code):
    code = str(city_code or "").strip()
    return _load_psgc_index()["city_index"].get(code)


def get_barangays_for_city(city_code):
    code = str(city_code or "").strip()
    return _load_psgc_index()["barangays_by_city"].get(code, ())


def get_barangay(barangay_code):
    code = str(barangay_code or "").strip()
    return _load_psgc_index()["barangay_index"].get(code)


def validate_location_hierarchy(province_code, city_code, barangay_code):
    """Validate province, city/municipality, and barangay PSGC IDs and hierarchy."""
    province_code = str(province_code or "").strip()
    city_code = str(city_code or "").strip()
    barangay_code = str(barangay_code or "").strip()

    errors = {}
    province_name = get_province_name(province_code)
    if not province_code:
        errors["province"] = "Select a province."
    elif province_name is None:
        errors["province"] = "Select a valid Philippine province."

    city_entry = get_city(city_code)
    if not city_code:
        errors["city_municipality"] = "Select a city or municipality."
    elif city_entry is None or (province_name is not None and city_entry[0] != province_code):
        errors["city_municipality"] = "Select a valid city or municipality belonging to the selected province."

    barangay_entry = get_barangay(barangay_code)
    if not barangay_code:
        errors["barangay"] = "Select a barangay."
    elif barangay_entry is None or (city_entry is not None and barangay_entry[0] != city_code):
        errors["barangay"] = "Select a valid barangay belonging to the selected city or municipality."

    if errors:
        raise ValidationError(errors)

    return {
        "province_code": province_code,
        "province_name": province_name,
        "city_municipality_code": city_code,
        "city_municipality_name": city_entry[1],
        "barangay_code": barangay_code,
        "barangay_name": barangay_entry[1],
    }


def _normalized_place_name(value):
    text = " ".join(str(value or "").strip().lower().split())
    for prefix in ("city of ", "municipality of "):
        if text.startswith(prefix):
            return text[len(prefix):]
    if text.endswith(" city"):
        return text[:-5].strip()
    return text


def find_location_codes_by_names(province_name, city_name, barangay_name):
    """Best-effort, non-destructive PSGC code lookup for legacy text addresses."""
    prov_target = _normalized_place_name(province_name)
    province_code = next(
        (code for code, name in get_provinces() if _normalized_place_name(name) == prov_target),
        "",
    )
    if not province_code:
        return "", "", ""

    city_target = _normalized_place_name(city_name)
    city_code = next(
        (
            code
            for code, name in get_cities_for_province(province_code)
            if name.lower() == str(city_name or "").strip().lower()
            or _normalized_place_name(name) == city_target
        ),
        "",
    )
    if not city_code:
        return province_code, "", ""

    brgy_target = " ".join(str(barangay_name or "").strip().lower().split())
    barangay_code = next(
        (
            code
            for code, name in get_barangays_for_city(city_code)
            if " ".join(name.lower().split()) == brgy_target
        ),
        "",
    )
    return province_code, city_code, barangay_code
