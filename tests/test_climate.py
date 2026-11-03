"""Tests for the Climate Entity Builder climate entity behaviour."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.components.climate import (
    ATTR_HVAC_ACTION,
    ATTR_PRESET_MODE,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE
from homeassistant.core import State
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
import homeassistant.util.dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.climate_entity_builder.const import (
    ATTR_FAILSAFE_ACTIVE,
    ATTR_RESTORE_PRESET_MODE,
    ATTR_RESTORE_TARGET_TEMPERATURE,
    CONF_AREA,
    CONF_WINDOW_OPEN_TEMPERATURE,
    CONF_WINDOW_SENSORS,
    DOMAIN,
    PRESET_WINDOW_OPEN,
)

from .helpers import (
    HEATER,
    HUMIDITY_SENSOR,
    SCHEDULE,
    TEMP_SENSOR,
    WINDOW_SENSOR,
    async_setup_base,
    make_hub_entry,
    thermostat_subentry,
)

CLIMATE_ENTITY_ID = "climate.schlafzimmer"


async def _setup(hass, **overrides):
    entry = make_hub_entry(subentries=[thermostat_subentry(**overrides)])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _set_hvac_mode(hass, hvac_mode: str) -> None:
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": CLIMATE_ENTITY_ID, "hvac_mode": hvac_mode},
        blocking=True,
    )


async def _set_temperature(hass, temperature: float) -> None:
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": CLIMATE_ENTITY_ID, "temperature": temperature},
        blocking=True,
    )


async def test_heat_mode_turns_heater_on_when_cold(hass) -> None:
    """Item 3: heat-mode control turns the heater on when below target."""
    await async_setup_base(hass, temperature=19.0)
    await _setup(hass)

    await _set_hvac_mode(hass, HVACMode.HEAT)
    await _set_temperature(hass, 21.0)
    await hass.async_block_till_done()

    assert hass.states.get(HEATER).state == "on"
    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes[ATTR_HVAC_ACTION] == HVACAction.HEATING


async def test_hysteresis_deadband_does_not_toggle(hass) -> None:
    """Item 4: within [target-cold, target+hot] the switch is left alone."""
    await async_setup_base(hass, temperature=19.0)
    await _setup(hass)
    await _set_hvac_mode(hass, HVACMode.HEAT)
    await _set_temperature(hass, 20.0)  # cold=0.2, hot=0.2 -> on<=19.8, off>=20.2
    await hass.async_block_till_done()
    assert hass.states.get(HEATER).state == "on"

    hass.states.async_set(TEMP_SENSOR, "19.9")
    await hass.async_block_till_done()
    assert hass.states.get(HEATER).state == "on"  # unchanged, inside dead-band

    hass.states.async_set(TEMP_SENSOR, "20.2")
    await hass.async_block_till_done()
    assert hass.states.get(HEATER).state == "off"

    hass.states.async_set(TEMP_SENSOR, "19.9")
    await hass.async_block_till_done()
    assert hass.states.get(HEATER).state == "off"  # unchanged, inside dead-band


async def test_auto_mode_uses_comfort_when_schedule_on(hass) -> None:
    """Item 5."""
    await async_setup_base(hass, temperature=19.0)
    await _setup(hass)
    hass.states.async_set(SCHEDULE, "on")
    await _set_hvac_mode(hass, HVACMode.AUTO)
    await hass.async_block_till_done()

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes[ATTR_TEMPERATURE] == 21.0
    assert hass.states.get(HEATER).state == "on"


async def test_auto_mode_uses_eco_when_schedule_off(hass) -> None:
    """Item 6."""
    await async_setup_base(hass, temperature=19.0)
    await _setup(hass)
    hass.states.async_set(SCHEDULE, "off")
    await _set_hvac_mode(hass, HVACMode.AUTO)
    await hass.async_block_till_done()

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes[ATTR_TEMPERATURE] == 18.0
    assert hass.states.get(HEATER).state == "off"


async def test_translation_key_set_for_custom_preset_state_translation(hass) -> None:
    """A translation_key is required for the window_open preset label.

    Without it, HA has no shared translation for our custom preset value and
    the frontend displays the raw "window_open" string everywhere, while the
    standard none/comfort/eco presets keep resolving via HA's own shared
    climate translations regardless of this key.
    """
    await async_setup_base(hass)
    await _setup(hass)

    registry = er.async_get(hass)
    entry = registry.async_get(CLIMATE_ENTITY_ID)
    assert entry.translation_key == "thermostat"


async def test_current_humidity_reported(hass) -> None:
    """Item 7."""
    await async_setup_base(hass, temperature=19.0, humidity=55.0)
    await _setup(hass)

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes["current_humidity"] == 55


async def test_temperature_sensor_unavailable_no_immediate_failsafe(hass) -> None:
    """Item 8: a bad reading alone must not immediately trip the failsafe."""
    await async_setup_base(hass, temperature=19.0)
    await _setup(hass)
    await _set_hvac_mode(hass, HVACMode.HEAT)
    await _set_temperature(hass, 21.0)
    await hass.async_block_till_done()
    assert hass.states.get(HEATER).state == "on"

    hass.states.async_set(TEMP_SENSOR, "unavailable")
    await hass.async_block_till_done()

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes[ATTR_FAILSAFE_ACTIVE] is False
    assert hass.states.get(HEATER).state == "on"  # left untouched during grace period


async def test_failsafe_engages_after_timeout(hass) -> None:
    """Item 9: after sensor_stale_timeout minutes, the heater is forced off."""
    await async_setup_base(hass, temperature=19.0)
    await _setup(hass)
    await _set_hvac_mode(hass, HVACMode.HEAT)
    await _set_temperature(hass, 21.0)
    await hass.async_block_till_done()
    assert hass.states.get(HEATER).state == "on"

    hass.states.async_set(TEMP_SENSOR, "unavailable")
    await hass.async_block_till_done()

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=16))
    await hass.async_block_till_done()

    assert hass.states.get(HEATER).state == "off"
    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes[ATTR_FAILSAFE_ACTIVE] is True
    assert state.attributes[ATTR_HVAC_ACTION] == HVACAction.OFF


async def test_sensor_recovery_resumes_normal_control(hass) -> None:
    """Item 10: once the sensor is valid again, control resumes automatically."""
    await async_setup_base(hass, temperature=19.0)
    await _setup(hass)
    await _set_hvac_mode(hass, HVACMode.HEAT)
    await _set_temperature(hass, 21.0)
    await hass.async_block_till_done()

    hass.states.async_set(TEMP_SENSOR, "unavailable")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=16))
    await hass.async_block_till_done()
    assert hass.states.get(HEATER).state == "off"

    hass.states.async_set(TEMP_SENSOR, "19.0")
    await hass.async_block_till_done()

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes[ATTR_FAILSAFE_ACTIVE] is False
    assert hass.states.get(HEATER).state == "on"


async def test_restart_restores_hvac_mode_and_temperature(hass) -> None:
    """Item 11: HVAC mode and manual setpoint survive a HA restart."""
    mock_restore_cache(
        hass,
        [
            State(
                CLIMATE_ENTITY_ID,
                HVACMode.HEAT,
                {ATTR_TEMPERATURE: 22.0, ATTR_PRESET_MODE: "none"},
            )
        ],
    )
    await async_setup_base(hass, temperature=19.0)
    await _setup(hass)

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.state == HVACMode.HEAT
    assert state.attributes[ATTR_TEMPERATURE] == 22.0
    assert hass.states.get(HEATER).state == "on"


async def test_restart_during_window_pause_restores_underlying_manual_target(
    hass,
) -> None:
    """A restart must not promote the temporary window target to the manual target."""
    mock_restore_cache(
        hass,
        [
            State(
                CLIMATE_ENTITY_ID,
                HVACMode.HEAT,
                {
                    ATTR_TEMPERATURE: 7.0,
                    ATTR_PRESET_MODE: PRESET_WINDOW_OPEN,
                    ATTR_RESTORE_TARGET_TEMPERATURE: 22.0,
                    ATTR_RESTORE_PRESET_MODE: "none",
                },
            )
        ],
    )
    await async_setup_base(hass, temperature=19.0)
    hass.states.async_set(WINDOW_SENSOR, "on")
    await _setup(
        hass,
        **{
            CONF_WINDOW_SENSORS: [WINDOW_SENSOR],
            CONF_WINDOW_OPEN_TEMPERATURE: 7.0,
        },
    )

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes[ATTR_TEMPERATURE] == 7.0
    assert state.attributes[ATTR_PRESET_MODE] == PRESET_WINDOW_OPEN

    hass.states.async_set(WINDOW_SENSOR, "off")
    await hass.async_block_till_done()

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes[ATTR_TEMPERATURE] == 22.0
    assert state.attributes[ATTR_PRESET_MODE] == "none"


async def test_restart_during_window_pause_restores_underlying_preset(hass) -> None:
    """The user's preset must survive a restart while window pause is active."""
    mock_restore_cache(
        hass,
        [
            State(
                CLIMATE_ENTITY_ID,
                HVACMode.HEAT,
                {
                    ATTR_TEMPERATURE: 7.0,
                    ATTR_PRESET_MODE: PRESET_WINDOW_OPEN,
                    ATTR_RESTORE_TARGET_TEMPERATURE: 21.0,
                    ATTR_RESTORE_PRESET_MODE: "comfort",
                },
            )
        ],
    )
    await async_setup_base(hass, temperature=19.0)
    hass.states.async_set(WINDOW_SENSOR, "on")
    await _setup(
        hass,
        **{
            CONF_WINDOW_SENSORS: [WINDOW_SENSOR],
            CONF_WINDOW_OPEN_TEMPERATURE: 7.0,
        },
    )

    hass.states.async_set(WINDOW_SENSOR, "off")
    await hass.async_block_till_done()

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes[ATTR_TEMPERATURE] == 21.0
    assert state.attributes[ATTR_PRESET_MODE] == "comfort"


async def test_legacy_window_pause_restore_never_keeps_temporary_target(
    hass,
) -> None:
    """Old saved states without restore attributes must not leave 7 °C behind."""
    mock_restore_cache(
        hass,
        [
            State(
                CLIMATE_ENTITY_ID,
                HVACMode.HEAT,
                {
                    ATTR_TEMPERATURE: 7.0,
                    ATTR_PRESET_MODE: PRESET_WINDOW_OPEN,
                },
            )
        ],
    )
    await async_setup_base(hass, temperature=19.0)
    hass.states.async_set(WINDOW_SENSOR, "off")
    await _setup(
        hass,
        **{
            CONF_WINDOW_SENSORS: [WINDOW_SENSOR],
            CONF_WINDOW_OPEN_TEMPERATURE: 7.0,
        },
    )

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes[ATTR_TEMPERATURE] == 21.0
    assert state.attributes[ATTR_PRESET_MODE] == "none"


def _device_for(hass, subentry_id: str):
    registry = dr.async_get(hass)
    return registry.async_get_device(identifiers={(DOMAIN, subentry_id)})


async def test_area_suggestion_applied_on_first_setup(hass) -> None:
    """Item: the configured area is applied to the device when first created."""
    area = ar.async_get(hass).async_get_or_create("Schlafzimmer")
    await async_setup_base(hass, temperature=19.0)
    entry = await _setup(hass, **{CONF_AREA: area.id})
    subentry_id = next(iter(entry.subentries))

    device = _device_for(hass, subentry_id)
    assert device is not None
    assert device.area_id == area.id


async def test_area_suggestion_does_not_override_manual_reassignment(hass) -> None:
    """A manual area change on the device page must survive a reload."""
    suggested = ar.async_get(hass).async_get_or_create("Schlafzimmer")
    manual = ar.async_get(hass).async_get_or_create("Büro")
    await async_setup_base(hass, temperature=19.0)
    entry = await _setup(hass, **{CONF_AREA: suggested.id})
    subentry_id = next(iter(entry.subentries))

    device = _device_for(hass, subentry_id)
    dr.async_get(hass).async_update_device(device.id, area_id=manual.id)

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    device = _device_for(hass, subentry_id)
    assert device.area_id == manual.id


async def test_temperature_offset_is_applied(hass) -> None:
    """The offset corrects the reading shown on the entity."""
    await async_setup_base(hass, temperature=20.0)
    await _setup(hass, temperature_offset=-1.5)

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes["current_temperature"] == 18.5


async def test_temperature_offset_drives_the_control_decision(hass) -> None:
    """Regulation uses the corrected reading, not the raw one."""
    # Raw 20.0 is above a 19.0 target, but with -2.0 the room is really 18.0.
    await async_setup_base(hass, temperature=20.0)
    await _setup(hass, temperature_offset=-2.0)
    await _set_hvac_mode(hass, HVACMode.HEAT)
    await _set_temperature(hass, 19.0)
    await hass.async_block_till_done()

    assert hass.states.get(HEATER).state == "on"


async def test_temperature_offset_never_masks_an_implausible_reading(hass) -> None:
    """Plausibility is judged on the raw value: 41 stays invalid even with -5."""
    await async_setup_base(hass, temperature=41.0)  # default upper bound is 40
    await _setup(hass, temperature_offset=-5.0)

    state = hass.states.get(CLIMATE_ENTITY_ID)
    assert state.attributes["current_temperature"] is None


async def test_humidity_offset_is_applied(hass) -> None:
    """The humidity offset shifts the reading."""
    await async_setup_base(hass, temperature=19.0, humidity=45.0)
    await _setup(hass, humidity_offset=10)

    assert hass.states.get(CLIMATE_ENTITY_ID).attributes["current_humidity"] == 55


async def test_humidity_offset_is_clamped_at_100(hass) -> None:
    """A positive offset can't push the reading above 100 %, also on updates."""
    await async_setup_base(hass, temperature=19.0, humidity=95.0)
    await _setup(hass, humidity_offset=10)
    assert hass.states.get(CLIMATE_ENTITY_ID).attributes["current_humidity"] == 100

    hass.states.async_set(HUMIDITY_SENSOR, "60")
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE_ENTITY_ID).attributes["current_humidity"] == 70


async def test_negative_humidity_offset_is_clamped_at_zero(hass) -> None:
    """A negative offset larger than the reading floors at 0 %."""
    await async_setup_base(hass, temperature=19.0, humidity=3.0)
    await _setup(hass, humidity_offset=-10)

    assert hass.states.get(CLIMATE_ENTITY_ID).attributes["current_humidity"] == 0
