# tests/test_arcgis_errors.py
import sys
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

import requests

# Let Python find main.py in the project root, including when this test file
# is run directly from the tests directory.
PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.append(str(PROJECT_DIR))

import main


def mock_response(payload):
    # Mock creates a stand-in object; this does not send an HTTP request or
    # create a real requests.Response. We give it the behavior our code uses.
    # status_code is an ordinary attribute, so response.status_code is 200.
    response = Mock(status_code=200)

    # Mock also creates child mocks when we access methods on it.
    # Setting a method's return_value controls what CALLING that method returns.
    # Thus response.raise_for_status() returns None, as it would for HTTP 200.
    response.raise_for_status.return_value = None

    # response.json() will return this Python dictionary. No JSON decoding
    # happens here: we supply the result that decoding would normally produce.
    response.json.return_value = payload
    return response


class TestArcGISErrors(unittest.TestCase):
    def test_empty_features_raises_value_error(self):
        # partial(function, arguments...) creates a callable with those
        # arguments already supplied. It does not run the function yet.
        # Each case pairs a readable label with one of these callables.
        # The district lookups need their matching county to reach the HTTP
        # request; otherwise they return None without examining a response.
        cases = (
            ("_arcgis_county", partial(main._arcgis_county, -90.5, 38.3)),
            ("_slc_libs", partial(main._slc_libs, -90.3, 38.5, "St. Louis County", "MO")),
            ("_jeffco_schools", partial(main._jeffco_schools, -90.5, 38.3, "Jefferson County", "MO")),
        )

        for name, lookup in cases:
            # subTest labels each case with the function's name. If one case
            # fails, unittest reports it and still runs the remaining cases.
            with self.subTest(lookup=name):
                response = mock_response({"features": []})

                # All three functions ultimately use main.requests.get.
                # Return our HTTP 200 response with no matching features,
                # while letting the real lookup function process its body.
                # Contexts enter from top to bottom and exit in reverse order,
                # just as they would with nested with statements.
                with (
                    patch("main.requests.get", return_value=response),
                    self.assertRaises(ValueError),
                ):
                    # Calling the partial now runs the real function
                    # with the arguments supplied when it was created.
                    lookup()

    def test_school_error_is_a_lookup_failure(self):
        # Make the first GIS request succeed so address_lookup reaches the
        # Jefferson County school lookup that we want to test.
        county_response = mock_response({
            "features": [
                {"attributes": {"NAME": "Jefferson County"}}
            ]
        })
        # The second response has HTTP status 200 (from mock_response above),
        # but its body reports an ArcGIS error with code 400. Checking only
        # raise_for_status() will not detect this error.
        school_response = mock_response({
            "error": {
                "code": 400,
                "message": "Unable to complete operation.",
                "details": ["Invalid query."],
            }
        })

        # This tuple has the same shape as _goog_geocode's normal return value:
        # longitude, latitude, formatted address, ZIP, city, and state.
        geocoded = (
            -90.5,
            38.3,
            "2606 SECKMAN RD, IMPERIAL, MO 63052",
            "63052",
            "IMPERIAL",
            "MO",
        )

        # patch temporarily replaces the named function with a mock for the
        # duration of this "with" block, then restores the original afterward,
        # even if the test fails or raises an exception.
        #
        # Patch the name where the code under test looks it up. address_lookup
        # uses _goog_geocode in main, so the target is "main._goog_geocode".
        # The real address_lookup and GIS lookup functions still execute.
        with (
            # Every call to main._goog_geocode(...) returns our tuple instead
            # of calling Google. The supplied address arguments do not affect
            # this mock's return value.
            patch("main._goog_geocode", return_value=geocoded),
            # The GIS functions call requests.get through main.requests.
            # Replacing it prevents real HTTP requests during this test.
            patch(
                "main.requests.get",
                # With a list, side_effect returns the next item on each call:
                # 1. county lookup -> county_response
                # 2. school lookup -> school_response
                # _slc_libs makes no request for Jefferson County.
                # An unexpected third call would exhaust the list and raise
                # StopIteration, helping reveal an unexpected request.
                side_effect=[county_response, school_response],
            ),
        ):
            submission = main.AddressDetails()

            # This asserts the desired behavior after the fix: an unresolved
            # school district raises ValueError instead of returning Ineligible.
            # assertRaises catches the expected exception and passes the test;
            # returning normally makes the test fail. A different exception
            # is reported as a test error.
            with self.assertRaises(ValueError):
                submission.address_lookup(
                    # None stands in for the Google Maps client. It is safe
                    # here because _goog_geocode is patched and never uses it.
                    None, "2606 Seckman Rd", "63052"
                )


class TestArcGISResponseValidation(unittest.TestCase):
    # Each entry contains a label, a partial with the lookup's arguments
    # supplied, its required ArcGIS field, a valid value, and the expected result.
    # Binding arguments here lets Pylance check each function call separately,
    # rather than combining different argument types inside the test loops.
    lookup_cases = (
        ("_arcgis_county", partial(main._arcgis_county, -90.5, 38.3), "NAME", "jefferson county",
         "Jefferson County"),
        ("_slc_libs", partial(main._slc_libs, -90.3, 38.5, "St. Louis County", "MO"), "LIBRARY_DISTRICT",
         "ST LOUIS COUNTY", ["St Louis County", "Resident", "St. Louis County"]),
        ("_jeffco_schools", partial(main._jeffco_schools, -90.5, 38.3, "Jefferson County", "MO"), "Name", "Fox", "Fox"),
    )

    def test_malformed_responses_raise_value_error(self):
        payloads = (
            None,
            [],
            {},
            {"error": {"code": 400, "message": "Unable to complete operation."}},
            {"features": None},
            {"features": {}},
            {"features": []},
            {"features": [None]},
            {"features": [{}]},
            {"features": [{"attributes": None}]},
            {"features": [{"attributes": []}]},
            {"features": [{"attributes": {}}]},
        )
        for name, lookup, field, value, expected in self.lookup_cases:
            for payload in payloads:
                with (
                    self.subTest(lookup=name, payload=payload),
                    patch("main.requests.get", return_value=mock_response(payload)),
                    self.assertRaises(ValueError),
                ):
                    lookup()

    def test_missing_or_invalid_names_raise_value_error(self):
        for name, lookup, field, value, expected in self.lookup_cases:
            for invalid_name in (None, "", "  \t", 123, [], {}):
                with self.subTest(lookup=name, name=invalid_name):
                    response = mock_response({
                        "features": [{"attributes": {field: invalid_name}}]
                    })
                    with (
                        patch("main.requests.get", return_value=response),
                        self.assertRaises(ValueError),
                    ):
                        lookup()

    def test_invalid_json_raises_value_error(self):
        for name, lookup, field, value, expected in self.lookup_cases:
            with self.subTest(lookup=name):
                response = mock_response(None)
                # side_effect can also be an exception: calling json() now
                # raises it, simulating an HTTP response with invalid JSON.
                error = requests.exceptions.JSONDecodeError("Invalid JSON", "", 0)
                response.json.side_effect = error
                with (
                    patch("main.requests.get", return_value=response),
                    self.assertRaisesRegex(ValueError, "valid JSON") as caught,
                ):
                    lookup()
                self.assertIs(caught.exception.__cause__, error)

    def test_valid_responses_keep_expected_results(self):
        for name, lookup, field, value, expected in self.lookup_cases:
            with self.subTest(lookup=name):
                response = mock_response({
                    "features": [{"attributes": {field: value}}]
                })
                with patch("main.requests.get", return_value=response):
                    self.assertEqual(lookup(), expected)

    def test_other_counties_skip_district_requests(self):
        # None still means the lookup does not apply to this county.
        with patch("main.requests.get") as mock_get:
            self.assertIsNone(main._slc_libs(-90.5, 38.3, "Jefferson County", "MO"))
            self.assertIsNone(main._jeffco_schools(-90.3, 38.5, "St. Louis County", "MO"))
            mock_get.assert_not_called()


if __name__ == "__main__":
    # Run the tests when executing this file directly. Test discovery can also
    # import the file and run the TestCase without entering this block.
    unittest.main()
