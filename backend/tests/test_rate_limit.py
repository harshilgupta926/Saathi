from app.rate_limit import InMemoryRateLimiter


def test_rate_limiter_evicts_oldest_key_at_capacity(monkeypatch):
    limiter = InMemoryRateLimiter(limit=2, window_seconds=60, max_keys=2)
    clock = iter([1.0, 2.0, 3.0])
    monkeypatch.setattr("app.rate_limit.monotonic", lambda: next(clock))

    assert limiter.allow("first")
    assert limiter.allow("second")
    assert limiter.allow("third")

    assert len(limiter._events) == 2
    assert "first" not in limiter._events
    assert "second" in limiter._events
    assert "third" in limiter._events


def test_rate_limiter_rejects_invalid_configuration():
    try:
        InMemoryRateLimiter(limit=0)
    except ValueError:
        pass
    else:
        raise AssertionError("invalid limiter configuration was accepted")


import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from app.rate_limit import HostedDemoRateLimiter
from app import main


class HostedDemoRateLimitTests(unittest.TestCase):
    def test_bounds_global_limit_and_resets(self):
        limiter = HostedDemoRateLimiter(limit=2, global_limit=3, window_seconds=60)
        with patch("app.rate_limit.monotonic", return_value=1):
            self.assertTrue(limiter.allow("a"))
            self.assertTrue(limiter.allow("a"))
            self.assertFalse(limiter.allow("a"))
            self.assertTrue(limiter.allow("b"))
            self.assertFalse(limiter.allow("c"))
            self.assertEqual(len(limiter._events), 2)
        with patch("app.rate_limit.monotonic", return_value=62):
            self.assertTrue(limiter.allow("c"))
            self.assertEqual(len(limiter._events), 1)

    def test_endpoint_auth_scope_and_limit(self):
        token = "x" * 40
        headers = {"X-Saathi-API-Key": token, "X-Saathi-Rate-Key": "a" * 64}
        endpoint = "/internal/hosted-demo-rate-limit"
        client = TestClient(main.app)
        with patch.object(main.settings, "app_env", "production"), patch.object(main.settings, "demo_mode", True), patch.object(main.settings, "api_auth_token", token), patch.object(main, "hosted_demo_limiter", HostedDemoRateLimiter(limit=1)):
            self.assertEqual(client.post(endpoint).status_code, 401)
            self.assertEqual(client.post(endpoint, headers={**headers, "X-Saathi-Rate-Key": "bad"}).status_code, 400)
            self.assertEqual(client.post(endpoint, headers=headers).json(), {"allowed": True})
            self.assertEqual(client.post(endpoint, headers=headers).json(), {"allowed": False})
            with patch.object(main.settings, "demo_mode", False):
                self.assertEqual(client.post(endpoint, headers=headers).status_code, 503)
        with patch.object(main.settings, "app_env", "development"):
            self.assertEqual(client.post(endpoint, headers=headers).status_code, 503)

    def test_live_weather_opt_in_does_not_enable_other_providers(self):
        from app.orchestrator import Orchestrator
        from app.http_tools import OpenMeteoWeatherTool
        from app.tools import DemoMandiTool, DemoWeatherTool
        with patch.object(main.settings, "demo_mode", True), patch.object(main.settings, "live_weather_in_demo", False), patch.object(main.settings, "live_mandi_in_demo", False):
            self.assertIsInstance(Orchestrator().weather, DemoWeatherTool)
            with patch.object(main.settings, "live_weather_in_demo", True):
                orchestrator = Orchestrator()
                self.assertIsInstance(orchestrator.weather, OpenMeteoWeatherTool)
                self.assertIsInstance(orchestrator.mandi, DemoMandiTool)
                self.assertIsNone(orchestrator.reasoning_router)
