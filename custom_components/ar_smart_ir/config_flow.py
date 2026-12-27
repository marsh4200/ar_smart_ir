from __future__ import annotations

import json
import re
from typing import Any
import uuid

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.data_entry_flow import section
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from .const import (
    CONF_COMMAND_OVERRIDES,
    CONF_CONTROLLER,
    CONF_CONTROLLER_DATA,
    CONF_CONTROLLER_ENTITY,
    CONF_DELAY,
    CONF_DEVICE_CLASS,
    CONF_DEVICE_CODE,
    CONF_GO_BACK,
    CONF_HUMIDITY_SENSOR,
    CONF_HVAC_ACTION_SENSOR,
    CONF_INFRARED_ENTITY,
    CONF_OVERRIDE_COMMAND,
    CONF_OVERRIDE_REMOVE,
    CONF_OVERRIDE_REPEAT_COUNT,
    CONF_OVERRIDE_REPEAT_DELAY,
    CONF_PLATFORM,
    CONF_PASSIVE_MODE,
    CONF_POWER_SENSOR,
    CONF_POWER_SENSOR_RESTORE_STATE,
    CONF_SOURCE_NAMES,
    CONF_TEMPERATURE_SENSOR,
    CONF_TEMPERATURE_UNIT,
    TEMPERATURE_UNIT_AUTO,
    TEMPERATURE_UNIT_OPTIONS,
    CONF_TEST_COMMAND,
    DEFAULT_DEVICE_CLASS,
    DEFAULT_DELAY,
    DOMAIN,
    PLATFORMS,
    CONF_LEARN_COMMAND,
    CONF_LEARN_BROADLINK_ENTITY,
    CONF_LEARN_TIMEOUT,
)
from .helpers import (
    async_load_device_data,
    command_path_to_key,
    flatten_command_paths,
    get_command_value_at_path,
    infer_title,
    load_catalog,
    parse_command_overrides,
    remove_command_override_at_path,
    set_command_override_at_path,
)
from .controller import get_controller

CONTROLLERS = [
    "Broadlink",
    "LinkNLink",
    "Xiaomi",
    "MQTT",
    "LOOKin",
    "ESPHome",
    "Infrared",
    "Tuya",
    "UFOR11",
]

TEST_COMMAND_PRIORITIES = (
    ("off", "Power off"),
    ("power_off", "Power off"),
    ("power", "Power toggle"),
    ("toggle", "Power toggle"),
    ("on", "Power on"),
    ("power_on", "Power on"),
)


RAW_BASED_CONTROLLERS = {
    "Xiaomi",
    "MQTT",
    "LOOKin",
    "ESPHome",
    "Infrared",
    "Tuya",
    "UFOR11",
}


def _temperature_unit_selector():
    """Let the user force a codeset's temperature unit (issue #33)."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=TEMPERATURE_UNIT_OPTIONS,
            mode=selector.SelectSelectorMode.DROPDOWN,
            translation_key=CONF_TEMPERATURE_UNIT,
        )
    )


def _temperature_sensor_selector():
    return selector.EntitySelector(
        selector.EntitySelectorConfig(
            filter=[
                {
                    "domain": "sensor",
                    "device_class": "temperature",
                }
            ],
            multiple=False,
        )
    )


def _humidity_sensor_selector():
    return selector.EntitySelector(
        selector.EntitySelectorConfig(
            filter=[
                {
                    "domain": "sensor",
                    "device_class": "humidity",
                }
            ],
            multiple=False,
        )
    )


def _hvac_action_sensor_selector():
    # No device_class filter: a template sensor reporting text often has none.
    # input_select is handy for trying the feature out by hand.
    return selector.EntitySelector(
        selector.EntitySelectorConfig(
            domain=["sensor", "input_select"],
            multiple=False,
        )
    )


def _entity_selector():
    return selector.EntitySelector(
        selector.EntitySelectorConfig(multiple=False)
    )


def _infrared_entity_selector():
    return selector.EntitySelector(
        selector.EntitySelectorConfig(
            filter=[
                {
                    "domain": "infrared",
                }
            ],
            multiple=False,
        )
    )


def _optional_entity_field(config_key: str, data: dict[str, Any]):
    if data.get(config_key):
        return vol.Optional(config_key, default=data.get(config_key))
    return vol.Optional(config_key)


def _clearable_entity_field(config_key: str, data: dict[str, Any]):
    # A schema default is filled back in when the user empties the field, so it
    # could never be removed again. A suggested value only pre-fills the form.
    return vol.Optional(
        config_key,
        description={"suggested_value": data.get(config_key)},
    )


def _optional_entity_key(config_key: str, value: Any):
    # An EntitySelector rejects an empty-string default ("Entity is neither a
    # valid entity ID nor a valid UUID"), so only set a default when we have a
    # real value; otherwise leave the field truly optional/empty.
    if isinstance(value, str):
        value = value.strip()
    if value:
        return vol.Optional(config_key, default=value)
    return vol.Optional(config_key)


# Which kind of target each controller accepts.
#   - REMOTE: a Home Assistant remote.* entity (remote.send_command).
#   - TEXT:   free text — an MQTT "/set" topic, a service name, an IP, or JSON.
# Tuya is in both: a UFO-R11 is a Tuya device you can drive either via a
# remote.* entity OR by publishing to its Zigbee2MQTT topic, so it gets both
# inputs and the user fills whichever applies. Infrared is handled separately
# via its own infrared.* entity field.
REMOTE_TARGET_CONTROLLERS = ("Broadlink", "LinkNLink", "Xiaomi", "Tuya")
TEXT_TARGET_CONTROLLERS = ("MQTT", "LOOKin", "ESPHome", "Tuya", "UFOR11")


def _remote_entity_selector():
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain="remote")
    )


def _controller_data_field(controller: str):
    # Free-text box: accepts an MQTT "/set" topic, a service name / JSON config
    # (ESPHome), an IP address (LOOKin), or a JSON config (Tuya). An explicit
    # TextSelector is used instead of a bare `str` schema type so the box
    # always renders in the frontend (issue #24).
    return selector.TextSelector(
        selector.TextSelectorConfig(multiline=False)
    )


def _looks_like_remote_entity(value: Any) -> bool:
    return isinstance(value, str) and value.strip().startswith("remote.")


def _add_controller_target_fields(
    schema: dict[Any, Any], controller: str, values: dict[str, Any]
) -> None:
    """Add the controller-data input(s) for ``controller`` into ``schema``.

    Broadlink / LinkNLink / Xiaomi get a remote.* entity picker; MQTT / UFOR11 /
    ESPHome / LOOKin get a text box; Tuya gets both. The two Tuya inputs are
    folded back into a single ``controller_data`` value by
    ``_normalize_controller_target`` on submit. Infrared is handled by the
    caller and never reaches here.
    """
    wants_remote = controller in REMOTE_TARGET_CONTROLLERS
    wants_text = controller in TEXT_TARGET_CONTROLLERS
    if not wants_remote and not wants_text:
        wants_text = True  # safe default for any unknown controller

    entity_default = (values.get(CONF_CONTROLLER_ENTITY) or "").strip()
    data_default = (values.get(CONF_CONTROLLER_DATA) or "").strip()

    # On first load / edit there is only the merged ``controller_data``. If it
    # is actually a remote entity, surface it in the picker rather than the box.
    if wants_remote and not entity_default and _looks_like_remote_entity(data_default):
        entity_default = data_default
        data_default = ""

    if wants_remote:
        schema[
            _optional_entity_key(CONF_CONTROLLER_ENTITY, entity_default)
        ] = _remote_entity_selector()

    if wants_text:
        schema[
            vol.Optional(CONF_CONTROLLER_DATA, default=data_default)
        ] = _controller_data_field(controller)


def _controller_target_conflict(values: dict[str, Any]) -> bool:
    """True when the user filled both the remote entity and the text box."""
    return bool(
        (values.get(CONF_CONTROLLER_ENTITY) or "").strip()
        and (values.get(CONF_CONTROLLER_DATA) or "").strip()
    )


def _normalize_controller_target(data: dict[str, Any]) -> None:
    if data.get(CONF_CONTROLLER) == "Infrared":
        infrared_entity = data.get(CONF_INFRARED_ENTITY) or data.get(CONF_CONTROLLER_DATA)
        data[CONF_INFRARED_ENTITY] = infrared_entity
        data[CONF_CONTROLLER_DATA] = infrared_entity
        return

    # Fold the optional remote-entity picker into the single controller_data
    # value the rest of the integration uses. A genuine both-filled case is
    # blocked earlier by _controller_target_conflict(); text wins as a fallback.
    entity = (data.pop(CONF_CONTROLLER_ENTITY, "") or "").strip()
    text = (data.get(CONF_CONTROLLER_DATA, "") or "").strip()
    data[CONF_CONTROLLER_DATA] = text or entity


def _controller_target_error_key(controller: str) -> str:
    if controller == "Infrared":
        return CONF_INFRARED_ENTITY
    wants_remote = controller in REMOTE_TARGET_CONTROLLERS
    wants_text = controller in TEXT_TARGET_CONTROLLERS
    if wants_remote and wants_text:
        return "base"  # either field satisfies (Tuya)
    if wants_remote:
        return CONF_CONTROLLER_ENTITY
    return CONF_CONTROLLER_DATA


def _source_names_default(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=True)


# ── Setup flow ───────────────────────────────────────────────────────────────
#
#   user (menu: device type)
#     → blaster (menu: pick an HA blaster / other method)
#         → blaster_entity (remote.* / infrared.*; controller is detected)
#             → remote_type   (only when the remote's integration is unknown)
#         → blaster_other (menu: MQTT / ESPHome / LOOKin / UFO-R11 / Tuya)
#             → method       (one text field, help text for that method)
#     → brand (searchable, with codeset counts)
#     → model (codesets for the brand; "Choose a different brand" goes back)
#     → test (menu: send / change command / skip)
#         → send_test → test_result (menu: worked / try next codeset /
#                                     send again / choose another model)
#     → finish (name pre-filled from the blaster's area; Advanced section)

CONF_BLASTER = "blaster"
CONF_ADVANCED = "advanced"
BACK_TO_BRAND = "__back__"

BROADLINK_FAMILY = {"Broadlink", "LinkNLink"}

# Integration that owns a remote.* entity → AR Smart IR controller.
REMOTE_PLATFORM_CONTROLLERS = {
    "broadlink": "Broadlink",
    "linknlink": "LinkNLink",
    "xiaomi_miio": "Xiaomi",
    "tuya": "Tuya",
    "localtuya": "Tuya",
}

OTHER_METHODS = {
    "other_mqtt": "MQTT",
    "other_esphome": "ESPHome",
    "other_lookin": "LOOKin",
    "other_ufor11": "UFOR11",
    "other_tuya": "Tuya",
}

METHOD_HELP = {
    "MQTT": (
        "MQTT topic",
        "zigbee2mqtt/ir_blaster/set",
        "The `/set` topic your blaster listens on. Codes are converted to raw "
        "timings automatically.",
    ),
    "ESPHome": (
        "ESPHome action",
        "livingroom_ir_send_raw_ir_command",
        "The action exactly as shown in Developer tools → Actions, including the "
        "node prefix. Make sure `transmit_raw` sets `carrier_frequency: 38kHz`.",
    ),
    "LOOKin": (
        "LOOKin IP address",
        "192.168.1.42",
        "The local IP address of your LOOKin Remote2.",
    ),
    "UFOR11": (
        "Zigbee2MQTT topic",
        "zigbee2mqtt/ufo_r11/set",
        "For Moes / Tuya ZS06 (UFO-R11) blasters paired with Zigbee2MQTT.",
    ),
    "Tuya": (
        "Tuya config (JSON)",
        '{"mode": "localtuya", "entity_id": "...", "dp": 201}',
        "Mode `cloud` needs `remote_id`; mode `localtuya` needs `entity_id` and "
        "`dp`. A Tuya `remote.*` entity can be picked on the previous screen instead.",
    ),
}

PLATFORM_NOUNS = {
    "climate": "air conditioner",
    "media_player": "TV",
    "fan": "fan",
    "light": "light",
}

MEDIA_DEVICE_CLASSES = ["tv", "receiver", "speaker"]


def _is_native(codeset_controller: str | None, controller: str) -> bool:
    if codeset_controller == controller:
        return True
    return codeset_controller in BROADLINK_FAMILY and controller in BROADLINK_FAMILY


def _pretty_command(key: str) -> str:
    leaf = key.split(" / ")[-1]
    normalized = leaf.casefold().replace(" ", "").replace("_", "")
    for preferred, label in TEST_COMMAND_PRIORITIES:
        if normalized == preferred.casefold().replace("_", ""):
            prefix = " / ".join(key.split(" / ")[:-1])
            return f"{prefix} / {label}" if prefix else label
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", key.replace("_", " "))
    return spaced[:1].upper() + spaced[1:]


def _compat_note(codeset_controller: str | None, controller: str) -> str:
    if _is_native(codeset_controller, controller):
        return ""
    return (
        f"\n\nThese codes were written for {codeset_controller} and are converted "
        f"for {controller} on the fly — this test checks that the conversion works."
    )


class ARSmartIRConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._pending_remote: str = ""
        self._blaster_area: str | None = None
        self._test_command: str | None = None
        self._test_status: str = ""
        self._tested_command: str | None = None

    # ── helpers ──────────────────────────────────────────────────────────────

    async def _catalog(self) -> list[dict[str, Any]]:
        return await self.hass.async_add_executor_job(
            load_catalog, self._data[CONF_PLATFORM]
        )

    async def _brand_codesets(self) -> list[dict[str, Any]]:
        brand = self._data.get("manufacturer")
        return [item for item in await self._catalog() if item["manufacturer"] == brand]

    async def _device_data(self) -> dict[str, Any]:
        return await async_load_device_data(
            self._data[CONF_DEVICE_CODE], self._data[CONF_PLATFORM]
        )

    def _set_target(self, controller: str, target: str) -> None:
        self._data[CONF_CONTROLLER] = controller
        self._data[CONF_CONTROLLER_DATA] = target
        if controller == "Infrared":
            self._data[CONF_INFRARED_ENTITY] = target
        else:
            self._data.pop(CONF_INFRARED_ENTITY, None)

    def _remote_controller(self, entity_id: str) -> str | None:
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None:
            return None
        return REMOTE_PLATFORM_CONTROLLERS.get(entry.platform)

    def _area_name(self, entity_id: str) -> str | None:
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None:
            return None
        area_id = entry.area_id
        if area_id is None and entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)
            area_id = device.area_id if device else None
        if area_id is None:
            return None
        area = ar.async_get(self.hass).async_get_area(area_id)
        return area.name if area else None

    def _has_blaster_entities(self) -> bool:
        return bool(
            self.hass.states.async_entity_ids("remote")
            or self.hass.states.async_entity_ids("infrared")
        )

    async def _test_command_keys(self) -> list[str]:
        device_data = await self._device_data()
        return [
            command_path_to_key(path)
            for path in flatten_command_paths(device_data.get("commands", {}))
        ]

    async def _current_test_command(self) -> str:
        keys = await self._test_command_keys()
        if self._test_command in keys:
            return self._test_command
        normalized = {
            key.casefold().replace(" ", "").replace("_", ""): key for key in keys
        }
        for preferred, _label in TEST_COMMAND_PRIORITIES:
            match = normalized.get(preferred.casefold().replace("_", ""))
            if match:
                return match
        return keys[0] if keys else ""

    async def _test_placeholders(self) -> dict[str, str]:
        codesets = await self._brand_codesets()
        codes = [int(item["code"]) for item in codesets]
        code = int(self._data[CONF_DEVICE_CODE])
        index = codes.index(code) if code in codes else -1
        current = codesets[index] if index >= 0 else None
        command = await self._current_test_command()
        controller = self._data[CONF_CONTROLLER]
        return {
            "noun": PLATFORM_NOUNS[self._data[CONF_PLATFORM]],
            "brand": self._data.get("manufacturer", ""),
            "model": ", ".join(current["models"][:3]) if current else "",
            "code": str(code),
            "position": f"{index + 1} of {len(codes)}" if index >= 0 else "",
            "next_position": f"{index + 2} of {len(codes)}" if index >= 0 else "",
            "command": _pretty_command(command) if command else "—",
            "via": self._data.get(CONF_CONTROLLER_DATA, ""),
            "compat": _compat_note(
                current["supported_controller"] if current else None, controller
            ),
            "status": self._test_status,
        }

    async def _next_code(self) -> int | None:
        codes = [int(item["code"]) for item in await self._brand_codesets()]
        code = int(self._data[CONF_DEVICE_CODE])
        if code in codes and codes.index(code) + 1 < len(codes):
            return codes[codes.index(code) + 1]
        return None

    # ── step 1: device type ──────────────────────────────────────────────────

    async def async_step_user(self, user_input=None):
        counts = {}
        for platform in PLATFORMS:
            counts[f"{platform}_count"] = str(
                len(await self.hass.async_add_executor_job(load_catalog, platform))
            )
        return self.async_show_menu(
            step_id="user",
            menu_options=[
                "type_climate",
                "type_media_player",
                "type_fan",
                "type_light",
            ],
            description_placeholders=counts,
        )

    async def _start_platform(self, platform: str):
        self._data = {CONF_PLATFORM: platform}
        return await self.async_step_blaster()

    async def async_step_type_climate(self, user_input=None):
        return await self._start_platform("climate")

    async def async_step_type_media_player(self, user_input=None):
        return await self._start_platform("media_player")

    async def async_step_type_fan(self, user_input=None):
        return await self._start_platform("fan")

    async def async_step_type_light(self, user_input=None):
        return await self._start_platform("light")

    # ── step 2: blaster ──────────────────────────────────────────────────────

    async def async_step_blaster(self, user_input=None):
        if not self._has_blaster_entities():
            return await self.async_step_blaster_other()
        return self.async_show_menu(
            step_id="blaster",
            menu_options=["blaster_entity", "blaster_other"],
        )

    async def async_step_blaster_entity(self, user_input=None):
        errors: dict[str, str] = {}
        if user_input is not None:
            entity_id = (user_input.get(CONF_BLASTER) or "").strip()
            if not entity_id:
                errors[CONF_BLASTER] = "blaster_required"
            else:
                self._blaster_area = self._area_name(entity_id)
                if entity_id.startswith("infrared."):
                    self._set_target("Infrared", entity_id)
                    return await self.async_step_brand()
                controller = self._remote_controller(entity_id)
                if controller is None:
                    self._pending_remote = entity_id
                    return await self.async_step_remote_type()
                self._set_target(controller, entity_id)
                return await self.async_step_brand()

        current = self._data.get(CONF_CONTROLLER_DATA, "")
        if not (current.startswith("remote.") or current.startswith("infrared.")):
            current = ""
        return self.async_show_form(
            step_id="blaster_entity",
            data_schema=vol.Schema(
                {
                    _optional_entity_key(CONF_BLASTER, current): selector.EntitySelector(
                        selector.EntitySelectorConfig(
                            filter=[{"domain": "remote"}, {"domain": "infrared"}],
                            multiple=False,
                        )
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_remote_type(self, user_input=None):
        if user_input is not None:
            self._set_target(user_input[CONF_CONTROLLER], self._pending_remote)
            return await self.async_step_brand()
        return self.async_show_form(
            step_id="remote_type",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CONTROLLER): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(REMOTE_TARGET_CONTROLLERS),
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
            description_placeholders={"entity": self._pending_remote},
        )

    async def async_step_blaster_other(self, user_input=None):
        return self.async_show_menu(
            step_id="blaster_other",
            menu_options=list(OTHER_METHODS),
        )

    async def _start_method(self, option: str):
        self._data[CONF_CONTROLLER] = OTHER_METHODS[option]
        self._data.pop(CONF_INFRARED_ENTITY, None)
        self._blaster_area = None
        return await self.async_step_method()

    async def async_step_other_mqtt(self, user_input=None):
        return await self._start_method("other_mqtt")

    async def async_step_other_esphome(self, user_input=None):
        return await self._start_method("other_esphome")

    async def async_step_other_lookin(self, user_input=None):
        return await self._start_method("other_lookin")

    async def async_step_other_ufor11(self, user_input=None):
        return await self._start_method("other_ufor11")

    async def async_step_other_tuya(self, user_input=None):
        return await self._start_method("other_tuya")

    async def async_step_method(self, user_input=None):
        controller = self._data[CONF_CONTROLLER]
        label, example, hint = METHOD_HELP[controller]
        errors: dict[str, str] = {}
        if user_input is not None:
            value = (user_input.get(CONF_CONTROLLER_DATA) or "").strip()
            if not value:
                errors[CONF_CONTROLLER_DATA] = "method_required"
            else:
                self._set_target(controller, value)
                return await self.async_step_brand()

        current = self._data.get(CONF_CONTROLLER_DATA, "")
        if current.startswith("remote.") or current.startswith("infrared."):
            current = ""
        return self.async_show_form(
            step_id="method",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CONTROLLER_DATA, default=current): selector.TextSelector(
                        selector.TextSelectorConfig(multiline=False)
                    )
                }
            ),
            errors=errors,
            description_placeholders={
                "label": label,
                "example": example,
                "hint": hint,
                "controller": "UFO-R11" if controller == "UFOR11" else controller,
            },
        )

    # ── step 3: brand + model ────────────────────────────────────────────────

    async def async_step_brand(self, user_input=None):
        if user_input is not None:
            if user_input["manufacturer"] != self._data.get("manufacturer"):
                self._data.pop(CONF_DEVICE_CODE, None)
            self._data["manufacturer"] = user_input["manufacturer"]
            return await self.async_step_model()

        catalog = await self._catalog()
        counts: dict[str, int] = {}
        for item in catalog:
            counts[item["manufacturer"]] = counts.get(item["manufacturer"], 0) + 1
        options = [
            selector.SelectOptionDict(
                value=name,
                label=f"{name} ({n} codeset{'s' if n != 1 else ''})",
            )
            for name, n in sorted(counts.items(), key=lambda kv: kv[0].casefold())
        ]
        brand_key = (
            vol.Required("manufacturer", default=self._data["manufacturer"])
            if self._data.get("manufacturer") in counts
            else vol.Required("manufacturer")
        )
        return self.async_show_form(
            step_id="brand",
            data_schema=vol.Schema(
                {
                    brand_key: selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=options,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                            sort=False,
                        )
                    )
                }
            ),
            description_placeholders={
                "noun": PLATFORM_NOUNS[self._data[CONF_PLATFORM]],
                "count": str(len(catalog)),
            },
        )

    async def async_step_model(self, user_input=None):
        if user_input is not None:
            choice = user_input[CONF_DEVICE_CODE]
            if choice == BACK_TO_BRAND:
                return await self.async_step_brand()
            self._data[CONF_DEVICE_CODE] = int(choice)
            self._test_command = None
            self._test_status = ""
            self._tested_command = None
            return await self.async_step_test()

        controller = self._data[CONF_CONTROLLER]
        codesets = await self._brand_codesets()
        options = [
            selector.SelectOptionDict(value=BACK_TO_BRAND, label="‹ Choose a different brand")
        ]
        for item in codesets:
            models = ", ".join(item["models"][:3]) + ("…" if len(item["models"]) > 3 else "")
            tag = "" if _is_native(item["supported_controller"], controller) else " · auto-converted"
            star = " ★" if item.get("custom") else ""
            options.append(
                selector.SelectOptionDict(
                    value=str(item["code"]),
                    label=f"{models} — codeset {item['code']}{tag}{star}",
                )
            )

        current = str(self._data.get(CONF_DEVICE_CODE, ""))
        valid = {o["value"] for o in options}
        default = current if current in valid else (options[1]["value"] if len(options) > 1 else BACK_TO_BRAND)
        mode = (
            selector.SelectSelectorMode.LIST
            if len(options) <= 8
            else selector.SelectSelectorMode.DROPDOWN
        )
        return self.async_show_form(
            step_id="model",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_DEVICE_CODE, default=default): selector.SelectSelector(
                        selector.SelectSelectorConfig(options=options, mode=mode, sort=False)
                    )
                }
            ),
            description_placeholders={
                "brand": self._data["manufacturer"],
                "count": str(len(codesets)),
            },
        )

    # ── step 4: test ─────────────────────────────────────────────────────────

    async def async_step_test(self, user_input=None):
        return self.async_show_menu(
            step_id="test",
            menu_options=["send_test", "change_command", "skip_test"],
            description_placeholders=await self._test_placeholders(),
        )

    async def async_step_send_test(self, user_input=None):
        command_key = await self._current_test_command()
        try:
            if not command_key:
                raise ValueError("this codeset has no commands to test")
            device_data = await self._device_data()
            command = get_command_value_at_path(
                device_data.get("commands", {}), tuple(command_key.split(" / "))
            )
            if command is None:
                raise ValueError("the test command is missing from this codeset")
            controller = get_controller(
                self.hass,
                self._data[CONF_CONTROLLER],
                device_data["commandsEncoding"],
                self._data[CONF_CONTROLLER_DATA],
                DEFAULT_DELAY,
            )
            await controller.send(command)
        except Exception as err:  # noqa: BLE001
            self._test_status = f"\n\n**Couldn't send the test:** {err}"
            return await self.async_step_test()

        self._test_command = command_key
        self._test_status = ""
        options = ["test_worked"]
        if await self._next_code() is not None:
            options.append("test_next")
        options += ["test_retry", "test_pick_model"]
        placeholders = await self._test_placeholders()
        placeholders["outcome"] = (
            f"Many {placeholders['brand']} models share codes, so if nothing "
            "happened, step through the next codeset — each try takes a second."
            if "test_next" in options
            else f"This is the last {placeholders['brand']} codeset. If nothing "
            "happened, try another command, check the blaster can see the device, "
            "or choose another model."
        )
        return self.async_show_menu(
            step_id="test_result",
            menu_options=options,
            description_placeholders=placeholders,
        )

    async def async_step_test_worked(self, user_input=None):
        self._tested_command = self._test_command
        return await self.async_step_finish()

    async def async_step_test_next(self, user_input=None):
        next_code = await self._next_code()
        if next_code is None:
            return await self.async_step_test()
        self._data[CONF_DEVICE_CODE] = next_code
        self._test_command = None
        return await self.async_step_send_test()

    async def async_step_test_retry(self, user_input=None):
        return await self.async_step_test()

    async def async_step_test_pick_model(self, user_input=None):
        return await self.async_step_model()

    async def async_step_skip_test(self, user_input=None):
        self._tested_command = None
        return await self.async_step_finish()

    async def async_step_change_command(self, user_input=None):
        if user_input is not None:
            self._test_command = user_input[CONF_TEST_COMMAND]
            self._test_status = ""
            return await self.async_step_test()

        keys = await self._test_command_keys()
        return self.async_show_form(
            step_id="change_command",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_TEST_COMMAND, default=await self._current_test_command()
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=k, label=_pretty_command(k))
                                for k in keys
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                            sort=False,
                        )
                    )
                }
            ),
        )

    # ── step 5: finish ───────────────────────────────────────────────────────

    async def async_step_finish(self, user_input=None):
        platform = self._data[CONF_PLATFORM]

        if user_input is not None:
            advanced = user_input.pop(CONF_ADVANCED, {}) or {}
            data = {**self._data, **user_input, **advanced}
            data[CONF_NAME] = data[CONF_NAME].strip() or infer_title(data)
            data[CONF_DEVICE_CODE] = int(data[CONF_DEVICE_CODE])
            data[CONF_DELAY] = float(data.get(CONF_DELAY, DEFAULT_DELAY))
            data["unique_id"] = uuid.uuid4().hex
            await self.async_set_unique_id(data["unique_id"])
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=data[CONF_NAME], data=data)

        noun = PLATFORM_NOUNS[platform]
        default_name = (
            f"{self._blaster_area} {noun}"
            if self._blaster_area
            else f"{self._data.get('manufacturer', '')} {noun}".strip()
        )

        schema: dict[Any, Any] = {vol.Required(CONF_NAME, default=default_name): str}
        if platform == "climate":
            schema[vol.Optional(CONF_TEMPERATURE_SENSOR)] = _temperature_sensor_selector()
            schema[vol.Optional(CONF_HUMIDITY_SENSOR)] = _humidity_sensor_selector()

        advanced: dict[Any, Any] = {
            vol.Optional(CONF_DELAY, default=DEFAULT_DELAY): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=10,
                    step=0.1,
                    unit_of_measurement="s",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(CONF_POWER_SENSOR): _entity_selector(),
        }
        if platform == "climate":
            advanced[vol.Optional(CONF_POWER_SENSOR_RESTORE_STATE, default=False)] = bool
            advanced[
                vol.Optional(CONF_HVAC_ACTION_SENSOR)
            ] = _hvac_action_sensor_selector()
            advanced[vol.Optional(CONF_PASSIVE_MODE, default=False)] = bool
            advanced[
                vol.Optional(CONF_TEMPERATURE_UNIT, default=TEMPERATURE_UNIT_AUTO)
            ] = _temperature_unit_selector()
        if platform == "media_player":
            advanced[
                vol.Optional(CONF_DEVICE_CLASS, default=DEFAULT_DEVICE_CLASS)
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=MEDIA_DEVICE_CLASSES,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    custom_value=True,
                )
            )
            advanced[vol.Optional(CONF_SOURCE_NAMES, default="")] = selector.TextSelector(
                selector.TextSelectorConfig(multiline=True)
            )
        schema[vol.Required(CONF_ADVANCED)] = section(
            vol.Schema(advanced), {"collapsed": True}
        )

        if self._tested_command:
            verified = (
                f"✅ Codeset {self._data[CONF_DEVICE_CODE]} works with your {noun} "
                f"({_pretty_command(self._tested_command)} confirmed)."
            )
        else:
            verified = (
                "Test skipped. You can test commands later from the device's "
                "Configure menu."
            )
        return self.async_show_form(
            step_id="finish",
            data_schema=vol.Schema(schema),
            description_placeholders={"verified": verified},
        )

    @staticmethod
    def async_get_options_flow(config_entry):
        return ARSmartIROptionsFlow(config_entry)


class ARSmartIROptionsFlow(config_entries.OptionsFlow):
    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry
        self._learn_status: str = ""
        self._draft_data: dict[str, Any] = {}

    def _get_current_data(self) -> dict[str, Any]:
        return {
            **self._config_entry.data,
            **self._config_entry.options,
            **self._draft_data,
        }

    # ── step: init (main options page) ───────────────────────────────────────

    async def async_step_init(self, user_input=None):
        errors = {}

        data = self._get_current_data()
        override_data = parse_command_overrides(data.get(CONF_COMMAND_OVERRIDES, {}))
        device_data = await async_load_device_data(
            data.get(CONF_DEVICE_CODE),
            data.get(CONF_PLATFORM),
        )
        command_paths = flatten_command_paths(device_data.get("commands", {}))
        command_options = [
            selector.SelectOptionDict(
                value=command_path_to_key(path),
                label=(
                    f"{command_path_to_key(path)} [saved]"
                    if isinstance(get_command_value_at_path(override_data, path), dict)
                    else command_path_to_key(path)
                ),
            )
            for path in command_paths
        ]
        selected_key = (
            user_input.get(CONF_OVERRIDE_COMMAND)
            if user_input is not None
            else data.get(CONF_OVERRIDE_COMMAND)
            or (command_options[0]["value"] if command_options else "")
        )
        selected_path = tuple(selected_key.split(" / ")) if selected_key else ()
        current_override = (
            get_command_value_at_path(override_data, selected_path)
            if selected_path
            else None
        )
        current_repeat = 1
        current_delay = 0.0
        current_remove = False
        if isinstance(current_override, dict):
            current_repeat = int(current_override.get("repeat_count", 1) or 1)
            current_delay = float(current_override.get("repeat_delay_secs", 0.0) or 0.0)

        if user_input is not None:
            if data.get(CONF_PLATFORM) == "climate":
                # An emptied field is missing from user_input. Store that as None
                # so it overrides a sensor chosen during the initial setup.
                user_input = {CONF_HVAC_ACTION_SENSOR: None, **user_input}

            # Navigate to the learn step if requested.
            if user_input.get(CONF_LEARN_COMMAND):
                # Persist the currently selected command path so the learn
                # step can pre-populate its dropdown to the same selection.
                self._pending_override_command = selected_key
                return await self.async_step_learn()

            if user_input.get(CONF_CONTROLLER) != data.get(CONF_CONTROLLER):
                updated_data = {**data, **user_input}
                updated_data[CONF_CONTROLLER_DATA] = ""
                updated_data.pop(CONF_CONTROLLER_ENTITY, None)
                updated_data.pop(CONF_INFRARED_ENTITY, None)
                self._draft_data = updated_data
                return self.async_show_form(
                    step_id="init",
                    data_schema=vol.Schema(
                        self._build_options_schema(
                            updated_data,
                            command_options,
                            selected_key,
                            current_repeat,
                            current_delay,
                            current_remove,
                        )
                    ),
                    errors=errors,
                )

            cleaned_input = dict(user_input)

            if _controller_target_conflict(cleaned_input):
                errors["base"] = "controller_target_conflict"
                updated_data = {**data, **cleaned_input}
                return self.async_show_form(
                    step_id="init",
                    data_schema=vol.Schema(
                        self._build_options_schema(
                            updated_data,
                            command_options,
                            selected_key,
                            current_repeat,
                            current_delay,
                            current_remove,
                        )
                    ),
                    errors=errors,
                )

            _normalize_controller_target(cleaned_input)

            if not cleaned_input.get(CONF_CONTROLLER_DATA):
                error_key = _controller_target_error_key(
                    cleaned_input.get(CONF_CONTROLLER, "")
                )
                errors[error_key] = "required"
                updated_data = {**data, **cleaned_input}
                return self.async_show_form(
                    step_id="init",
                    data_schema=vol.Schema(
                        self._build_options_schema(
                            updated_data,
                            command_options,
                            selected_key,
                            current_repeat,
                            current_delay,
                            current_remove,
                        )
                    ),
                    errors=errors,
                )

            if selected_path:
                remove_override = bool(user_input.get(CONF_OVERRIDE_REMOVE, False))
                repeat_count = int(user_input.get(CONF_OVERRIDE_REPEAT_COUNT, 1) or 1)
                repeat_delay = float(user_input.get(CONF_OVERRIDE_REPEAT_DELAY, 0.0) or 0.0)

                if remove_override or (
                    repeat_count <= 1
                    and repeat_delay <= 0
                ):
                    override_data = remove_command_override_at_path(
                        override_data,
                        selected_path,
                    )
                else:
                    override_data = set_command_override_at_path(
                        override_data,
                        selected_path,
                        repeat_count,
                        repeat_delay,
                    )

            cleaned_input[CONF_COMMAND_OVERRIDES] = override_data
            cleaned_input[CONF_OVERRIDE_COMMAND] = selected_key
            cleaned_input.pop(CONF_LEARN_COMMAND, None)
            self._draft_data = {}
            return self.async_create_entry(title="", data=cleaned_input)

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                self._build_options_schema(
                    data,
                    command_options,
                    selected_key,
                    current_repeat,
                    current_delay,
                    current_remove,
                )
            ),
            errors=errors,
        )

    # ── step: learn ───────────────────────────────────────────────────────────

    async def async_step_learn(self, user_input=None):
        """
        UI step that lets the user pick a command, point their physical remote
        at the Broadlink device, and capture a live IR code which is then saved
        as a command override.
        """
        errors: dict[str, str] = {}
        data = self._get_current_data()

        # Build command list for the dropdown.
        device_data = await async_load_device_data(
            data.get(CONF_DEVICE_CODE),
            data.get(CONF_PLATFORM),
        )
        command_paths = flatten_command_paths(device_data.get("commands", {}))
        override_data = parse_command_overrides(data.get(CONF_COMMAND_OVERRIDES, {}))
        command_options = [
            selector.SelectOptionDict(
                value=command_path_to_key(path),
                label=(
                    f"{command_path_to_key(path)} [learned]"
                    if isinstance(get_command_value_at_path(override_data, path), dict)
                    else command_path_to_key(path)
                ),
            )
            for path in command_paths
        ]

        # Default the dropdown to whatever was selected on the init page.
        preselected = getattr(self, "_pending_override_command", None) or (
            command_options[0]["value"] if command_options else ""
        )

        if user_input is not None:
            # "Go back" link returns to the main options page.
            if user_input.get(CONF_GO_BACK):
                return await self.async_step_init()

            selected_key: str = user_input.get(CONF_OVERRIDE_COMMAND, preselected)
            broadlink_entity: str = user_input.get(CONF_LEARN_BROADLINK_ENTITY, "")
            timeout: int = int(user_input.get(CONF_LEARN_TIMEOUT, 30))

            if not broadlink_entity:
                errors[CONF_LEARN_BROADLINK_ENTITY] = "required"
            else:
                # Trigger learning via the service handler in __init__.py.
                try:
                    await self.hass.services.async_call(
                        DOMAIN,
                        "learn_command",
                        {
                            "entry_id": self._config_entry.entry_id,
                            "command_path": selected_key,
                            "broadlink_entity": broadlink_entity,
                            "timeout": timeout,
                        },
                        blocking=True,
                    )
                except Exception as err:  # noqa: BLE001
                    self._learn_status = f"Learn failed: {err}"
                    errors["base"] = "learn_failed"
                else:
                    # The service already saved the override and reloaded the
                    # entry.  Let the user know and stay on the learn step so
                    # they can learn another command if they want.
                    self._learn_status = (
                        f"✅ Learned and saved: {selected_key}. "
                        "Point your remote and learn another, or go back to finish."
                    )
                    preselected = selected_key

        return self.async_show_form(
            step_id="learn",
            data_schema=vol.Schema(
                self._build_learn_schema(command_options, preselected, data)
            ),
            errors=errors,
            description_placeholders={
                "status": self._learn_status or (
                    "Select a command, choose your Broadlink or LinkNLink remote "
                    "entity, then click Learn. When prompted, point your physical "
                    "remote at the hub and press the button you want to capture."
                ),
            },
        )

    # ── schema builders ───────────────────────────────────────────────────────

    def _build_options_schema(
        self,
        data: dict[str, Any],
        command_options: list[Any],
        selected_key: str,
        current_repeat: int,
        current_delay: float,
        current_remove: bool,
    ) -> dict[Any, Any]:
        schema: dict[Any, Any] = {
            vol.Optional(
                CONF_NAME,
                default=data.get(CONF_NAME, self._config_entry.title),
            ): str,
            vol.Optional(
                CONF_CONTROLLER,
                default=data.get(CONF_CONTROLLER, CONTROLLERS[0]),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=CONTROLLERS,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
        }

        controller = data.get(CONF_CONTROLLER, CONTROLLERS[0])
        if controller == "Infrared":
            schema[
                _optional_entity_key(
                    CONF_INFRARED_ENTITY,
                    data.get(CONF_INFRARED_ENTITY)
                    or data.get(CONF_CONTROLLER_DATA, ""),
                )
            ] = _infrared_entity_selector()
        else:
            _add_controller_target_fields(schema, controller, data)

        if data.get(CONF_PLATFORM) == "climate":
            schema[
                _optional_entity_field(CONF_TEMPERATURE_SENSOR, data)
            ] = _temperature_sensor_selector()
            schema[
                _optional_entity_field(CONF_HUMIDITY_SENSOR, data)
            ] = _humidity_sensor_selector()
            schema[
                _optional_entity_field(CONF_POWER_SENSOR, data)
            ] = _entity_selector()
            schema[
                vol.Optional(
                    CONF_POWER_SENSOR_RESTORE_STATE,
                    default=data.get(CONF_POWER_SENSOR_RESTORE_STATE, False),
                )
            ] = bool
            schema[
                _clearable_entity_field(CONF_HVAC_ACTION_SENSOR, data)
            ] = _hvac_action_sensor_selector()
            schema[
                vol.Optional(
                    CONF_PASSIVE_MODE,
                    default=data.get(CONF_PASSIVE_MODE, False),
                )
            ] = bool
            schema[
                vol.Optional(
                    CONF_TEMPERATURE_UNIT,
                    default=data.get(CONF_TEMPERATURE_UNIT, TEMPERATURE_UNIT_AUTO),
                )
            ] = _temperature_unit_selector()

        if data.get(CONF_PLATFORM) in {"fan", "light", "media_player"}:
            schema[
                _optional_entity_field(CONF_POWER_SENSOR, data)
            ] = _entity_selector()

        if data.get(CONF_PLATFORM) == "media_player":
            schema[
                vol.Optional(
                    CONF_DEVICE_CLASS,
                    default=data.get(CONF_DEVICE_CLASS, DEFAULT_DEVICE_CLASS),
                )
            ] = str
            schema[
                vol.Optional(
                    CONF_SOURCE_NAMES,
                    default=_source_names_default(data.get(CONF_SOURCE_NAMES)),
                )
            ] = selector.TextSelector(
                selector.TextSelectorConfig(
                    multiline=True,
                )
            )

        schema[
            vol.Optional(
                CONF_DELAY,
                default=data.get(CONF_DELAY, DEFAULT_DELAY),
            )
        ] = vol.Coerce(float)

        schema.update(
            {
                vol.Optional(
                    CONF_OVERRIDE_COMMAND,
                    default=selected_key,
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=command_options,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_OVERRIDE_REPEAT_COUNT,
                    default=current_repeat,
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=20)),
                vol.Optional(
                    CONF_OVERRIDE_REPEAT_DELAY,
                    default=current_delay,
                ): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
                vol.Optional(
                    CONF_OVERRIDE_REMOVE,
                    default=current_remove,
                ): bool,
                # ── learn shortcut ────────────────────────────────────────────
                vol.Optional(CONF_LEARN_COMMAND, default=False): bool,
            }
        )

        return schema

    def _build_learn_schema(
        self,
        command_options: list[Any],
        preselected: str,
        data: dict[str, Any],
    ) -> dict[Any, Any]:
        """Schema for the learn step form."""
        # Pre-fill the remote entity from the device's controller_data if the
        # controller is Broadlink or LinkNLink (both expose a learn-capable
        # remote entity), so the user doesn't have to type it.
        default_broadlink = ""
        if data.get(CONF_CONTROLLER) in ("Broadlink", "LinkNLink"):
            default_broadlink = data.get(CONF_CONTROLLER_DATA, "")

        schema: dict[Any, Any] = {
            vol.Optional(
                CONF_OVERRIDE_COMMAND,
                default=preselected,
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=command_options,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
        }

        if default_broadlink:
            schema[
                vol.Optional(
                    CONF_LEARN_BROADLINK_ENTITY,
                    default=default_broadlink,
                )
            ] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain="remote")
            )
        else:
            schema[
                vol.Optional(CONF_LEARN_BROADLINK_ENTITY)
            ] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain="remote")
            )

        schema[
            vol.Optional(CONF_LEARN_TIMEOUT, default=30)
        ] = vol.All(vol.Coerce(int), vol.Range(min=5, max=120))

        schema[vol.Optional(CONF_GO_BACK, default=False)] = bool

        return schema
