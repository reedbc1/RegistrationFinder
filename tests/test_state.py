import sys
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.append(str(PROJECT_DIR))
import main

"""
Test addresses with identical county names to MO counties but
different states to make sure they return 'Ineligible' patron types.
"""

class TestState(unittest.TestCase):

    def test_franklin_county(self):
        """Expect a non-resident patron code for Franklin County, Ohio."""
        address = "945 Linwood Ave"
        zip_code = "43206"
        geocoded = (
            -82.96626412779536,
            39.94635794184453,
            f"{address.upper()}, COLUMBUS, OH {zip_code}",
            zip_code,
            "Columbus",
            "OH",
        )

        with (
            patch("main._goog_geocode", return_value=geocoded),
            patch("main._arcgis_county", return_value="Franklin County"),
            patch(
                "main.requests.get",
                side_effect=AssertionError("Unexpected ArcGIS request"),
            ),
        ):
            submission = main.AddressDetails()
            result = submission.address_lookup(None, address, zip_code)

        self.assertEqual(result.get("patron_code"), "Ineligible")

    def test_st_louis_county(self):
        """Test if address in St. Louis County, MN raises an error."""
        geocoded = (
            -92.34221080121337,
            47.53203979761464,
            "118 5TH AVE S, BIWABIK, MN 55708",
            "55708",
            "Biwabik",
            "MN",
        )
        district_response = Mock()
        district_response.raise_for_status.return_value = None
        district_response.json.return_value = {"features": []}

        with (
            patch("main._goog_geocode", return_value=geocoded),
            patch("main._arcgis_county", return_value="St. Louis County"),
            patch("main.requests.get", return_value=district_response),
        ):
            submission = main.AddressDetails()
            result = submission.address_lookup(None, "118 5th Ave S", "55708")
        
        self.assertEqual(result.get("patron_code"), "Ineligible")

    def test_jefferson_county_mississippi(self):
        """Test the Missouri school lookup for a Jefferson County, MS address."""
        address = "100 Main St"
        zip_code = "39069"
        geocoded = (
            -91.06,
            31.71,
            f"{address.upper()}, FAYETTE, MS {zip_code}",
            zip_code,
            "Fayette",
            "MS",
        )
        school_response = Mock()
        school_response.raise_for_status.return_value = None
        school_response.json.return_value = {"features": []}

        with (
            patch("main._goog_geocode", return_value=geocoded),
            patch("main._arcgis_county", return_value="Jefferson County"),
            patch("main.requests.get", return_value=school_response) as mock_get,
        ):
            submission = main.AddressDetails()
            result = submission.address_lookup(None, address, zip_code)

        self.assertEqual(result.get("patron_code"), "Ineligible")
        mock_get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
