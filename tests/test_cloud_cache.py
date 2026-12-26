"""Exercise config-flow cache handling with synthetic options and inert imports."""

import sys
import unittest
from collections import namedtuple
from enum import Enum
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Final
from unittest.mock import AsyncMock, Mock, patch


class AuthType(Enum):
    CUSTOM = 0


Fields = namedtuple(
    "Fields",
    "uuid local_key device_id category product_id "
    "device_name product_model product_name",
)
LOGIN = {
    "endpoint": "test",
    "access_id": "test-id",
    "access_secret": "test-secret",
    "auth_type": AuthType.CUSTOM.value,
    "username": "test-user",
    "password": "test-password",
    "country_code": "test-country",
    "tuya_app_type": "",
}


def device(label):
    return {"address": label, **{key: f"{label}-{key}" for key in Fields._fields}}


class CloudCacheTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Load cloud.py and its constants without running either package initializer.
        package = ModuleType("_cloud_test")
        package.__path__ = [
            str(Path(__file__).resolve().parents[1] / "custom_components/tuya_ble")
        ]
        modules = {
            package.__name__: package,
            "_cloud_test.tuya_ble": SimpleNamespace(
                AbstaractTuyaBLEDeviceManager=object,
                TuyaBLEDevice=object,
                TuyaBLEDeviceCredentials=Fields,
            ),
            "typing_extensions": SimpleNamespace(Final=Final),
            "homeassistant.const": SimpleNamespace(
                CONF_ADDRESS="address", CONF_DEVICE_ID="device_id"
            ),
            "homeassistant.core": SimpleNamespace(HomeAssistant=object),
            "homeassistant.helpers.entity": SimpleNamespace(
                DeviceInfo=object, EntityDescription=object
            ),
            "homeassistant.helpers.update_coordinator": SimpleNamespace(
                CoordinatorEntity=object, DataUpdateCoordinator=object
            ),
            "tuya_iot": SimpleNamespace(
                TuyaOpenAPI=Mock(),
                AuthType=AuthType,
                TuyaOpenMQ=object,
                TuyaDeviceManager=object,
                TuyaCloudOpenAPIEndpoint=SimpleNamespace(
                    AMERICA="a", EUROPE="e", CHINA="c", INDIA="i"
                ),
            ),
        }
        self.enterContext(patch.dict(sys.modules, modules))
        self.cloud = import_module("_cloud_test.cloud")
        self.hass = SimpleNamespace(
            async_add_executor_job=AsyncMock(
                side_effect=lambda job, username, *args: {"success": bool(username)}
            )
        )
        self.manager = self.cloud.HASSTuyaBLEDeviceManager(self.hass, {})
        self.key = self.manager._get_cache_key(LOGIN)

    def seed_cache(self, devices):
        # Simulate a cache populated from all of device A's options.
        mixed = {**LOGIN, **device("A"), "extra": "A-only"}
        item = self.cloud.TuyaCloudCacheItem(None, mixed, devices)
        self.cloud._cache[self.key] = item

    async def test_build_cache_separates_entries_and_skips_manual_options(self):
        other = {**LOGIN, "username": "other"}
        entries = {
            "tuya": [SimpleNamespace(data={**other, "extra": "unused"})],
            "tuya_ble": [
                SimpleNamespace(options={**LOGIN, **device("A")}),
                SimpleNamespace(options=device("manual")),
            ],
        }
        self.hass.config_entries = SimpleNamespace(async_entries=entries.get)
        self.manager._fill_cache_item = AsyncMock()
        await self.manager.build_cache()

        self.assertEqual(self.cloud._cache[self.key].login, LOGIN)
        other_key = self.manager._get_cache_key(other)
        self.assertEqual(self.cloud._cache[other_key].login, other)
        self.assertEqual(self.cloud.TuyaOpenAPI.call_count, 2)

    async def test_login_and_refresh_snapshot_only_shared_fields(self):
        for label in ("A", "B"):
            self.manager.data.update(LOGIN, **device(label))
            self.manager.data["auth_type"] = AuthType.CUSTOM
            await self.manager.login(add_to_cache=True)
            self.manager.data.clear()
            self.assertEqual(self.cloud._cache[self.key].login, LOGIN)

    async def test_login_prefill_and_second_device_selection(self):
        self.seed_cache({"A": device("A"), "B": device("B")})
        self.manager.get_login_from_cache()
        self.assertEqual(self.manager.data, LOGIN)

        selected = await self.manager.get_device_credentials("B", save_data=True)
        self.assertEqual(selected.device_id, "B-device_id")
        self.assertEqual(self.manager.data, {**LOGIN, **device("B")})

    async def test_discovery_does_not_fill_missing_fields_from_cached_options(self):
        partial = {"address": "B", "uuid": "B-uuid"}
        self.seed_cache({"B": partial})
        await self.manager.get_device_credentials("B", save_data=True)
        self.assertEqual(self.manager.data, {**LOGIN, **partial})

    async def test_switch_address_ignores_previous_complete_fields(self):
        self.seed_cache({"B": device("B")})
        first = {**LOGIN, **device("A")}
        self.manager.data.update(first)
        preview = await self.manager.get_device_credentials("B")
        self.assertEqual(preview.device_id, "B-device_id")
        self.assertEqual(self.manager.data, first)

        await self.manager.get_device_credentials("B", save_data=True)
        self.assertEqual(self.manager.data, {**LOGIN, **device("B")})

    async def test_missing_device_cannot_reuse_previous_fields_on_retry(self):
        self.seed_cache({"A": device("A")})
        self.manager.data.update(LOGIN, **device("A"))
        result = await self.manager.get_device_credentials("B", save_data=True)
        self.assertIsNone(result)
        # The flow records the selected address even when the lookup fails.
        self.manager.data["address"] = "B"
        self.assertIsNone(await self.manager.get_device_credentials("B"))
        self.assertEqual(self.manager.data, {**LOGIN, "address": "B"})

    async def test_manual_options_work_without_login(self):
        manual = device("02:00:00:00:00:AB")
        self.manager.data.update(manual)
        result = await self.manager.get_device_credentials(
            manual["address"].lower(), save_data=True
        )
        self.assertEqual({"address": manual["address"], **result._asdict()}, manual)
        self.assertEqual(self.manager.data, manual)
        self.cloud.TuyaOpenAPI.assert_not_called()

    async def test_missing_device_does_not_consume_manual_options(self):
        manual = device("A")
        self.manager.data.update(manual)
        result = await self.manager.get_device_credentials("B", save_data=True)
        self.assertIsNone(result)
        self.assertEqual(self.manager.data, manual)
        self.cloud.TuyaOpenAPI.assert_not_called()


if __name__ == "__main__":
    unittest.main()
