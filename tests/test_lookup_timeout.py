import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, call, patch

import requests
from urllib3.exceptions import ReadTimeoutError


class TestLookupTimeout(unittest.TestCase):
    geocoded = (
        -90.298,
        38.551,
        "4444 WEBER RD, ST LOUIS, MO 63123",
        "63123",
        "ST LOUIS",
        "MO",
    )

    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"GOOGLE_MAPS_API_KEY": "AIza-test-key"}):
            from app import app

        cls.app = app

    def submit_lookup(self):
        return self.app.test_client().post(
            "/lookup", data={"streetAddress": "4444 Weber Rd", "ZIPCode": "63123"}
        )

    def assert_timeout_page(self, response):
        self.assertEqual(response.status_code, 504)
        self.assertIn(b"The address lookup took too long.", response.data)

    def test_google_read_timeout_renders_timeout_page(self):
        def stalled_body(*args, **kwargs):
            try:
                raise ReadTimeoutError(None, None, "Read timed out")
            except ReadTimeoutError as error:
                raise requests.exceptions.ConnectionError(error)

        with patch("requests.Session.request", side_effect=stalled_body) as request:
            self.assert_timeout_page(self.submit_lookup())

        request.assert_called_once()
        self.assertEqual(request.call_args.kwargs["timeout"], (2, 3))

    def test_google_retry_window_expiring_renders_timeout_page(self):
        clock = Mock()
        clock.now.return_value = datetime(2026, 1, 1)
        unavailable = requests.Response()
        unavailable.status_code = 503

        def google_request(*args, **kwargs):
            clock.now.return_value += timedelta(milliseconds=750)
            return unavailable

        with (
            patch("googlemaps.client.datetime", clock),
            patch("requests.Session.request", side_effect=google_request) as request,
            patch("googlemaps.client.time.sleep") as sleep,
        ):
            self.assert_timeout_page(self.submit_lookup())

        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once()

    def test_arcgis_retry_ends_with_timeout_or_generic_error_page(self):
        for upstream_status, error, page_status, attempts in (
            (None, requests.exceptions.ReadTimeout(), 504, 2),
            (503, None, 500, 2),
            (404, None, 500, 1),
        ):
            upstream = requests.Response()
            upstream.status_code = upstream_status
            with (
                self.subTest(upstream_status=upstream_status),
                patch("main.goog_geocode", return_value=self.geocoded),
                patch("main.requests.get", return_value=upstream, side_effect=error) as request,
                patch("main.time.sleep") as sleep,
            ):
                response = self.submit_lookup()
                self.assertEqual(response.status_code, page_status)
                self.assertEqual(request.call_count, attempts)
                self.assertEqual(sleep.call_args_list, [call(0.5)] * (attempts - 1))

    def test_arcgis_county_and_district_can_each_recover_with_one_retry(self):
        clock = Mock(return_value=0.0)
        county = Mock()
        county.json.return_value = {"features": [{"attributes": {"NAME": "St. Louis County"}}]}
        district = Mock()
        district.json.return_value = {
            "features": [{"attributes": {"LIBRARY_DISTRICT": "St Louis County"}}]
        }
        unavailable = requests.Response()
        unavailable.status_code = 503
        attempts = iter((
            (12.0, requests.exceptions.ReadTimeout()),
            (16.0, county),
            (17.5, unavailable),
            (19.0, district),
        ))

        def geocode(*args):
            clock.return_value = 8.0
            return self.geocoded

        def arcgis_get(*args, **kwargs):
            clock.return_value, result = next(attempts)
            if isinstance(result, Exception):
                raise result
            return result

        def advance_clock(seconds):
            clock.return_value += seconds

        with (
            patch("main.time.monotonic", clock),
            patch("main.goog_geocode", side_effect=geocode),
            patch("main.requests.get", side_effect=arcgis_get) as request,
            patch("main.time.sleep", side_effect=advance_clock) as sleep,
        ):
            response = self.submit_lookup()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Resident", response.data)
        self.assertEqual(request.call_count, 4)
        self.assertEqual(sleep.call_args_list, [call(0.5), call(0.5)])
        timeouts = [attempt.kwargs["timeout"].total for attempt in request.call_args_list]
        self.assertEqual(timeouts, [5, 5, 4, 2])

    def test_arcgis_is_skipped_when_google_uses_the_budget(self):
        clock = Mock(return_value=0.0)

        def geocode(*args):
            clock.return_value = 20.0
            return self.geocoded

        with (
            patch("main.time.monotonic", clock),
            patch("main.goog_geocode", side_effect=geocode),
            patch("main.requests.get") as request,
        ):
            self.assert_timeout_page(self.submit_lookup())

        request.assert_not_called()

    def test_arcgis_retry_is_skipped_when_the_delay_would_use_the_budget(self):
        clock = Mock(return_value=0.0)

        def geocode(*args):
            clock.return_value = 18.5
            return self.geocoded

        def arcgis_get(*args, **kwargs):
            clock.return_value = 19.5
            raise requests.exceptions.ReadTimeout

        with (
            patch("main.time.monotonic", clock),
            patch("main.goog_geocode", side_effect=geocode),
            patch("main.requests.get", side_effect=arcgis_get) as request,
            patch("main.time.sleep") as sleep,
        ):
            self.assert_timeout_page(self.submit_lookup())

        request.assert_called_once()
        self.assertEqual(request.call_args.kwargs["timeout"].total, 1.5)
        sleep.assert_not_called()
