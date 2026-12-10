"""Tests for the /api/info WebAPI.

GET /api/info/sw_version  reports settings.SW_VERSION with the same
{Success, State, ErrorCode, Message, ...} envelope the /api/led routes use.

The tests call the route handler directly (no httpx dependency), in the same
style as test_led_router.py. The handler reads settings at request time, so
monkeypatching SW_VERSION exercises the value without touching config.ini.
"""

import asyncio

import pytest

from config import settings
from routers.info import get_sw_version, router


def get_version():
    return asyncio.run(get_sw_version())


def test_get_sw_version_returns_configured_version(monkeypatch):
    monkeypatch.setattr(settings, 'SW_VERSION', 'vTEST.1.2.3')

    assert get_version() == {
        'Success': True,
        'State': 'OK',
        'ErrorCode': 0,
        'Message': '',
        'SW_VERSION': 'vTEST.1.2.3',
    }


@pytest.mark.parametrize('device_type', [0, 1])
def test_get_sw_version_available_in_both_device_modes(monkeypatch, device_type):
    monkeypatch.setattr(settings, 'DEVICE_TYPE', device_type)
    monkeypatch.setattr(settings, 'SW_VERSION', 'vTEST.4.5.6')

    assert get_version()['SW_VERSION'] == 'vTEST.4.5.6'


def test_sw_version_route_is_a_get_on_api_info_sw_version():
    matches = [
        route for route in router.routes
        if route.path == '/api/info/sw_version' and 'GET' in route.methods
    ]

    assert len(matches) == 1
    assert matches[0].endpoint is get_sw_version
    assert router.prefix == '/api/info'
