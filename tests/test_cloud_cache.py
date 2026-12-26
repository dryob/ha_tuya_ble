"""Exercise config-flow cache handling with synthetic options and inert imports."""

import sys
import unittest
from collections import namedtuple
from enum import Enum
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Final
from unittest.mock import AsyncMock, Mock, call, patch


class AuthType(Enum):
    CUSTOM = 0
    SMART_HOME = 1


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


class CloudTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Load cloud.py and its constants without running either package initializer.
        package = ModuleType("_cloud_test")
        package.__path__ = [
            str(Path(__file__).resolve().parents[1] / "custom_components/tuya_ble")
        ]
        modules = {
            package.__name__: package,
            "_cloud_test.tuya_ble": SimpleNamespace(
                SERVICE_UUID="test-service",
                AbstaractTuyaBLEDeviceManager=object,
                TuyaBLEDataPoint=object,
                TuyaBLEDevice=object,
                TuyaBLEDeviceCredentials=Fields,
            ),
            "typing_extensions": SimpleNamespace(Final=Final),
            "homeassistant.const": SimpleNamespace(
                CONF_ADDRESS="address", CONF_DEVICE_ID="device_id"
            ),
            "homeassistant.core": SimpleNamespace(
                HomeAssistant=object, CALLBACK_TYPE=object, callback=lambda fn: fn
            ),
            "homeassistant.helpers": SimpleNamespace(device_registry=object),
            "homeassistant.helpers.entity": SimpleNamespace(
                DeviceInfo=object, EntityDescription=object, generate_entity_id=object
            ),
            "homeassistant.helpers.event": SimpleNamespace(async_call_later=object),
            "homeassistant.helpers.update_coordinator": SimpleNamespace(
                CoordinatorEntity=object, DataUpdateCoordinator=list
            ),
            "home_assistant_bluetooth": SimpleNamespace(
                BluetoothServiceInfoBleak=object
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
        self.api = self.cloud.TuyaOpenAPI.return_value
        self.api.connect.side_effect = lambda username, *args: {"success": bool(username)}
        self.hass = SimpleNamespace(
            async_add_executor_job=AsyncMock(side_effect=lambda job, *args: job(*args))
        )


class CloudCacheTest(CloudTestCase):
    def setUp(self):
        super().setUp()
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


class FakeConfigFlow:
    def __init_subclass__(cls, *, domain):
        pass

    def _async_current_ids(self):
        return set()

    async def async_set_unique_id(self, unique_id, **kwargs):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        pass

    def async_show_menu(self, **kwargs):
        return {"type": "menu", **kwargs}

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    def async_create_entry(self, **kwargs):
        return {"type": "create_entry", **kwargs}


class CloudConfigFlowTest(CloudTestCase):
    address = "02:00:00:00:00:AB"
    cloud_device = {
        "id": "test-device",
        "uuid": "test-uuid",
        "local_key": "test-key",
        "category": "test-category",
        "product_id": "test-product",
        "name": "Test sensor",
        "model": "test-model",
        "product_name": "test-name",
    }

    def setUp(self):
        super().setUp()
        discovery = SimpleNamespace(
            address=self.address,
            service_data={"test-service": b""},
            device=SimpleNamespace(name="BLE sensor"),
        )
        modules = {
            "voluptuous": SimpleNamespace(
                Schema=lambda schema: schema,
                Required=lambda key, default: key,
                In=lambda choices: choices,
            ),
            "homeassistant.config_entries": SimpleNamespace(
                ConfigEntry=object,
                ConfigFlow=FakeConfigFlow,
                OptionsFlowWithConfigEntry=object,
                ConfigFlowResult=dict,
            ),
            "homeassistant.data_entry_flow": SimpleNamespace(FlowHandler=object),
            "homeassistant.components.bluetooth": SimpleNamespace(
                BluetoothServiceInfoBleak=object,
                async_discovered_service_info=lambda hass: [discovery],
            ),
        }
        self.enterContext(patch.dict(sys.modules, modules))
        self.flow = import_module("_cloud_test.config_flow").TuyaBLEConfigFlow()
        self.flow.hass = self.hass
        self.hass.config = SimpleNamespace(country=None)
        self.hass.config_entries = SimpleNamespace(async_entries=lambda domain: [])
        self.api.token_info.uid = "test-user"
        self.devices_url = self.cloud.TUYA_API_DEVICES_URL % "test-user"
        self.factory_url = self.cloud.TUYA_API_FACTORY_INFO_URL % "test-device"
        self.devices = []
        self.factory_info = {"mac": "0200000000ab"}
        self.api.get.side_effect = {
            self.devices_url: {"success": True, "result": self.devices},
            self.factory_url: {"success": True, "result": [self.factory_info]},
        }.__getitem__

    async def login_and_select(self):
        self.assertFalse(self.cloud._cache)
        menu = await self.flow.async_step_user()
        self.assertIn("login", menu["menu_options"])
        login = await self.flow.async_step_login()
        self.assertEqual(login["step_id"], "login")
        form = await self.flow.async_step_login(
            {
                "country_code": "Japan",
                "access_id": LOGIN["access_id"],
                "access_secret": LOGIN["access_secret"],
                "username": LOGIN["username"],
                "password": LOGIN["password"],
            }
        )
        self.assertEqual(form["step_id"], "device")
        self.assertIn(self.address, form["data_schema"]["address"])
        return await self.flow.async_step_device({"address": self.address})

    async def test_registered_device_creates_entry_on_first_selection(self):
        self.devices.append(self.cloud_device)
        result = await self.login_and_select()

        self.assertEqual(result["type"], "create_entry", result.get("errors"))
        self.assertEqual(result["data"], {"address": self.address})
        self.assertEqual(result["options"]["device_id"], "test-device")
        self.assertEqual(result["options"]["local_key"], "test-key")
        self.api.connect.assert_called_once()
        self.assertEqual(
            self.api.get.call_args_list, [call(self.devices_url), call(self.factory_url)]
        )

    async def test_other_device_does_not_match_or_trigger_another_load(self):
        self.devices.append(self.cloud_device)
        self.factory_info["mac"] = "0200000000cd"
        result = await self.login_and_select()

        self.assertEqual(result["step_id"], "device")
        self.assertEqual(result["errors"], {"base": "device_not_registered"})
        self.assertEqual(
            self.api.get.call_args_list, [call(self.devices_url), call(self.factory_url)]
        )

    async def test_failed_list_request_can_be_retried_on_next_lookup(self):
        self.api.get.side_effect = [
            {"success": False},
            {"success": True, "result": [self.cloud_device]},
            {"success": True, "result": [self.factory_info]},
        ]
        result = await self.login_and_select()

        self.assertEqual(result["type"], "create_entry")
        self.api.connect.assert_called_once()
        self.assertEqual(
            self.api.get.call_args_list,
            [call(self.devices_url), call(self.devices_url), call(self.factory_url)],
        )

    async def test_empty_list_reports_unregistered_and_retry_refreshes(self):
        result = await self.login_and_select()

        self.assertEqual(result["step_id"], "device")
        self.assertEqual(result["errors"], {"base": "device_not_registered"})
        self.api.get.assert_called_once_with(self.devices_url)

        self.devices.append(self.cloud_device)
        retry = await self.flow.async_step_device({"address": self.address})
        self.assertEqual(retry["type"], "create_entry")
        self.assertEqual(retry["options"]["device_id"], "test-device")
        self.assertEqual(
            self.api.get.call_args_list,
            [call(self.devices_url), call(self.devices_url), call(self.factory_url)],
        )


if __name__ == "__main__":
    unittest.main()
