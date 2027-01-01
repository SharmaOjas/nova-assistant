"""Shared pytest fixtures keeping TestClient startup deterministic and offline-safe."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(autouse=True)
def _stub_startup_live_fetches():
    """Prevent scheduler startup catchup from hitting live weather/Yahoo APIs during unit tests."""
    with (
        patch("backend.scheduler.run_weather_alerts", new=AsyncMock(return_value={"status": "skipped", "alerts": 0})),
        patch("backend.scheduler.run_stock_alerts", new=AsyncMock(return_value={"status": "skipped", "alerts": 0})),
        patch("backend.scheduler.run_daily_briefing", new=AsyncMock(return_value={"status": "skipped"})),
    ):
        yield
