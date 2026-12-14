"""Tests for the bundled blueprint."""

import asyncio
import logging
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
import yaml

from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint.models import Blueprint
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import Context, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.script import Script
from homeassistant.util import dt as dt_util, yaml as yaml_util

BLUEPRINTS = Path(__file__).parents[1] / "blueprints" / "automation" / "rivian"
BLUEPRINT = "time_to_leave.yaml"
GEAR = "sensor.truck_gear_selector"
DESTINATION = "sensor.truck_destination"
PARK_TIMEOUT = "The vehicle did not shift into Park in time"
SEND_WAIT = "Wait for the send time"


class _Loader(yaml.SafeLoader):
    """SafeLoader that accepts Home Assistant's !input tag."""


_Loader.add_constructor("!input", lambda loader, node: {"input": node.value})


def test_blueprint_is_a_valid_automation_blueprint() -> None:
    """The bundled file parses and declares an automation blueprint with inputs."""
    assert [f.name for f in sorted(BLUEPRINTS.glob("*.yaml"))] == [BLUEPRINT]
    data = BLUEPRINT_SCHEMA(
        yaml.load((BLUEPRINTS / BLUEPRINT).read_text(), Loader=_Loader)
    )
    assert data["blueprint"]["domain"] == "automation"
    assert {
        "vehicle",
        "gear_sensor",
        "destination_sensor",
        "calendars",
        "morning_time",
    } <= data["blueprint"]["input"].keys()
    assert [t["id"] for t in data["triggers"]] == ["event", "morning", "restart"]


def test_blueprint_survives_a_home_assistant_save() -> None:
    """Importing rewrites the file; the shared send block must come back the same."""
    actions = yaml_util.parse_yaml((BLUEPRINTS / BLUEPRINT).read_text())["actions"]
    saved = Blueprint(
        yaml_util.parse_yaml((BLUEPRINTS / BLUEPRINT).read_text()),
        expected_domain="automation",
        path=BLUEPRINT,
        schema=AUTOMATION_BLUEPRINT_SCHEMA,
    ).yaml()
    assert yaml_util.parse_yaml(saved)["actions"] == actions


def _load_blueprint(inputs):
    """Substitute inputs, including defaults, as HA does before script validation."""
    data = yaml.load((BLUEPRINTS / BLUEPRINT).read_text(), Loader=_Loader)
    values = {
        key: value["default"]
        for key, value in data["blueprint"]["input"].items()
        if "default" in value
    }
    values.update(inputs)

    def substitute(value):
        if isinstance(value, dict):
            if set(value) == {"input"}:
                return values[value["input"]]
            return {key: substitute(item) for key, item in value.items()}
        if isinstance(value, list):
            return [substitute(item) for item in value]
        return value

    return substitute(data)


@pytest.fixture
async def navigation(hass, freezer):
    """Run the blueprint's actions against local calendar, planner, and send mocks."""
    dt_util.set_default_time_zone(ZoneInfo("America/Los_Angeles"))
    freezer.move_to("2026-10-15T15:00:00+00:00")  # 08:00 local
    entry = MockConfigEntry(domain="rivian")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("rivian", "vehicle")}
    )
    tracker = er.async_get(hass).async_get_or_create(
        "device_tracker", "rivian", "gps", device_id=device.id, config_entry=entry
    )
    hass.states.async_set(
        tracker.entity_id, "not_home", {"latitude": 34, "longitude": -119}
    )
    hass.states.async_set(GEAR, "park")
    hass.states.async_set(DESTINATION, "unknown")  # no trip loaded
    data = {
        "inputs": {
            "vehicle": device.id,
            "gear_sensor": GEAR,
            "destination_sensor": DESTINATION,
            "calendars": ["calendar.test"],
            "notify_service": "notify.test",
            "send_mode": "early",
            "morning_send": False,
        },
        "event": {
            "start": "2026-10-15T09:00:00-07:00",
            "end": "2026-10-15T10:00:00-07:00",
            "summary": "Dentist",
            "location": "1 Main St",
        },
        "tracker": tracker.entity_id,
        "calls": [],  # the rivian actions that reached the vehicle, in order
        "events": [],
        "sent": [],
        "release": None,  # an Event makes the send action block until it is set
        "send_started": asyncio.Event(),
        "notifications": [],
        "google_calls": [],
        "paused": asyncio.Event(),
        "pause_at": "delay",
        "steps": [],  # every step the script has started
        "stepped": asyncio.Event(),
        "searches": [],
        "plans": [],
        # as upstream's rivian.search_places and rivian.plan_trip answer
        "places": [
            {
                "place_id": "place-1",
                "name": "Dentist",
                "address": "1 Main St",
                "location": {"latitude": 34.5, "longitude": -119.5},
                "drive_distance": 20000,
                "drive_duration": 1100,
            }
        ],
        "plan": {
            "status": "OK",
            "drive_distance": 20000,
            "drive_duration": 1200,
            "charge_duration": 600,
            "total_duration": 1800,
            "arrival_charge": 20,
            "waypoints": [],
        },
        "google": {"routes": [{"duration": 2400}]},
    }

    async def calendar(call):
        return {"calendar.test": {"events": data["events"]}}

    async def search(call):
        data["searches"].append(dict(call.data))
        return {"predictions": [], "results": data["places"]}

    async def plan(call):
        data["plans"].append(dict(call.data))
        return data["plan"]

    async def google(call):
        data["google_calls"].append(dict(call.data))
        if isinstance(data["google"], Exception):
            raise data["google"]
        return data["google"]

    async def send(call):
        data["calls"].append("send_location")
        data["sent"].append(dict(call.data))
        data["send_started"].set()
        if data["release"] is not None:
            await data["release"].wait()

    async def notify(call):
        data["notifications"].append(dict(call.data))

    async def end_trip(call):
        data["calls"].append("end_trip")

    for domain, action, handler, response in [
        ("calendar", "get_events", calendar, SupportsResponse.ONLY),
        ("rivian", "search_places", search, SupportsResponse.ONLY),
        ("rivian", "plan_trip", plan, SupportsResponse.ONLY),
        ("google_travel_time", "get_travel_times", google, SupportsResponse.ONLY),
        ("rivian", "send_location", send, SupportsResponse.NONE),
        ("rivian", "end_trip", end_trip, SupportsResponse.NONE),
    ]:
        hass.services.async_register(
            domain, action, handler, supports_response=response
        )
    hass.services.async_register("notify", "test", notify)
    return data


async def _run_blueprint(hass, navigation, trigger_id="event", **inputs):
    data = _load_blueprint(navigation["inputs"] | inputs)
    sequence = [{"variables": data["variables"]}, *data["actions"]]

    @callback
    def changed():
        navigation["steps"].append(script.last_action)
        navigation["stepped"].set()
        if (
            script.last_action
            and script.last_action.startswith(navigation["pause_at"])
            and script.last_action != "delay 0:00:00"
        ):
            navigation["paused"].set()

    script = Script(
        hass,
        cv.SCRIPT_SCHEMA(sequence),
        "Navigation test",
        "automation",
        change_listener=changed,
    )
    trigger = {"id": trigger_id}
    if trigger_id == "event":
        trigger["calendar_event"] = navigation["event"]
    return await script.async_run({"trigger": trigger}, context=Context())


async def _until_waits(navigation, count, step="wait template"):
    """Return once the script has started its `count`th wait for the gear sensor.

    A wait whose condition already holds passes straight through; the script is
    parked on the last one counted here. `step=SEND_WAIT` counts the waits for a
    send time instead.
    """
    while navigation["steps"].count(step) < count:
        navigation["stepped"].clear()
        await asyncio.wait_for(navigation["stepped"].wait(), 1)


@pytest.mark.parametrize(
    "google_result",
    [
        {"routes": []},
        {"routes": [{"duration": 2400}]},
        HomeAssistantError("Unavailable"),
    ],
)
async def test_google_results_and_fallback(hass, navigation, google_result):
    """Missing routes and service failures retain the estimate; valid traffic replaces it."""
    navigation["google"] = google_result
    await _run_blueprint(hass, navigation, google_entry="google-entry")
    assert len(navigation["sent"]) == 1
    assert len(navigation["google_calls"]) == 1
    call = navigation["google_calls"][0]
    assert call["origin"].startswith("device_tracker.")
    assert call["destination"] == "1 Main St"
    assert call["departure_time"] == "08:30"
    with_traffic = isinstance(google_result, dict) and bool(google_result["routes"])
    message = navigation["notifications"][0]["message"]
    assert ("50 min with traffic" if with_traffic else "40 min est.") in message
    assert ("7:55 AM" if with_traffic else "8:05 AM") in message


async def test_google_omits_past_departure(hass, navigation):
    navigation["event"]["start"] = "2026-10-15T08:10:00-07:00"
    await _run_blueprint(hass, navigation, google_entry="google-entry")
    assert "departure_time" not in navigation["google_calls"][0]
    assert len(navigation["sent"]) == 1


async def test_send_ends_the_loaded_trip_first(hass, navigation):
    """A destination sent during a trip becomes a stop, so the trip is ended first."""
    await _run_blueprint(hass, navigation)
    assert navigation["calls"] == ["end_trip", "send_location"]
    assert navigation["sent"] == [
        {
            "device_id": navigation["inputs"]["vehicle"],
            "destination": "Dentist, 1 Main St",
        }
    ]


async def test_run_renders_no_undefined_variables(hass, navigation, caplog):
    """Every variable a template reads has been set by then, detour watch included."""
    hass.states.async_set(DESTINATION, "Dentist")
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, resend_after_detour=True)
    )
    await _drive_and_park(hass, navigation, 2)
    _reach_the_destination(hass, navigation)
    hass.states.async_set(GEAR, "drive")
    hass.states.async_set(GEAR, "park")
    await asyncio.wait_for(task, 1)
    assert "is undefined" not in caplog.text


async def test_send_can_add_a_stop_instead(hass, navigation):
    await _run_blueprint(hass, navigation, replace=False)
    assert navigation["calls"] == ["send_location"]


async def test_send_waits_for_park(hass, navigation):
    """The trip being driven is never replaced."""
    hass.states.async_set(GEAR, "drive")
    task = asyncio.create_task(_run_blueprint(hass, navigation))
    await _until_waits(navigation, 1)
    assert not navigation["calls"]
    hass.states.async_set(GEAR, "park")
    await task
    assert navigation["calls"] == ["end_trip", "send_location"]
    assert navigation["notifications"][0]["title"] == "Loaded: Dentist"


async def test_send_is_skipped_once_the_event_has_started(
    hass, navigation, freezer, caplog
):
    """Still driving at the start: nothing is sent or notified, and it's no error."""
    caplog.set_level(logging.INFO)
    hass.states.async_set(GEAR, "drive")
    task = asyncio.create_task(_run_blueprint(hass, navigation))
    await _until_waits(navigation, 1)
    freezer.move_to("2026-10-15T16:00:00+00:00")  # the event's start
    async_fire_time_changed(hass)
    await asyncio.wait_for(task, 1)
    assert not navigation["calls"]
    assert navigation["notifications"] == []
    assert PARK_TIMEOUT not in caplog.text


async def test_send_is_skipped_when_its_turn_comes_after_the_start(
    hass, navigation, freezer
):
    """A send delayed past the start (a suspended host, say) is dropped, parked or not."""
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, send_mode="just_in_time")
    )
    await _until_waits(navigation, 1, SEND_WAIT)
    freezer.move_to("2026-10-15T16:30:00+00:00")
    async_fire_time_changed(hass)
    await asyncio.wait_for(task, 1)
    assert not navigation["calls"]


async def test_run_stops_when_the_vehicle_never_parks(
    hass, navigation, freezer, caplog
):
    """Past the longest Park wait the run ends; a later phase doesn't send either."""
    caplog.set_level(logging.INFO)
    navigation["event"]["start"] = "2026-10-15T10:30:00-07:00"
    hass.states.async_set(GEAR, "drive")
    task = asyncio.create_task(
        _run_blueprint(
            hass, navigation, send_mode="both", max_park_wait={"minutes": 10}
        )
    )
    await _until_waits(navigation, 1)
    freezer.move_to("2026-10-15T15:11:00+00:00")
    async_fire_time_changed(hass)
    await asyncio.wait_for(task, 1)
    assert not navigation["calls"]
    assert navigation["notifications"] == []
    assert PARK_TIMEOUT in caplog.text


async def test_morning_send_waits_for_park(hass, navigation):
    navigation["events"] = [navigation["event"]]
    hass.states.async_set(GEAR, "drive")
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, "morning", morning_send=True)
    )
    await _until_waits(navigation, 1)
    assert not navigation["calls"]
    hass.states.async_set(GEAR, "park")
    await task
    assert navigation["calls"] == ["end_trip", "send_location"]
    assert navigation["sent"][0]["destination"] == "Dentist, 1 Main St"
    assert navigation["notifications"][0]["title"] == "Loaded: Dentist"


async def test_event_without_location_is_skipped(hass, navigation):
    navigation["event"]["location"] = ""
    await _run_blueprint(hass, navigation)
    assert not navigation["sent"]


async def test_morning_orders_instants_and_hides_excluded_charging(hass, navigation):
    """A UTC event can precede one with an earlier-looking local-time string."""
    navigation["events"] = [
        navigation["event"],
        {
            "start": "2026-10-15T15:30:00+00:00",
            "summary": "Earlier",
            "location": "2 Main St",
        },
    ]
    await _run_blueprint(
        hass, navigation, "morning", morning_send=True, include_charging=False
    )
    assert len(navigation["sent"]) == 1
    notification = navigation["notifications"][0]
    assert "Earlier" in notification["title"]
    assert "7:45 AM" in notification["message"]
    assert "charging" not in notification["message"]


async def test_morning_send_can_be_turned_off(hass, navigation):
    navigation["events"] = [navigation["event"]]
    await _run_blueprint(hass, navigation, "morning", morning_send=False)
    assert not navigation["sent"]


async def test_morning_without_located_events_sends_nothing(hass, navigation):
    navigation["events"] = [{"start": "2026-10-15T09:00:00-07:00", "summary": "Call"}]
    await _run_blueprint(hass, navigation, "morning", morning_send=True)
    assert not navigation["sent"]


async def test_earlier_event_blocks_early_send_across_offsets(hass, navigation):
    navigation["events"] = [
        {
            "start": "2026-10-15T15:30:00+00:00",
            "summary": "Earlier",
            "location": "2 Main St",
        }
    ]
    await _run_blueprint(hass, navigation)
    assert not navigation["sent"]


@pytest.mark.parametrize("send_mode", ["early", "just_in_time", "both"])
async def test_sends_respect_quiet_hours(hass, navigation, freezer, send_mode):
    freezer.move_to("2026-10-15T09:30:00+00:00")  # 02:30 local
    navigation["event"]["start"] = "2026-10-15T05:30:00-07:00"
    await _run_blueprint(hass, navigation, send_mode=send_mode)
    assert not navigation["sent"]


@pytest.mark.parametrize(
    ("at", "note"),
    [
        ("2026-10-15T15:00:00+00:00", "after the morning send, 08:00"),
        ("2026-10-15T12:30:00+00:00", "before it, 05:30, early held to 06:00"),
    ],
)
async def test_early_send_is_skipped_once_the_morning_send_covers_it(
    hass, navigation, freezer, at, note
):
    """The morning send loads the day's first event; the early send would repeat it."""
    freezer.move_to(at)
    await _run_blueprint(hass, navigation, morning_send=True)
    assert not navigation["sent"], note


async def test_early_send_after_the_morning_send_can_be_kept(hass, navigation):
    await _run_blueprint(hass, navigation, morning_send=True, early_after_morning=True)
    assert len(navigation["sent"]) == 1
    assert navigation["notifications"][0]["title"] == "Loaded: Dentist"


async def test_early_send_before_the_morning_time_still_goes_out(
    hass, navigation, freezer
):
    freezer.move_to("2026-10-15T12:30:00+00:00")  # 05:30 local
    await _run_blueprint(hass, navigation, morning_send=True, earliest_time="05:00:00")
    assert len(navigation["sent"]) == 1


async def test_just_in_time_survives_the_morning_skip(hass, navigation, freezer):
    """In "both" mode only the early phase is dropped after the morning send."""
    freezer.move_to("2026-10-15T14:00:00+00:00")  # 07:00 local, leave by 07:55
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, send_mode="both", morning_send=True)
    )
    await _until_waits(navigation, 1, SEND_WAIT)
    assert not navigation["sent"]
    freezer.move_to("2026-10-15T15:05:00+00:00")
    async_fire_time_changed(hass)
    await task
    assert len(navigation["sent"]) == 1
    assert navigation["notifications"][0]["title"] == "Time to leave: Dentist"


def _reach_the_destination(hass, navigation):
    hass.states.async_set(
        navigation["tracker"], "not_home", {"latitude": 34.5001, "longitude": -119.5}
    )


async def test_send_is_skipped_once_the_vehicle_has_arrived(hass, navigation):
    """Leaving early and getting there before the send time: nothing is sent."""
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, send_mode="just_in_time")
    )
    await _until_waits(navigation, 1, SEND_WAIT)
    _reach_the_destination(hass, navigation)
    await asyncio.wait_for(task, 1)
    assert not navigation["calls"]
    assert navigation["notifications"] == []


async def test_passing_the_destination_with_a_trip_loaded_is_not_arriving(
    hass, navigation, freezer
):
    """Driving past on the way to an earlier event: its trip is still loaded."""
    hass.states.async_set(DESTINATION, "Somewhere else")
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, send_mode="just_in_time")
    )
    await _until_waits(navigation, 1, SEND_WAIT)
    _reach_the_destination(hass, navigation)
    for _ in range(10):  # room for the script to move on, if it were going to
        await asyncio.sleep(0)
    assert not task.done()
    freezer.move_to("2026-10-15T15:05:00+00:00")
    async_fire_time_changed(hass)
    await asyncio.wait_for(task, 1)
    assert navigation["calls"] == ["end_trip", "send_location"]


async def test_arriving_after_the_early_send_skips_the_rest(hass, navigation):
    """The trip ends at the destination: no just-in-time send, no detour watch."""
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, send_mode="both", resend_after_detour=True)
    )
    await _until_waits(navigation, 2, SEND_WAIT)
    _reach_the_destination(hass, navigation)
    await asyncio.wait_for(task, 1)
    assert navigation["calls"] == ["end_trip", "send_location"]  # the early send
    assert navigation["steps"].count("wait template") == 1  # its Park wait


async def test_nothing_is_sent_to_a_vehicle_already_there(hass, navigation, freezer):
    """Already at the destination when the run starts: no send, early or later."""
    _reach_the_destination(hass, navigation)
    task = asyncio.create_task(_run_blueprint(hass, navigation, send_mode="both"))
    await asyncio.wait_for(task, 1)
    assert not navigation["calls"]
    assert navigation["steps"].count(SEND_WAIT) == 1  # the later send isn't waited for


async def test_arrival_needs_the_vehicle_location(hass, navigation):
    """A tracker without coordinates is not an arrival."""
    hass.states.async_set(navigation["tracker"], "unknown")
    await _run_blueprint(hass, navigation)
    assert navigation["calls"] == ["end_trip", "send_location"]


async def test_detour_resend_is_off_by_default(hass, navigation):
    """With it off the run ends after the send instead of watching the gear sensor."""
    await _run_blueprint(hass, navigation)
    assert navigation["steps"].count("wait template") == 1  # the send's Park wait


async def _drive_and_park(hass, navigation, waits):
    """Drive off and park again; `waits` is how many waits have started so far."""
    await _until_waits(navigation, waits)  # watching for the vehicle to leave Park
    hass.states.async_set(GEAR, "drive")
    await _until_waits(navigation, waits + 1)  # watching for Park
    hass.states.async_set(GEAR, "park")


async def _end_watch(hass, navigation, task, freezer):
    freezer.move_to(navigation["event"]["start"])
    async_fire_time_changed(hass)
    await asyncio.wait_for(task, 1)


async def test_detour_resend_after_the_trip_was_ended(hass, navigation, freezer):
    """Parked again with no trip loaded: send once more, then keep watching."""
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, resend_after_detour=True)
    )
    await _drive_and_park(hass, navigation, 2)
    await _until_waits(navigation, 5)  # re-sent, and watching for the next drive
    assert navigation["calls"] == ["end_trip", "send_location"] * 2
    assert navigation["sent"][1]["destination"] == "Dentist, 1 Main St"
    assert navigation["notifications"][1]["title"] == "Re-sent: Dentist"
    await _end_watch(hass, navigation, task, freezer)
    assert len(navigation["sent"]) == 2


async def test_detour_leaves_a_loaded_trip_alone(hass, navigation, freezer):
    hass.states.async_set(DESTINATION, "Dentist")
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, resend_after_detour=True)
    )
    await _drive_and_park(hass, navigation, 2)
    await _until_waits(navigation, 4)  # watching for the next drive
    await _end_watch(hass, navigation, task, freezer)
    assert len(navigation["sent"]) == 1


async def test_detour_stops_once_parked_at_the_destination(hass, navigation):
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, resend_after_detour=True)
    )
    await _until_waits(navigation, 2)
    hass.states.async_set(GEAR, "drive")
    await _until_waits(navigation, 3)
    hass.states.async_set(
        navigation["tracker"], "not_home", {"latitude": 34.5001, "longitude": -119.5}
    )
    hass.states.async_set(GEAR, "park")
    await asyncio.wait_for(task, 1)
    assert len(navigation["sent"]) == 1


async def test_detour_watch_ends_at_the_event_start(hass, navigation, freezer):
    """A vehicle that never drives off is watched until the event starts, no longer."""
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, resend_after_detour=True)
    )
    await _until_waits(navigation, 2)
    await _end_watch(hass, navigation, task, freezer)
    assert len(navigation["sent"]) == 1


async def test_detour_ignores_a_sensor_that_drops_out(hass, navigation, freezer):
    """Unavailable isn't a drive: no re-send when the sensor comes back as Park."""
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, resend_after_detour=True)
    )
    await _until_waits(navigation, 2)
    hass.states.async_set(GEAR, "unavailable")
    hass.states.async_set(GEAR, "park")
    for _ in range(10):  # room for the script to move on, if it were going to
        await asyncio.sleep(0)
    assert navigation["steps"].count("wait template") == 2  # still watching
    await _end_watch(hass, navigation, task, freezer)
    assert len(navigation["sent"]) == 1


async def test_detour_watch_needs_a_send(hass, navigation, freezer):
    """Nothing sent (still driving at the start) means nothing to re-send."""
    hass.states.async_set(GEAR, "drive")
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, resend_after_detour=True)
    )
    await _until_waits(navigation, 1)
    await _end_watch(hass, navigation, task, freezer)
    assert not navigation["calls"]
    assert navigation["steps"].count("wait template") == 1


async def test_cross_midnight_just_in_time_waits_until_six(hass, navigation, freezer):
    freezer.move_to("2026-10-15T06:00:00+00:00")  # Previous day, 23:00
    navigation["event"]["start"] = "2026-10-15T06:30:00-07:00"
    task = asyncio.create_task(
        _run_blueprint(hass, navigation, send_mode="just_in_time")
    )
    await _until_waits(navigation, 1, SEND_WAIT)
    freezer.move_to("2026-10-15T12:40:00+00:00")
    async_fire_time_changed(hass)
    await asyncio.sleep(0)
    assert not navigation["sent"]
    freezer.move_to("2026-10-15T13:00:00+00:00")
    async_fire_time_changed(hass)
    await task
    assert len(navigation["sent"]) == 1


async def test_both_sends_collapse_when_the_first_is_held(hass, navigation, freezer):
    """If the early send only completes (parked) after the just-in-time point, one send."""
    navigation["release"] = asyncio.Event()
    task = asyncio.create_task(_run_blueprint(hass, navigation, send_mode="both"))
    await asyncio.wait_for(navigation["send_started"].wait(), 1)
    assert len(navigation["sent"]) == 1
    freezer.move_to("2026-10-15T15:25:00+00:00")  # Past buffered departure at 08:05
    async_fire_time_changed(hass)
    navigation["release"].set()
    await task
    assert len(navigation["sent"]) == 1
    assert navigation["notifications"][0]["title"] == "Loaded: Dentist"


async def test_both_sends_run_at_distinct_deadlines(hass, navigation, freezer):
    """Consolidating the send steps must preserve both phases when they are distinct."""
    task = asyncio.create_task(_run_blueprint(hass, navigation, send_mode="both"))
    await _until_waits(
        navigation, 2, SEND_WAIT
    )  # the early one passed straight through
    assert len(navigation["sent"]) == 1
    assert navigation["notifications"][0]["title"] == "Loaded: Dentist"
    freezer.move_to("2026-10-15T15:05:00+00:00")
    async_fire_time_changed(hass)
    await task
    assert len(navigation["sent"]) == 2
    assert navigation["notifications"][1]["title"] == "Time to leave: Dentist"


async def _run_until_clear_time(hass, navigation, at, trigger_id="event", **inputs):
    """Run the blueprint, let the clear step start waiting, then jump to `at`."""
    task = asyncio.create_task(_run_blueprint(hass, navigation, trigger_id, **inputs))
    await asyncio.wait_for(navigation["paused"].wait(), 1)
    assert navigation["calls"] == ["end_trip", "send_location"]  # replace, then send
    return task, at


async def _jump_and_finish(hass, task, freezer, at):
    freezer.move_to(at)
    async_fire_time_changed(hass)
    await asyncio.wait_for(task, 1)


async def test_clear_at_event_end_when_the_vehicle_stayed(hass, navigation, freezer):
    task, at = await _run_until_clear_time(
        hass, navigation, "2026-10-15T17:00:00+00:00", clear_mode="event_end"
    )
    await _jump_and_finish(hass, task, freezer, at)
    assert navigation["calls"][2:] == ["end_trip"]
    assert navigation["notifications"][-1]["title"] == "Cleared: Dentist"


async def test_no_clear_when_the_vehicle_moved(hass, navigation, freezer):
    task, at = await _run_until_clear_time(
        hass, navigation, "2026-10-15T17:00:00+00:00", clear_mode="event_end"
    )
    hass.states.async_set(
        navigation["tracker"], "not_home", {"latitude": 34.2, "longitude": -119.3}
    )
    await _jump_and_finish(hass, task, freezer, at)
    assert navigation["calls"][2:] == []


async def test_no_clear_when_another_located_event_follows(hass, navigation, freezer):
    navigation["events"] = [
        {
            "start": "2026-10-15T11:00:00-07:00",
            "end": "2026-10-15T12:00:00-07:00",
            "summary": "Lunch",
            "location": "2 Main St",
        }
    ]
    task, at = await _run_until_clear_time(
        hass, navigation, "2026-10-15T17:00:00+00:00", clear_mode="event_end"
    )
    await _jump_and_finish(hass, task, freezer, at)
    assert navigation["calls"][2:] == []


async def test_clear_relative_to_start_can_be_before_it(hass, navigation, freezer):
    """A negative offset clears before the event starts (08:30 for a 09:00 event)."""
    task, at = await _run_until_clear_time(
        hass,
        navigation,
        "2026-10-15T15:30:00+00:00",
        clear_mode="from_start",
        clear_minutes=-30,
    )
    freezer.move_to("2026-10-15T15:25:00+00:00")
    async_fire_time_changed(hass)
    await asyncio.sleep(0)
    assert navigation["calls"][2:] == []
    await _jump_and_finish(hass, task, freezer, at)
    assert navigation["calls"][2:] == ["end_trip"]


async def test_morning_send_also_clears(hass, navigation, freezer):
    navigation["events"] = [navigation["event"]]
    task, at = await _run_until_clear_time(
        hass,
        navigation,
        "2026-10-15T17:00:00+00:00",
        "morning",
        morning_send=True,
        clear_mode="event_end",
    )
    await _jump_and_finish(hass, task, freezer, at)
    assert navigation["calls"][2:] == ["end_trip"]


async def test_clear_off_by_default(hass, navigation):
    await _run_blueprint(hass, navigation)
    assert navigation["calls"][2:] == []


async def test_restart_resumes_the_next_upcoming_event(hass, navigation):
    """After a restart, an event with a location inside the look-ahead is picked up."""
    navigation["events"] = [
        {
            "start": "2026-10-15T08:30:00-07:00",
            "end": "2026-10-15T09:00:00-07:00",
            "summary": "Call",
        },
        navigation["event"],
    ]
    await _run_blueprint(hass, navigation, "restart")
    (call,) = navigation["sent"]
    assert call["destination"] == "Dentist, 1 Main St"
    assert navigation["notifications"][0]["title"] == "Loaded: Dentist"


async def test_restart_with_nothing_due_sends_nothing(hass, navigation):
    """The calendar returns only events in the look-ahead window; none means no send."""
    navigation["events"] = []
    await _run_blueprint(hass, navigation, "restart")
    assert not navigation["sent"]


@pytest.mark.parametrize("trigger_id", ["event", "morning"])
async def test_plans_to_the_first_place_found(hass, navigation, trigger_id):
    """The event's location is searched for and the trip planned to the first place."""
    if trigger_id == "morning":
        navigation["events"] = [navigation["event"]]
    await _run_blueprint(
        hass, navigation, trigger_id, morning_send=trigger_id == "morning"
    )
    vehicle = navigation["inputs"]["vehicle"]
    assert navigation["searches"] == [
        {"device_id": vehicle, "query": "1 Main St", "max_results": 1}
    ]
    assert navigation["plans"] == [
        {
            "device_id": vehicle,
            "stops": [{"location": {"latitude": 34.5, "longitude": -119.5}}],
        }
    ]
    assert navigation["sent"][0]["destination"] == "Dentist, 1 Main St"


@pytest.mark.parametrize("trigger_id", ["event", "morning"])
async def test_nothing_is_sent_when_no_place_is_found(
    hass, navigation, trigger_id, caplog
):
    """A location the search can't find stops the run, with the reason in the log."""
    if trigger_id == "morning":
        navigation["events"] = [navigation["event"]]
    navigation["places"] = []
    await _run_blueprint(
        hass, navigation, trigger_id, morning_send=trigger_id == "morning"
    )
    assert len(navigation["searches"]) == 1
    assert navigation["plans"] == []
    assert navigation["calls"] == []
    assert navigation["notifications"] == []
    assert "No place was found for the event's location" in caplog.text


@pytest.mark.parametrize("trigger_id", ["event", "morning"])
async def test_nothing_is_sent_without_a_route(hass, navigation, trigger_id, caplog):
    """The planner's answer with no plan stops the run, with the reason in the log."""
    if trigger_id == "morning":
        navigation["events"] = [navigation["event"]]
    navigation["plan"] = dict.fromkeys(navigation["plan"]) | {
        "status": "NO_ROUTE_FOUND",
        "waypoints": [],
    }
    await _run_blueprint(
        hass, navigation, trigger_id, morning_send=trigger_id == "morning"
    )
    assert len(navigation["plans"]) == 1
    assert navigation["calls"] == []
    assert navigation["notifications"] == []
    assert "The planner found no route to the place" in caplog.text


async def test_a_plan_without_charging_time(hass, navigation):
    """A null charging time counts as none."""
    navigation["plan"]["charge_duration"] = None
    await _run_blueprint(hass, navigation)
    message = navigation["notifications"][0]["message"]
    assert "30 min est." in message
    assert "charging" not in message
