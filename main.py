import csv
import functools
import json
import logging
import os
import time
from math import inf
from pathlib import Path

import googlemaps
import requests
from urllib3.exceptions import ReadTimeoutError
from urllib3.util import Timeout

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Create filepath constants for easy reference.
PROJECT_DIR = Path(__file__).resolve().parent
DATA_PATH = PROJECT_DIR / "data"
OC_PATH = DATA_PATH / "OtherCounties.csv"
MUNICIPAL_PATH = DATA_PATH / "MunicipalLibraries.json"


def get_oc_list():
    """Get list of dictionaries from OtherCounties.csv."""
    oc_list = []
    with open(OC_PATH) as csvfile:
        reader = csv.DictReader(csvfile)
        oc_list = list(reader)
    return oc_list


def get_oc_dict(oc_list):
    # TODO: Make keys a tuple of county and state.
    """Convert oc_list into a dictionary where the keys are a tuple of the county and state."""
    oc_dict = {}
    for item in oc_list:
        county = item["County"].lower()
        state = item["State"].lower()
        key = (county, state)
        oc_dict[key] = item
        del oc_dict[key]["County"]
        del oc_dict[key]["State"]

    return oc_dict


def get_municipal_set():
    """Create set of municipal libraries for membership testing."""
    with open(MUNICIPAL_PATH) as f:
        municipal_list = json.load(f)
        municipal_set = {k.lower() for k in municipal_list}
        return municipal_set


# Variables for membership testing.
oc_list = get_oc_list()
oc_dict = get_oc_dict(oc_list)
municipal_set = get_municipal_set()

# status codes to retry
CODES_TO_RETRY = [408, 425, 429, 500, 502, 503, 504]
LOOKUP_TIMEOUT_SECONDS = 20
ARCGIS_ATTEMPT_TIMEOUT_SECONDS = 5


class LookupTimeoutError(requests.exceptions.Timeout):
    """An upstream service timed out or the lookup ran out of time."""


def _remaining_lookup_time(lookup_deadline: float | None) -> float:
    if lookup_deadline is None:
        return inf

    remaining = lookup_deadline - time.monotonic()
    if remaining <= 0:
        raise LookupTimeoutError("Address lookup deadline exceeded.")
    return remaining


def _is_request_timeout(error: Exception | None) -> bool:
    # Requests wraps a timeout while reading the response body as a connection error.
    return isinstance(error, requests.exceptions.Timeout) or (
        isinstance(error, requests.exceptions.ConnectionError)
        and isinstance(error.__context__, ReadTimeoutError)
    )


def retry(max_attempts=3, delay=1, backoff=1, exceptions=(Exception,)):
    """Retry transient failures with a delay bounded by an optional lookup deadline."""

    def decorator(func):

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            lookup_deadline = kwargs.get("lookup_deadline")
            current_delay = delay

            for attempt in range(1, max_attempts + 1):
                try:
                    return func(*args, **kwargs)
                except exceptions as e:
                    remaining = _remaining_lookup_time(lookup_deadline)
                    if isinstance(e, requests.exceptions.HTTPError) and e.response.status_code not in CODES_TO_RETRY:
                        raise

                    if attempt == max_attempts:
                        logger.error("Max retries reached for %s", func.__name__)
                        raise

                    if current_delay >= remaining:
                        raise LookupTimeoutError("No time left for an upstream retry.") from e

                    logger.warning(
                        "Attempt %s failed for %s: %s. Retrying in %ss",
                        attempt,
                        func.__name__,
                        e,
                        current_delay,
                    )

                    time.sleep(current_delay)
                    current_delay *= backoff

        return wrapper

    return decorator


def get_gmaps_client():
    """Initialize Google Maps client."""
    api_key = os.getenv("GOOGLE_MAPS_API_KEY")
    return googlemaps.Client(
        key=api_key,
        connect_timeout=2,
        read_timeout=3,
        retry_timeout=1,
        retry_over_query_limit=False,
    )


def goog_geocode(gmaps, address: str, zip: str) -> tuple:
    """
    Get data from Google Geocoder API.
    Returns: (lng, lat, formatted_address, zip, city, state)
    """

    try:
        data: list = gmaps.geocode(address + " " + zip)
    except Exception as e:
        if isinstance(e, googlemaps.exceptions.Timeout) or _is_request_timeout(
            getattr(e, "base_exception", e)
        ):
            raise LookupTimeoutError("Google geocoding timed out.") from e
        raise RuntimeError("Google Geocoder API call was unsuccessful.") from e

    if len(data) == 0:
        raise ValueError("Length of data is 0.")

    elif len(data) > 1:
        logger.warning("Multiple addresses found, using the first one.")

    # extract the first result
    result: dict = data[0]

    # Extract the components
    components: list = result.get("address_components", [])

    # Find street number and route
    street_number: str | None = next(
        (c["long_name"] for c in components if "street_number" in c["types"]), None
    )
    route: str | None = next(
        (c["long_name"] for c in components if "route" in c["types"]), None
    )

    # Check if both exist, otherwise raise error.
    if not (street_number and route):
        raise ValueError("Street_number and/or route not found.")

    # get longitude and latitude
    lng: float = result.get("geometry", {}).get("location", {}).get("lng")
    lat: float = result.get("geometry", {}).get("location", {}).get("lat")

    google_address = result.get("formatted_address")
    if google_address is None:
        raise ValueError("formatted_address not found in result.")

    formatted_address = format_address(google_address)

    # Extract postal code
    zip_google: str | None = None
    for component in components:
        if "postal_code" in component.get("types", []):
            zip_google = component.get("long_name")
            break

    try:
        city: str | None = formatted_address.split(", ")[1]
    except IndexError:
        city = None

    state: str | None = None
    for component in components:
        if "administrative_area_level_1" in component.get("types", []):
            state = component.get("short_name")
            break

    return lng, lat, formatted_address, zip_google, city, state


def format_address(address: str) -> str:
    """
    Formats address from google geocoder.
    Example input: 4444 Weber Rd, St. Louis, MO 63123, USA
    Example output: 4444 WEBER RD, ST LOUIS, MO 63123
    """

    return (
        address.upper().strip().replace(".", "").replace("'", " ").replace(", USA", "")
    )


@retry(
    max_attempts=2,
    delay=0.5,
    exceptions=(
        requests.exceptions.Timeout,
        requests.exceptions.ConnectionError,
        requests.exceptions.HTTPError,
    ),
)
def _arcgis_get(
    url: str, params: dict, *, lookup_deadline: float | None = None
) -> requests.Response:
    attempt_timeout = min(ARCGIS_ATTEMPT_TIMEOUT_SECONDS, _remaining_lookup_time(lookup_deadline))
    try:
        response = requests.get(url, params=params, timeout=Timeout(total=attempt_timeout, connect=2))
    except requests.exceptions.RequestException as e:
        if _is_request_timeout(e):
            raise LookupTimeoutError("ArcGIS lookup timed out.") from e
        raise
    _remaining_lookup_time(lookup_deadline)
    response.raise_for_status()
    return response


def arcgis_request(lng: float, lat: float, *, lookup_deadline: float | None = None):
    url: str = "https://services.arcgis.com/P3ePLMYs2RVChkJx/ArcGIS/rest/services/USA_Census_Counties/FeatureServer/0/query"

    params: dict = {
        "geometry": f"{lng},{lat}",
        "geometryType": "esriGeometryPoint",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "NAME",
        "returnGeometry": "false",
        "defaultSR": "4326",
        "f": "json",
    }

    return _arcgis_get(url, params, lookup_deadline=lookup_deadline)


def validate_arcgis_response(response: requests.Response, field_name: str) -> str:
    """Return the first feature's required text field, or raise ValueError.

    Callers check the HTTP status before calling this function. A successful
    HTTP status alone does not guarantee usable ArcGIS query results.
    """
    try:
        data = response.json()
    except requests.exceptions.JSONDecodeError as e:
        raise ValueError("ArcGIS response did not return valid JSON.") from e

    if not isinstance(data, dict):
        raise ValueError("ArcGIS response must be a JSON object.")

    # ArcGIS can report an application error inside an HTTP 200 response.
    if "error" in data:
        raise ValueError(f"ArcGIS lookup failed: {data['error']}")

    features = data.get("features")
    if not isinstance(features, list) or not features:
        raise ValueError("ArcGIS response must contain a nonempty features list.")
    if not all(isinstance(feature, dict) for feature in features):
        raise ValueError("ArcGIS features must be JSON objects.")

    # All three lookups use the first matching feature, as before.
    attributes = features[0].get("attributes")
    if not isinstance(attributes, dict):
        raise ValueError("ArcGIS feature must contain an attributes object.")

    value = attributes.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"ArcGIS lookup could not resolve {field_name}.")

    return value.strip()


def arcgis_county(lng: float, lat: float, *, lookup_deadline: float | None = None) -> str:
    """
    Return the county name, or raise ValueError if the response cannot resolve it.
    Example output: St. Louis County
    """

    response = arcgis_request(lng, lat, lookup_deadline=lookup_deadline)

    county_name = validate_arcgis_response(response, "NAME")
    # Capitalize first letter of every word.
    return county_name.title()


def check_county(county: str, state: str) -> list[str] | None:
    """
    Check for counties with reciprocal or non-resident
    patron codes. Does not include St. Louis County and 
    Jefferson County.
    Returns [geo_code, patron_code]
    """

    key = (county.lower(), state.lower())

    if key not in oc_dict:
        return None

    county_info = oc_dict.get(key, {})
    geo_code = county_info.get("Geographic Code")
    patron_code = county_info.get("Patron Code")

    if geo_code is None or patron_code is None:
        raise ValueError(f"geo_code and/or patron_code not found for key: {key}")

    return [geo_code, patron_code]


def slc_libs(
    lng: float, lat: float, county: str, state: str, *, lookup_deadline: float | None = None
) -> list[str] | None:
    """
    Checks for library district if county is St. Louis County.
    Raises ValueError if the response cannot resolve the library district.
    Otherwise, returns None.
    Returns: [geo_code, patron_code, library] | None
    """

    if county.lower() == "st. louis county" and state.lower() == "mo":
        url: str = "https://services2.arcgis.com/w657bnjzrjguNyOy/ArcGIS/rest/services/AGS_Jurisdictions/FeatureServer/8/query"

        params: dict = {
            "geometry": f"{lng},{lat}",
            "geometryType": "esriGeometryPoint",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "LIBRARY_DISTRICT",
            "returnGeometry": "false",
            "defaultSR": "4326",
            "f": "json",
        }

        response = _arcgis_get(url, params, lookup_deadline=lookup_deadline)

        library = validate_arcgis_response(response, "LIBRARY_DISTRICT")

        if library.lower() == "st louis county":
            geo_code: str = "St Louis County"
            patron_code: str = "Resident"
            library = "St. Louis County"
        elif library.lower() in municipal_set:
            patron_code: str = "Reciprocal"
            library_format: list = list(map(str.capitalize, library.split(" ")))
            library: str = " ".join(library_format)
            geo_code: str = library
        else:
            raise ValueError(
                "Library not St. Louis County or found in set of municipal libraries."
            )

        return [geo_code, patron_code, library]

    else:
        return None


def jeffco_schools(
    lng: float, lat: float, county: str, state: str, *, lookup_deadline: float | None = None
) -> str | None:
    """
    Checks for school district if county is Jefferson County.
    Raises ValueError if the response cannot resolve the school district.
    Otherwise, returns None.
    Returns school: str | None
    """

    if county.lower() == "jefferson county" and state.lower() == "mo":
        url: str = "https://services1.arcgis.com/Ur3TPhgM56qvxaar/arcgis/rest/services/Tax_Districts/FeatureServer/0/query"

        params: dict = {
            "geometry": f"{lng},{lat}",
            "geometryType": "esriGeometryPoint",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "*",
            "returnGeometry": "false",
            "defaultSR": "4326",
            "f": "json",
        }

        response = _arcgis_get(url, params, lookup_deadline=lookup_deadline)

        return validate_arcgis_response(response, "Name")

    else:
        return None


class AddressDetails:
    """
    Define AddressDetails class for lookups.
    Store values to be displayed to user as class attributes for
    easy reference.
    """

    def __init__(self):
        attributes: list = [
            "address",
            "county",
            "library",
            "school",
            "geo_code",
            "patron_code",
        ]
        for attr in attributes:
            setattr(self, attr, None)

    def address_lookup(self, gmaps, address: str, zip: str):
        """
        Determine patron code, geographic code, and other relevant information
        depending on location.
        """
        """
        Step 1:
        Use Google Geocoding API to validate address and get coords. 
        Use ArcGIS API to identify county.
        Raise exception if details cannot be found from the address and zip.
        """

        lookup_deadline = time.monotonic() + LOOKUP_TIMEOUT_SECONDS
        lng, lat, self.address, zip, city, state = goog_geocode(gmaps, address, zip)
        _remaining_lookup_time(lookup_deadline)
        if None in [lng, lat, self.address, zip, city, state]:
            raise ValueError("Google geocoder failed to find all address details")

        # identify county using arcgis API.
        self.county: str = arcgis_county(lng, lat, lookup_deadline=lookup_deadline)

        """
        Step 2:
        If address is in Washington, MO, return geo code (Washington Public Library)
        and patron type (Reciprocal)
        """
        if city.upper() == "WASHINGTON" and state.upper() == "MO":
            self.geo_code: str = "Washington Public Library"
            self.patron_code: str = "Reciprocal"
            return self.display_data()

        """
        Step 3:
        Check if address is in county (other than St. Louis County or Jefferson County)
        that has reciprocal or non-resident status. 
        If true, set geo code and patron type and return results.
        """
        lookup_county: list[str] | None = check_county(self.county, state)

        if lookup_county:
            self.geo_code: str = lookup_county[0]
            self.patron_code: str = lookup_county[1]
            return self.display_data()

        """
        Step: 4
        Check if address is in St. Louis County. 
        If true, find the correct geo code and patron type
        Returns library, geo code, and patron type.
        """
        lookup_library: list[str] | None = slc_libs(
            lng, lat, self.county, state, lookup_deadline=lookup_deadline
        )

        if lookup_library:
            self.geo_code: str = lookup_library[0]
            self.patron_code: str = lookup_library[1]
            self.library: str = lookup_library[2]
            return self.display_data()

        """
        Step 5.
        Check if address is in Jefferson County.
        If true, set school, geo code, and patron type and return.
        """
        self.school: str | None = jeffco_schools(
            lng, lat, self.county, state, lookup_deadline=lookup_deadline
        )

        if self.school:
            self.geo_code = "Jefferson County"

            eligible_schools = ["northwest", "fox", "windsor"]
            if self.school.lower() in eligible_schools:
                self.patron_code: str = "Reciprocal"
            else:
                self.patron_code: str = "Non-Resident"

            return self.display_data()

        """
        Step 6.
        If address geo code and patron type has not yet been determined, 
        the address is ineligible for a library card.
        """
        self.geo_code: str = "Ineligible"
        self.patron_code: str = "Ineligible"
        return self.display_data()

    def display_data(self) -> dict:
        """
        Called by self.address_lookup
        Returns relevant details for address depending on location:
        - address, county, geo_code, and patron type are always returned
        - library is returned if address is in St. Louis County
        - school is returned if address is in Jefferson County
        """
        return {
            k: v
            for k, v in {
                "address": self.address,
                "county": self.county,
                "library": self.library,
                "school": self.school,
                "geo_code": self.geo_code,
                "patron_code": self.patron_code,
            }.items()
            if v is not None
        }


"""Local testing"""
if __name__ == "__main__":
    # load variables from .env into local environment
    from dotenv import load_dotenv

    load_dotenv()

    gmaps = get_gmaps_client()

    # test address
    submission = AddressDetails()
    result: dict = submission.address_lookup(gmaps, "4444 Weber Rd", "63123")
    print(json.dumps(result, indent=4))
