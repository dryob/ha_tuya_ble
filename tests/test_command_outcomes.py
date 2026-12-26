"""Offline protocol tests with synthetic packets and an inert GATT client."""

import asyncio
import importlib
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch


VALUE_8 = bytes.fromhex("01 02 04 00 00 00 08")
BOOL_ON = bytes.fromhex("02 01 01 01")


class CommandOutcomes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Load only the inner protocol library, without HA, BLE or encryption.
        package = ModuleType("_command_test")
        root = Path(__file__).resolve().parents[1]
        package.__path__ = [str(root / "custom_components/tuya_ble/tuya_ble")]
        error = type("BleakError", (Exception,), {})
        modules = {
            package.__name__: package,
            "bleak.backends.device": SimpleNamespace(BLEDevice=object),
            "bleak.backends.scanner": SimpleNamespace(AdvertisementData=object),
            "bleak.exc": SimpleNamespace(BleakDBusError=type("DBus", (error,), {})),
            "bleak_retry_connector": SimpleNamespace(
                BLEAK_BACKOFF_TIME=0,
                BLEAK_RETRY_EXCEPTIONS=(error,),
                BleakClientWithServiceCache=object,
                BleakError=error,
                BleakNotFoundError=type("NotFound", (error,), {}),
                establish_connection=None,
            ),
            "Crypto.Cipher": SimpleNamespace(AES=None),
        }
        with patch.dict(sys.modules, modules):
            self.ble = importlib.import_module("_command_test.tuya_ble")

        self.ble.RESPONSE_WAIT_TIMEOUT = 0
        self.code = self.ble.TuyaBLECode
        self.kind = self.ble.TuyaBLEDataPointType
        self.dev = self.ble.TuyaBLEDevice(None, SimpleNamespace(address="synthetic"))
        self.dev._protocol_version = 3
        self.dev._is_paired = True
        self.write = AsyncMock()
        self.dev._client = SimpleNamespace(
            is_connected=True,
            write_gatt_char=self.write,
            stop_notify=AsyncMock(),
            disconnect=AsyncMock(),
        )
        self.dev._build_pairing_request = lambda: b""
        self.dev._build_packets = lambda seq, code, data, reply: [
            (seq, code, bytes(data), reply)
        ]
        self.points = self.dev.datapoints
        self.dp = self.points.get_or_create(1, self.kind.DT_VALUE, 0)
        self.points._update_from_device(1, 10, 3, self.kind.DT_VALUE, 5)

    def ack(self, characteristic, packet, response, *, data=b"\x00"):
        seq, code, _, _ = packet
        self.dev._handle_command_or_response(90, seq, code, data)

    def state(self):
        dp = self.dp
        return (dp.value, dp.changed_by_device, dp.timestamp, dp.flags)

    def last_payload(self):
        _, packet, _ = self.write.await_args.args
        return packet[2]

    async def test_missing_response_fails_public_commands(self):
        for command in (self.dev.update, self.dev.pair):
            with self.subTest(command=command.__name__):
                with self.assertRaises(asyncio.TimeoutError):
                    await command()
                self.assertFalse(self.dev._input_expected_responses)

    async def test_setup_can_still_retry_on_false(self):
        result = await self.dev._send_packet_while_connected(
            self.code.FUN_SENDER_DEVICE_INFO, b"", 0, True
        )
        self.assertIs(result, False)
        self.assertFalse(self.dev._input_expected_responses)

    async def test_false_is_a_timeout_only_when_a_response_is_required(self):
        self.dev._send_packet_while_connected = AsyncMock(return_value=False)
        await self.dev._send_packet(
            self.code.FUN_SENDER_DEVICE_STATUS, b"", wait_for_response=False
        )
        with self.assertRaises(asyncio.TimeoutError):
            await self.dp.set_value(8)
        self.assertEqual(self.state(), (5, True, 10, 3))

    async def test_timeout_does_not_publish_or_replay_write(self):
        with self.assertRaises(asyncio.TimeoutError):
            await self.dp.set_value(8)
        self.assertEqual(self.state(), (5, True, 10, 3))
        self.assertFalse(self.dev._input_expected_responses)
        self.write.assert_awaited_once()

    async def test_notification_survives_timeout_and_late_ack(self):
        def notify(*args):
            self.dev._parse_datapoints_v3(20, 7, VALUE_8, 0)

        self.write.side_effect = notify
        with self.assertRaises(asyncio.TimeoutError):
            await self.dp.set_value(7)
        self.assertEqual(self.state(), (8, True, 20, 7))
        self.ack(*self.write.await_args.args)
        self.assertEqual(self.state(), (8, True, 20, 7))

    async def test_publish_only_after_ack(self):
        observed = []

        def confirm(*args):
            observed.append(self.state())
            self.ack(*args)

        self.write.side_effect = confirm
        await self.dp.set_value("8")
        self.assertEqual(observed, [(5, True, 10, 3)])
        self.assertEqual(self.state(), (8, False, 10, 3))
        self.assertEqual(self.last_payload(), VALUE_8)

    async def test_notification_wins_even_if_ack_arrives_later(self):
        received = []
        self.dev.register_callback(lambda points: received.append(self.state()))

        def notify_then_confirm(*args):
            self.dev._parse_datapoints_v3(20, 7, VALUE_8, 0)
            self.ack(*args)

        self.write.side_effect = notify_then_confirm
        await self.dp.set_value(8)
        self.assertEqual(received, [(8, True, 20, 7)])
        self.assertEqual(self.state(), received[0])

    async def test_failed_nested_batch_keeps_notification_and_drops_writes(self):
        other = self.points.get_or_create(2, self.kind.DT_BOOL, False)
        self.points.begin_update()
        self.points.begin_update()
        await self.dp.set_value(7)
        await other.set_value(True)
        await self.dp.set_value(8)
        await self.points.end_update()
        self.write.assert_not_awaited()
        self.assertEqual(self.state(), (5, True, 10, 3))
        self.assertIs(other.value, False)

        def notify(*args):
            self.points._update_from_device(1, 20, 7, self.kind.DT_VALUE, 9)

        self.write.side_effect = notify
        with self.assertRaises(asyncio.TimeoutError):
            await self.points.end_update()
        self.assertEqual(self.state(), (9, True, 20, 7))
        self.assertIs(other.value, False)
        self.assertEqual(self.last_payload(), BOOL_ON + VALUE_8)

        self.write.side_effect = self.ack
        self.points.begin_update()
        await other.set_value(True)
        await self.points.end_update()
        self.assertIs(other.value, True)
        self.assertEqual(self.last_payload(), BOOL_ON)

    async def test_batch_ack_only_publishes_points_without_newer_notifications(self):
        other = self.points.get_or_create(2, self.kind.DT_BOOL, False)
        self.points.begin_update()
        await self.dp.set_value(8)
        await other.set_value(True)
        self.points._update_from_device(1, 20, 7, self.kind.DT_VALUE, 9)
        self.write.side_effect = self.ack
        await self.points.end_update()
        self.assertEqual(self.state(), (9, True, 20, 7))
        self.assertIs(other.value, True)
        self.assertEqual(self.last_payload(), VALUE_8 + BOOL_ON)

    async def test_rejected_write_raises_device_error_without_publishing(self):
        self.write.side_effect = lambda *args: self.ack(*args, data=b"\x01")
        with self.assertRaises(self.ble.TuyaBLEDeviceError):
            await self.dp.set_value(8)
        self.assertFalse(self.dev._input_expected_responses)
        self.assertEqual(self.state(), (5, True, 10, 3))

    async def test_empty_ack_still_confirms_write(self):
        self.write.side_effect = lambda *args: self.ack(*args, data=b"")
        await self.dp.set_value(8)
        self.assertEqual(self.state(), (8, False, 10, 3))

    async def test_transport_exception_propagates_without_publishing(self):
        self.dev._int_send_packet_while_connected = AsyncMock(
            side_effect=OSError("send")
        )
        with self.assertRaisesRegex(OSError, "send"):
            await self.dp.set_value(8)
        self.assertEqual(self.state(), (5, True, 10, 3))
        self.assertFalse(self.dev._input_expected_responses)

    async def test_cancel_during_write_propagates_without_disconnect_or_retry(self):
        async def hold(*args):
            await asyncio.Event().wait()

        self.write.side_effect = hold
        self.dev._reconnect_loop = AsyncMock()
        self.dev._reconnect = AsyncMock()
        pending = asyncio.create_task(self.dp.set_value(8))
        await asyncio.sleep(0)
        self.write.assert_awaited_once()
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(self.dev._is_paired)
        self.dev._reconnect_loop.assert_not_called()
        self.dev._reconnect.assert_not_called()
        self.assertFalse(self.dev._input_expected_responses)
        self.assertEqual(self.state(), (5, True, 10, 3))

    async def test_cancel_wait_then_late_response(self):
        self.ble.RESPONSE_WAIT_TIMEOUT = 60
        pending = asyncio.create_task(self.dp.set_value(8))
        await asyncio.sleep(0)
        self.write.assert_awaited_once()
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertFalse(self.dev._input_expected_responses)
        self.ack(*self.write.await_args.args)
        self.assertEqual(self.state(), (5, True, 10, 3))

    async def test_out_of_order_acks_cannot_overwrite_newer_success(self):
        self.ble.RESPONSE_WAIT_TIMEOUT = 60
        first = asyncio.create_task(self.dp.set_value(7))
        await asyncio.sleep(0)
        second = asyncio.create_task(self.dp.set_value(8))
        await asyncio.sleep(0)
        self.assertEqual(self.state(), (5, True, 10, 3))
        self.ack(*self.write.await_args_list[1].args)
        await second
        self.ack(*self.write.await_args_list[0].args)
        await first
        self.assertEqual(self.state(), (8, False, 10, 3))

    async def test_stop_during_connect_or_before_send_is_a_noop(self):
        self.dev._ensure_connected = self.dev.stop
        await self.dp.set_value(8)
        await self.dp.set_value(9)
        self.write.assert_not_awaited()
        self.assertEqual(self.state(), (5, True, 10, 3))

    async def test_response_needs_no_ack(self):
        await self.dev._send_response(self.code.FUN_RECEIVE_DP, b"", 23)
        self.write.assert_awaited_once()
        self.assertEqual(self.write.await_args.args[1][3], 23)
        self.assertFalse(self.dev._input_expected_responses)
