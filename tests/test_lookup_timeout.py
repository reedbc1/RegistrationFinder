import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, call, patch

import requests
from urllib3.exceptions import ReadTimeoutError


class TestLookupTimeout(unittest.TestCase):
    # This matches the tuple returned by _goog_geocode and sends the lookup down
    # the Missouri path where ArcGIS can look up both a county and a district.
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
        # Importing app creates and caches a Google Maps client. The temporary
        # key lets that setup run without using real credentials.
        with patch.dict(os.environ, {"GOOGLE_MAPS_API_KEY": "AIza-test-key"}):
            from app import app

        cls.app = app

    def submit_lookup(self):
        # Run the Flask route with the same form fields a browser would submit.
        # The Flask test client calls the app in-process without a web server.
        return self.app.test_client().post(
            "/lookup", data={"streetAddress": "4444 Weber Rd", "ZIPCode": "63123"}
        )

    def assert_timeout_page(self, response):
        # Check both the status and the message. Flask gives us the HTML as
        # bytes, so the expected text uses a b prefix.
        self.assertEqual(response.status_code, 504)
        self.assertIn(b"The address lookup took too long.", response.data)

    def test_google_read_timeout_renders_timeout_page(self):
        def stalled_body(*args, **kwargs):
            # Requests wraps a timeout while reading the response body in a
            # ConnectionError. Raising it here reproduces that exception chain.
            try:
                raise ReadTimeoutError(None, None, "Read timed out")
            except ReadTimeoutError as error:
                raise requests.exceptions.ConnectionError(error)

        # The Google SDK runs normally, and the patch replaces its HTTP call
        # for this block. The mock runs stalled_body for each attempted request.
        with patch("requests.Session.request", side_effect=stalled_body) as request:
            self.assert_timeout_page(self.submit_lookup())

        request.assert_called_once()
        # These are the connect and read timeouts in seconds, respectively.
        self.assertEqual(request.call_args.kwargs["timeout"], (2, 3))

    def test_google_retry_window_expiring_renders_timeout_page(self):
        # The Google SDK uses datetime.now() to check its own retry window.
        # Each fake HTTP 503 advances that clock by 0.75 seconds.
        clock = Mock()
        clock.now.return_value = datetime(2026, 1, 1)
        unavailable = requests.Response()
        unavailable.status_code = 503

        def google_request(*args, **kwargs):
            clock.now.return_value += timedelta(milliseconds=750)
            return unavailable

        # Mock sleep to skip the real wait. google_request advances the clock.
        with (
            patch("googlemaps.client.datetime", clock),
            patch("requests.Session.request", side_effect=google_request) as request,
            patch("googlemaps.client.time.sleep") as sleep,
        ):
            self.assert_timeout_page(self.submit_lookup())

        # The first 503 arrives within the one-second retry window. After the
        # second 503 the clock is 1.5 seconds ahead, so the SDK stops retrying.
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once()

    def test_arcgis_retry_ends_with_timeout_or_generic_error_page(self):
        # Each case specifies the upstream status or exception, the status
        # Flask should return, and the expected number of ArcGIS attempts.
        # A timeout and HTTP 503 qualify for a retry. HTTP 404 fails immediately.
        for upstream_status, error, page_status, attempts in (
            (None, requests.exceptions.ReadTimeout(), 504, 2),
            (503, None, 500, 2),
            (404, None, 500, 1),
        ):
            upstream = requests.Response()
            upstream.status_code = upstream_status
            # A side_effect exception makes requests.get raise. Otherwise the
            # mock returns the response and the app checks its HTTP status.
            with (
                self.subTest(upstream_status=upstream_status),
                patch("main._goog_geocode", return_value=self.geocoded),
                patch("main.requests.get", return_value=upstream, side_effect=error) as request,
                patch("main.time.sleep") as sleep,
            ):
                response = self.submit_lookup()
                self.assertEqual(response.status_code, page_status)
                self.assertEqual(request.call_count, attempts)
                # call(0.5) records the expected half-second pause per retry.
                self.assertEqual(sleep.call_args_list, [call(0.5)] * (attempts - 1))

    def test_arcgis_county_and_district_can_each_recover_with_one_retry(self):
        # The app uses a monotonic clock for the shared 20-second budget.
        # This mock lets the test advance that clock without waiting.
        clock = Mock(return_value=0.0)
        # The mocked responses return the same JSON fields the app reads from ArcGIS.
        county = Mock()
        county.json.return_value = {"features": [{"attributes": {"NAME": "St. Louis County"}}]}
        district = Mock()
        district.json.return_value = {
            "features": [{"attributes": {"LIBRARY_DISTRICT": "St Louis County"}}]
        }
        unavailable = requests.Response()
        unavailable.status_code = 503
        # Each pair gives the elapsed time at the end of an attempt and
        # its outcome. The first two are for the county, the next two for
        # the district. Both queries fail once before succeeding.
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
            # Consume one scheduled outcome for each HTTP call. An exception
            # simulates a transport failure and a response goes back to the app.
            clock.return_value, result = next(attempts)
            if isinstance(result, Exception):
                raise result
            return result

        def advance_clock(seconds):
            # Charge retry delays against the budget without actually sleeping.
            clock.return_value += seconds

        with (
            patch("main.time.monotonic", clock),
            patch("main._goog_geocode", side_effect=geocode),
            patch("main.requests.get", side_effect=arcgis_get) as request,
            patch("main.time.sleep", side_effect=advance_clock) as sleep,
        ):
            response = self.submit_lookup()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Resident", response.data)
        self.assertEqual(request.call_count, 4)
        self.assertEqual(sleep.call_args_list, [call(0.5), call(0.5)])
        # Attempts start at 8, 12.5, 16, and 18 seconds. Each gets up to five
        # seconds, which shrinks to four and then two for the district calls.
        timeouts = [attempt.kwargs["timeout"].total for attempt in request.call_args_list]
        self.assertEqual(timeouts, [5, 5, 4, 2])

    def test_arcgis_is_skipped_when_google_uses_the_budget(self):
        clock = Mock(return_value=0.0)

        def geocode(*args):
            # Google returns an address exactly when the lookup budget expires.
            clock.return_value = 20.0
            return self.geocoded

        with (
            patch("main.time.monotonic", clock),
            patch("main._goog_geocode", side_effect=geocode),
            patch("main.requests.get") as request,
        ):
            self.assert_timeout_page(self.submit_lookup())

        request.assert_not_called()

    def test_arcgis_retry_is_skipped_when_the_delay_would_use_the_budget(self):
        clock = Mock(return_value=0.0)

        def geocode(*args):
            # Google leaves 1.5 seconds for ArcGIS to make its first attempt.
            clock.return_value = 18.5
            return self.geocoded

        def arcgis_get(*args, **kwargs):
            # The timeout leaves 0.5 seconds, which the retry pause alone
            # would use up. The app should show the timeout page right away.
            clock.return_value = 19.5
            raise requests.exceptions.ReadTimeout

        with (
            patch("main.time.monotonic", clock),
            patch("main._goog_geocode", side_effect=geocode),
            patch("main.requests.get", side_effect=arcgis_get) as request,
            patch("main.time.sleep") as sleep,
        ):
            self.assert_timeout_page(self.submit_lookup())

        request.assert_called_once()
        self.assertEqual(request.call_args.kwargs["timeout"].total, 1.5)
        sleep.assert_not_called()
