"""Tests for the daily hot-water run, with a real Home Assistant core."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_fire_time_changed,
)

sys.path.insert(0, str(Path(__file__).parents[1]))

from custom_components.heatshift.controller import HeatShiftController  # noqa: E402

TZ = ZoneInfo("Europe/Amsterdam")
HEATER = "water_heater.boiler"
PRICES = "sensor.prices"


def at(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 12, 24, hour, minute, second, tzinfo=TZ)


class House:
    """A heat pump and prices, with a clock the test moves forward."""

    def __init__(self, hass, freezer) -> None:
        self.hass, self.freezer = hass, freezer
        self.commands: list[datetime] = []
        self.refuse = 0
        self.confirm = True
        self.entry = MockConfigEntry(
            domain="heatshift",
            data={
                "price_sensor": PRICES,
                "offset_entity": "climate.offset",
                "water_heater": HEATER,
            },
            options={"morning_enabled": False},
        )
        self.entry.add_to_hass(hass)

        async def set_mode(call) -> None:
            self.commands.append(dt_util.now())
            if self.refuse:
                self.refuse -= 1
                raise HomeAssistantError("refused")
            if self.confirm:
                self.heater(call.data["operation_mode"], self.tank)

        hass.services.async_register("water_heater", "set_operation_mode", set_mode)

    def heater(self, mode: str, tank: float) -> None:
        self.tank = tank
        self.hass.states.async_set(HEATER, mode, {"current_temperature": tank})

    def prices(self, cheap: dict[int, float]) -> None:
        """Quarter prices of 0.30, except in the given hours."""
        rows = [
            {
                "from": at(q // 4, q % 4 * 15).isoformat(),
                "till": (at(q // 4, q % 4 * 15) + timedelta(minutes=15)).isoformat(),
                "total_price_eur_kwh": cheap.get(q // 4, 0.30),
            }
            for q in range(96)
        ]
        self.hass.states.async_set(PRICES, "96", {"prices": rows})

    async def start(self, when: datetime) -> HeatShiftController:
        self.freezer.move_to(when)
        self.controller = HeatShiftController(self.hass, self.entry)
        self.controller.restore_enabled(True)
        await self.controller.async_start()
        await self.hass.async_block_till_done()
        return self.controller

    async def run_until(self, end: datetime) -> None:
        """Move the clock in steps of 30 seconds."""
        while dt_util.now() < end:
            self.freezer.tick(30)
            async_fire_time_changed(self.hass, dt_util.utcnow(), fire_all=True)
            await self.hass.async_block_till_done()


@pytest.fixture
async def house(hass, freezer):
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    house = House(hass, freezer)
    house.heater("heat_pump", 39)
    house.prices({12: 0.20, 14: 0.22})
    yield house
    await house.controller.async_stop()


async def test_runs_once_in_the_cheapest_block(house) -> None:
    controller = await house.start(at(9))
    await house.run_until(at(12, 20))
    assert [t.strftime("%H:%M") for t in house.commands] == ["12:00"]
    # The boost ends and the tank cools: no second run, and the sensor stays put.
    house.heater("heat_pump", 40)
    await house.run_until(at(16, 5))
    assert len(house.commands) == 1
    assert controller.dhw_done
    assert controller.dhw_block.start == at(12)


async def test_refused_command_is_retried(house) -> None:
    """24 December 2026: the cloud refused the only command of the day."""
    await house.start(at(9))
    house.refuse = 1
    await house.run_until(at(13))
    assert len(house.commands) == 2
    assert house.hass.states.get(HEATER).state == "performance"


async def test_command_without_effect_is_retried(house) -> None:
    await house.start(at(9))
    house.confirm = False
    await house.run_until(at(12, 20))
    sent = len(house.commands)
    assert sent >= 2
    house.heater("performance", 39)
    await house.hass.async_block_till_done()
    # Someone switches it off by hand: that is respected.
    house.heater("heat_pump", 40)
    await house.run_until(at(16, 5))
    assert len(house.commands) == sent


async def test_plan_never_moves_to_the_past(house) -> None:
    """27 and 31 December 2026: a new plan chose a moment already gone by."""
    controller = await house.start(at(9))
    await house.run_until(at(11, 30))
    house.prices({10: 0.10, 14: 0.22})
    await house.hass.async_block_till_done()
    assert controller.dhw_block.start == at(14)
    await house.run_until(at(14, 5))
    assert [t.strftime("%H:%M") for t in house.commands] == ["14:00"]


async def test_new_prices_at_the_start_moment(house) -> None:
    await house.start(at(9))
    await house.run_until(at(11, 59, 30))
    house.freezer.move_to(at(12, 0, 0))
    house.prices({10: 0.10, 12: 0.20, 14: 0.19})
    await house.hass.async_block_till_done()
    await house.run_until(at(16, 5))
    assert len(house.commands) == 1


async def test_prices_gone_keeps_the_plan(house) -> None:
    await house.start(at(9))
    await house.run_until(at(11, 50))
    house.hass.states.async_set(PRICES, "unavailable")
    await house.run_until(at(12, 5))
    assert len(house.commands) == 1


async def test_failed_block_gets_a_second_chance(house) -> None:
    await house.start(at(9))
    house.refuse = 5
    await house.run_until(at(13, 59))
    assert house.hass.states.get(HEATER).state == "heat_pump"
    house.refuse = 0
    await house.run_until(at(15))
    assert house.hass.states.get(HEATER).state == "performance"


async def test_warm_tank_needs_no_run(house) -> None:
    house.heater("heat_pump", 47)
    controller = await house.start(at(9))
    await house.run_until(at(16, 5))
    assert house.commands == []
    assert controller.dhw_done


async def test_restart_after_the_run_does_not_repeat_it(house) -> None:
    controller = await house.start(at(9))
    await house.run_until(at(12, 20))
    house.heater("heat_pump", 40)
    controller.enabled = False
    await controller.async_stop()
    controller = await house.start(at(12, 30))
    await house.run_until(at(16, 5))
    assert len(house.commands) == 1
    assert controller.dhw_block.start == at(12)


async def test_restart_through_the_start_uses_a_later_block(house) -> None:
    await house.start(at(13, 5))
    await house.run_until(at(16, 5))
    assert [t.strftime("%H:%M") for t in house.commands] == ["14:00"]


async def test_switched_off_sends_nothing(house) -> None:
    controller = await house.start(at(9))
    controller.enabled = False
    await house.run_until(at(16, 5))
    assert house.commands == []
