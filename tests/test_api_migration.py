"""Exercise the integration against the real aiobmsble 1.x and HA APIs."""

import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiobmsble import BMSConfig, BMSConnectionError, BMSProblem, PrbType, TSKind, TempSensor
from aiobmsble.bms.seplos_bms import BMS as SeplosV3BMS
from aiobmsble.bms.seplos_v2_bms import BMS as SeplosV2BMS
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest

from custom_components.seplos_bms import _resolve_bms_class
from custom_components.seplos_bms.binary_sensor import BINARY_SENSORS, SeplosBMSBinarySensor
from custom_components.seplos_bms.button import SeplosBMSZeroCalibrationButton
from custom_components.seplos_bms.config_flow import SeplosBMSConfigFlow, async_identify_seplos
from custom_components.seplos_bms.coordinator import SeplosBMSCoordinator
from custom_components.seplos_bms.sensor import SENSORS, SeplosBMSSensor
from custom_components.seplos_bms.switch import MOSFET_SWITCHES, SeplosBMSSwitch

ADDRESS = "AA:BB:CC:DD:EE:FF"


@pytest.fixture
async def make_coordinator(monkeypatch, tmp_path):
    """Use actual BMS classes and HA coordinator, with Bluetooth discovery mocked."""
    hass = HomeAssistant(str(tmp_path))
    monkeypatch.setattr(
        "custom_components.seplos_bms.coordinator.async_last_service_info",
        lambda *args, **kwargs: None,
    )

    def create(bms_class=SeplosV3BMS):
        device = BLEDevice(ADDRESS, "SP00B", {"path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF", "props": {}})
        bms = bms_class(device, config=BMSConfig(keep_alive=True))
        entry = SimpleNamespace(data={}, options={}, title="Seplos", async_on_unload=Mock())
        return SeplosBMSCoordinator(hass, device, bms, entry)

    return create


@pytest.mark.parametrize("module", [
    "config_flow", "coordinator", "sensor", "binary_sensor", "button", "number", "select", "switch",
])
def test_platforms_import(module):
    """A removed library symbol must not prevent the config flow from loading."""
    importlib.import_module(f"custom_components.seplos_bms.{module}")


@pytest.mark.parametrize("bms_class,name", [(SeplosV2BMS, "BP01"), (SeplosV3BMS, "SP00B")])
async def test_real_discovery(bms_class, name):
    advertisement = AdvertisementData(
        local_name=name, manufacturer_data={}, service_data={},
        service_uuids=list(bms_class.GATT.services), tx_power=None, rssi=-60, platform_data=(),
    )
    discovery = SimpleNamespace(
        advertisement=advertisement, address=ADDRESS, name="unmatched",
        service_uuids=[],
    )
    assert await async_identify_seplos(discovery) == (True, bms_class.__module__)


@pytest.mark.parametrize("bms_class", [SeplosV2BMS, SeplosV3BMS])
@pytest.mark.parametrize("full_path", [True, False])
async def test_saved_config_type_resolves(bms_class, full_path):
    """Existing full module paths and new short names resolve to the real classes."""
    stored_type = bms_class.__module__ if full_path else bms_class.bms_type()
    entry = SimpleNamespace(data={"type": stored_type})
    device = BLEDevice(ADDRESS, "Seplos", None)
    assert await _resolve_bms_class(entry, device, None) is bms_class


def test_options_flow_creation():
    """HA owns the read-only config_entry property on OptionsFlow."""
    assert SeplosBMSConfigFlow.async_get_options_flow(SimpleNamespace()) is not None


async def test_sample_preserves_entity_values(make_coordinator):
    coordinator = make_coordinator()
    sample = {
        "voltage": 52.8, "current": -2, "charge_mosfet": True, "discharge_mosfet": False,
        "problem": False, "problems": [],
        "packs": [{
            "cell_voltages": [3.3, 3.31],
            # The type, rather than its index, identifies ambient and MOSFET sensors.
            "temperatures": [
                TempSensor(41, TSKind.MOSFET), TempSensor(20, TSKind.CELL),
                TempSensor(22, TSKind.CELL), TempSensor(25, TSKind.AMBIENT),
            ],
        }],
    }
    coordinator.data = coordinator._process_sample(sample)
    sensors = {desc.key: SeplosBMSSensor(coordinator, desc) for desc in SENSORS}
    assert sensors["temperature"].native_value == 27
    assert sensors["temp_cell_1"].native_value == 20
    assert sensors["temp_cell_2"].native_value == 22
    assert sensors["temp_ambient"].native_value == 25
    assert sensors["temp_mosfet"].native_value == 41
    assert sensors["power"].native_value == -105.6
    assert sensors["temperature"].unique_id == f"{ADDRESS}_temperature"
    assert [SeplosBMSSwitch(coordinator, desc).is_on for desc in MOSFET_SWITCHES[:2]] == [True, False]
    assert coordinator.data["temp_cell_avg"] == 21
    assert coordinator.data["cell_voltage_delta"] == 10
    assert "temperatures" not in sample  # normalization does not mutate the source


async def test_decoded_problems_and_unknown_state(make_coordinator):
    coordinator = make_coordinator()
    coordinator.data = coordinator._process_sample({
        "problem_code": 1 << 67, "problem": True,
        "problems": [BMSProblem(PrbType.CELL_UV), BMSProblem(PrbType.FET_LOCKED)],
    })
    alarms = {desc.key: SeplosBMSBinarySensor(coordinator, desc) for desc in BINARY_SENSORS}
    assert alarms["alarm_voltage_low"].is_on is True
    assert alarms["alarm_voltage_high"].is_on is False
    assert alarms["has_problem"].extra_state_attributes["active_alarms"] == ["Cell undervoltage"]

    coordinator.data = coordinator._process_sample({"problem": False, "problems": []})
    assert alarms["alarm_voltage_low"].is_on is False
    coordinator.data = coordinator._process_sample({})
    assert alarms["alarm_voltage_low"].is_on is None
    assert alarms["charging_allowed"].is_on is None


async def test_real_update_api_and_error_translation(make_coordinator, monkeypatch):
    coordinator = make_coordinator()
    bms = coordinator._device
    monkeypatch.setattr(bms, "_connect", AsyncMock())
    monkeypatch.setattr(bms, "_update", AsyncMock(return_value={
        "voltage": 52.8, "current": -2, "problem_code": 1 << 67,
    }))
    coordinator._params_loaded = True
    data = await coordinator._async_update_data()
    assert data["alarm_voltage_low"] is True
    assert data["has_problem"] is True

    bms._update.side_effect = BMSConnectionError("offline")
    with pytest.raises(UpdateFailed, match="Erreur Bluetooth"):
        await coordinator._async_update_data()
    assert coordinator._link_q[-1] is False


@pytest.mark.parametrize("bms_class,is_v2", [(SeplosV2BMS, True), (SeplosV3BMS, False)])
async def test_buttons_use_selected_protocol(make_coordinator, monkeypatch, bms_class, is_v2):
    coordinator = make_coordinator(bms_class)
    monkeypatch.setattr(coordinator, "async_write_v2_command", AsyncMock(return_value=True))
    monkeypatch.setattr(coordinator, "async_write_modbus_register", AsyncMock(return_value=True))
    monkeypatch.setattr(coordinator, "async_request_refresh", AsyncMock())
    await SeplosBMSZeroCalibrationButton(coordinator).async_press()
    assert coordinator.is_v2 is is_v2
    assert coordinator.async_write_v2_command.await_count == int(is_v2)
    assert coordinator.async_write_modbus_register.await_count == int(not is_v2)
    if is_v2:
        assert await coordinator._async_fetch_bms_parameters() == {}


@pytest.mark.parametrize("bms_class", [SeplosV2BMS, SeplosV3BMS])
async def test_raw_write_uses_new_gatt_definition(make_coordinator, monkeypatch, bms_class):
    coordinator = make_coordinator(bms_class)
    bms = coordinator._device

    async def connect():
        assert bms._op_lock.locked()

    monkeypatch.setattr(bms, "_connect", connect)
    monkeypatch.setattr(bms, "_client", SimpleNamespace(write_gatt_char=AsyncMock()))
    assert await coordinator._async_send_raw(b"payload") is True
    bms._client.write_gatt_char.assert_awaited_once_with(bms.GATT.tx, b"payload", response=False)


@pytest.mark.parametrize("response", [
    bytes.fromhex("00040212348987"),  # valid Modbus response, known CRC
    bytes.fromhex("00040212340000"),  # invalid CRC
    bytes.fromhex("0084020000"),      # Modbus exception
    None,                              # no response
    "cancel",                          # cancellation during the write
])
async def test_modbus_restores_notification_callback(make_coordinator, monkeypatch, response):
    coordinator = make_coordinator()
    bms = coordinator._device
    monkeypatch.setattr(bms, "_connect", AsyncMock())
    registered = bms._notification_handler

    async def start_notify(uuid, callback):
        nonlocal registered
        assert uuid == bms.GATT.rx
        registered = callback

    async def stop_notify(uuid):
        nonlocal registered
        assert bms._op_lock.locked()
        registered = None

    async def write(uuid, data, **kwargs):
        assert uuid == bms.GATT.tx
        if response == "cancel":
            raise asyncio.CancelledError
        if response is not None:
            registered(None, response[:2])
            registered(None, response[2:])

    client = SimpleNamespace(
        is_connected=True, start_notify=start_notify, stop_notify=stop_notify, write_gatt_char=write,
    )
    monkeypatch.setattr(bms, "_client", client)
    if response == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await coordinator.async_send_modbus_query(b"query", expected_func=4, timeout=0.01)
    else:
        result = await coordinator.async_send_modbus_query(b"query", expected_func=4, timeout=0.01)
        assert result == (response if response == bytes.fromhex("00040212348987") else None)
    assert registered == bms._notification_handler
    assert not bms._op_lock.locked()
