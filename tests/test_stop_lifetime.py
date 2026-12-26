"""Exercise the device lifetime on one event loop per test, without a BLE stack."""

import asyncio
import importlib
import sys
from functools import wraps
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest


class BleakError(Exception):
    pass


class Client:
    def __init__(self, disconnected):
        self.disconnected = disconnected
        self.is_connected = True
        self.calls = []

    async def start_notify(self, *args):
        self.calls.append("start")

    async def stop_notify(self, *args):
        self.calls.append("stop")

    async def disconnect(self):
        self.calls.append("disconnect")
        self.drop()

    def drop(self):
        self.is_connected = False
        self.disconnected(self)


@pytest.fixture
def ble():
    # Load only the inner library. Never import the integration or a real backend.
    package = ModuleType("_stop_test")
    package.__path__ = [
        str(Path(__file__).resolve().parents[1] / "custom_components/tuya_ble/tuya_ble")
    ]
    connector = SimpleNamespace(
        BLEAK_BACKOFF_TIME=1,
        BLEAK_RETRY_EXCEPTIONS=(BleakError,),
        BleakClientWithServiceCache=Client,
        BleakError=BleakError,
        BleakNotFoundError=type("NotFound", (BleakError,), {}),
        establish_connection=None,
    )
    modules = {
        package.__name__: package,
        "bleak.backends.device": SimpleNamespace(BLEDevice=object),
        "bleak.backends.scanner": SimpleNamespace(AdvertisementData=object),
        "bleak.exc": SimpleNamespace(BleakDBusError=BleakError),
        "bleak_retry_connector": connector,
        "Crypto.Cipher": SimpleNamespace(AES=None),
    }
    with patch.dict(sys.modules, modules):
        module = importlib.import_module("_stop_test.tuya_ble")
        # Advance the existing delays using loop turns, local to this module.
        module.asyncio = SimpleNamespace(**vars(asyncio))
        module.asyncio.sleep = lambda delay: asyncio.sleep(0)
        yield module


def device(ble, name="synthetic"):
    instance = ble.TuyaBLEDevice(None, SimpleNamespace(name=name, address=name))

    async def setup(*args):
        instance._is_paired = True
        return True

    instance._send_packet_while_connected = setup
    instance._build_pairing_request = lambda: b""
    return instance


def scenario(test):
    @wraps(test)
    def run(*args, **kwargs):
        async def check():
            await test(*args, **kwargs)
            assert asyncio.all_tasks() == {asyncio.current_task()}

        asyncio.run(check())

    return run


async def until(predicate):
    # All waits in these fakes are event-driven. Bound a broken implementation
    # without cancelling the task under test or depending on wall-clock speed.
    for _ in range(50):
        if predicate():
            return
        await asyncio.sleep(0)
    assert predicate()


@scenario
async def test_stop_interrupts_connection_and_drains_without_cancelling_callers(ble):
    dev = device(ble)
    entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    callers = []
    attempts = []

    async def connect(cls, target, name, disconnected, **kwargs):
        attempts.append(name)
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise
        return cls(disconnected)

    async def caller():
        await dev._ensure_connected()
        callers.append(asyncio.current_task().cancelling())
        await finish.wait()

    ble.establish_connection = connect
    finish = asyncio.Event()
    waiting = [asyncio.create_task(caller()) for _ in range(2)]
    await until(entered.is_set)
    first = asyncio.create_task(dev.stop())
    try:
        await until(cancelled.is_set)
        second = asyncio.create_task(dev.stop())
        await asyncio.sleep(0)
        assert not first.done() and not second.done()
    finally:
        release.set()
    await until(lambda: first.done() and second.done())
    await asyncio.gather(first, second)
    await until(lambda: len(callers) == 2)
    assert callers == [0, 0]
    finish.set()
    await asyncio.gather(*waiting)
    await dev._ensure_connected()
    await dev._reconnect()
    assert attempts == ["synthetic"]
    assert not ble.global_connect_lock.locked()
    assert not dev._connect_lock.locked()


@scenario
async def test_stop_while_another_device_owns_global_lock(ble):
    owner, waiter = device(ble, "owner"), device(ble, "waiter")
    release = asyncio.Event()
    attempts = []

    async def connect(cls, target, name, disconnected, **kwargs):
        attempts.append(name)
        await release.wait()
        return cls(disconnected)

    ble.establish_connection = connect
    active = asyncio.create_task(owner._ensure_connected())
    await until(ble.global_connect_lock.locked)
    queued = asyncio.create_task(waiter._ensure_connected())
    await until(waiter._connect_lock.locked)
    await asyncio.sleep(0)
    stop = asyncio.create_task(waiter.stop())
    try:
        await until(stop.done)
        await stop
        assert not active.done() and not active.cancelling()
        assert ble.global_connect_lock.locked()
    finally:
        release.set()
    await asyncio.gather(active, queued)
    assert attempts == ["owner"]
    assert owner._is_paired
    await owner.stop()


@pytest.mark.parametrize("late_error", [False, True], ids=["live-client", "error"])
@scenario
async def test_connector_suppresses_cancellation_during_stop(ble, late_error):
    dev = device(ble)
    client = Client(dev._disconnected)
    entered, release = asyncio.Event(), asyncio.Event()
    attempts = []

    async def connect(*args, **kwargs):
        attempts.append(1)
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            if late_error:
                raise BleakError()
        return client

    ble.establish_connection = connect
    caller = asyncio.create_task(dev._ensure_connected())
    await until(entered.is_set)
    stop = asyncio.create_task(dev.stop())
    try:
        await until(stop.done)
    finally:
        release.set()
    await asyncio.gather(stop, caller)
    assert len(attempts) == 1
    assert client.calls == ([] if late_error else ["disconnect"])
    assert dev._client is None and not dev._is_paired


@pytest.mark.parametrize("stage", ["connect", "notify", "info", "pair"])
@pytest.mark.parametrize("shutdown", [False, True], ids=["caller-cancel", "stop"])
@scenario
async def test_cancellation_during_setup(ble, stage, shutdown):
    dev = device(ble)
    entered, release = asyncio.Event(), asyncio.Event()
    attempts = []
    client = Client(dev._disconnected)

    async def pause(point):
        if stage == point and not entered.is_set():
            entered.set()
            await release.wait()

    async def connect(*args, **kwargs):
        attempts.append("connect")
        await pause("connect")
        return client

    async def notify(*args):
        client.calls.append("start")
        await pause("notify")

    steps = iter(["info", "pair"])

    async def setup(*args):
        await pause(next(steps, None))
        return True

    ble.establish_connection = connect
    client.start_notify = notify
    dev._send_packet_while_connected = setup
    caller = asyncio.create_task(dev._ensure_connected())
    await until(entered.is_set)
    try:
        if shutdown:
            stop = asyncio.create_task(dev.stop())
            await until(stop.done)
            await stop
            await caller
        else:
            caller.cancel()
            await until(caller.done)
            with pytest.raises(asyncio.CancelledError):
                await caller
    finally:
        release.set()
    assert attempts == ["connect"]
    assert dev._client is None and not dev._is_paired
    assert not dev._connect_lock.locked() and not ble.global_connect_lock.locked()
    if stage == "connect":
        assert client.calls == []
    elif stage == "notify":
        assert client.calls == ["start", "disconnect"]
    else:
        assert client.calls == ["start", "stop", "disconnect"]


@scenario
async def test_disconnect_reconnect_backoff_is_drained(ble):
    dev = device(ble)
    old = dev._client = Client(dev._disconnected)
    dev._is_paired = True
    backoff, release, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
    attempts = []

    async def connect(*args, **kwargs):
        attempts.append(1)
        raise BleakError()

    async def sleep(delay):
        if delay != ble.BLEAK_BACKOFF_TIME:
            return await asyncio.sleep(0)
        backoff.set()
        try:
            await release.wait()
        finally:
            drained.set()

    ble.establish_connection = connect
    ble.asyncio.sleep = sleep
    old.drop()
    await until(backoff.is_set)
    before = len(attempts)
    try:
        await dev.stop()
        assert drained.is_set()
    finally:
        release.set()
    old.drop()
    await asyncio.sleep(0)
    assert len(attempts) == before > 0


@scenario
async def test_failed_setup_and_late_disconnect_do_not_displace_new_client(ble):
    dev = device(ble)
    failed, live = Client(dev._disconnected), Client(dev._disconnected)
    clients = iter([failed, live])

    async def connect(*args, **kwargs):
        return next(clients)

    async def fail(*args):
        raise BleakError()

    ble.establish_connection = connect
    failed.start_notify = fail
    await dev._ensure_connected()
    assert failed.calls == ["disconnect"]
    failed.drop()
    assert dev._client is live and dev._is_paired
    await dev.stop()
    assert live.calls == ["start", "stop", "disconnect"]


@scenario
async def test_cancelled_stop_and_disconnect_callback_race(ble):
    dev = device(ble)
    client = dev._client = Client(dev._disconnected)
    dev._is_paired = True
    dev._current_seq_num = 42
    entered, release = asyncio.Event(), asyncio.Event()
    callbacks = []
    dev.register_disconnected_callback(lambda: callbacks.append("down"))

    async def stop_notify(*args):
        client.calls.append("stop")
        entered.set()
        await release.wait()

    client.stop_notify = stop_notify
    first = asyncio.create_task(dev.stop())
    await until(entered.is_set)
    first.cancel()
    second = asyncio.create_task(dev.stop())
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    client.drop()
    await dev.stop()
    assert client.calls == ["stop", "disconnect"]
    assert callbacks == ["down"]
    assert dev._client is None and not dev._is_paired
    assert dev._current_seq_num == 1


@scenario
async def test_disconnect_even_if_stop_notify_fails(ble):
    dev = device(ble)
    client = dev._client = Client(dev._disconnected)
    dev._is_paired = True
    dev._current_seq_num = 42

    async def fail(*args):
        raise BleakError()

    client.stop_notify = fail
    with pytest.raises(BleakError):
        await dev.stop()
    await dev.stop()
    assert client.calls == ["disconnect"]
    assert dev._client is None and not dev._is_paired
    assert dev._current_seq_num == 1


@scenario
async def test_stop_and_caller_cancellation_during_reconnect(ble):
    dev = device(ble)
    entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cancelled = []

    async def connect(*args, **kwargs):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            draining.set()
            await release.wait()
            cancelled.append("drained")
            raise

    ble.establish_connection = connect
    caller = asyncio.create_task(dev._reconnect())
    await until(entered.is_set)
    stop = asyncio.create_task(dev.stop())
    try:
        await until(draining.is_set)
        caller.cancel()
        await asyncio.sleep(0)
        assert not stop.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    await stop
    assert cancelled == ["drained"]
    assert not ble.global_connect_lock.locked()


@scenario
async def test_stop_during_failed_attempt_cleanup(ble):
    dev = device(ble)
    client = Client(dev._disconnected)
    closing, release = asyncio.Event(), asyncio.Event()

    async def connect(*args, **kwargs):
        return client

    async def fail(*args):
        raise BleakError()

    async def disconnect():
        closing.set()
        await release.wait()
        await dev.stop()  # Reentrant shutdown must not join this cleanup.
        client.drop()
        raise BleakError()

    ble.establish_connection = connect
    client.start_notify = fail
    client.disconnect = disconnect
    caller = asyncio.create_task(dev._ensure_connected())
    await until(closing.is_set)
    stop = asyncio.create_task(dev.stop())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not stop.done()
    release.set()
    await asyncio.gather(caller, stop)
    assert not client.is_connected and dev._client is None


@scenario
async def test_disconnect_during_stop_notify(ble):
    dev = device(ble)
    client = dev._client = Client(dev._disconnected)
    dev._is_paired = True
    callbacks = []
    dev.register_disconnected_callback(lambda: callbacks.append("down"))

    async def drop(*args):
        client.drop()
        await asyncio.sleep(0)
        client.drop()

    client.stop_notify = drop
    await dev.stop()
    assert callbacks == ["down"]
    assert dev._client is None and not dev._is_paired


@scenario
async def test_stop_before_scheduled_reconnect_starts(ble):
    dev = device(ble)
    client = dev._client = Client(dev._disconnected)
    dev._is_paired = True
    attempts = []

    async def connect(cls, target, name, disconnected, **kwargs):
        attempts.append(name)
        return cls(disconnected)

    ble.establish_connection = connect
    client.drop()
    await dev.stop()
    client.drop()
    await dev._ensure_connected()
    assert attempts == []


@scenario
async def test_unexpected_disconnect_can_still_recover_after_backoff(ble):
    dev = device(ble)
    old = dev._client = Client(dev._disconnected)
    dev._is_paired = True
    recovered = asyncio.Event()
    dev.register_connected_callback(recovered.set)
    backoffs = []

    async def connect(cls, target, name, disconnected, **kwargs):
        if not backoffs:
            raise BleakError()
        return cls(disconnected)

    async def sleep(delay):
        if delay == ble.BLEAK_BACKOFF_TIME:
            backoffs.append(delay)
        await asyncio.sleep(0)

    ble.establish_connection = connect
    ble.asyncio.sleep = sleep
    old.drop()
    await until(recovered.is_set)
    old.drop()
    assert backoffs == [ble.BLEAK_BACKOFF_TIME]
    assert dev._client is not old and dev._is_paired
    await dev.stop()
