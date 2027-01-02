"""Config flow.

The username and password go into the config entry; they are never hard-coded in YAML or
in the source. When the account holds more than one home, the user picks which one to use.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Literal

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .airone import separate_monitor_ids
from .api import NavienSmartApi, NavienSmartAuthError, NavienSmartError
from .ble_mat import CONF_MAT_MODEL, MAT_MODELS, is_mat_entry, transport
from .ble_mat.connection import (
    CONF_MAT_ID,
    MatConnection,
    RegistrationNoStatus,
    RegistrationRefused,
    async_register_mat,
)
from .ble_mat.programs import CONF_CUSTOM_PROGRAMS, CustomProgram, read_program
from .const import (
    CONF_HEATING_ENTITIES,
    CONF_HOME_SEQ,
    CONF_SEPARATE_AIR_MONITORS,
    DOMAIN,
)
from .coordinator import NavienSmartCoordinator

_LOGGER = logging.getLogger(__name__)

USERNAME_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="username")
)
PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)
STEP_USER_SCHEMA = vol.Schema(
    {vol.Required(CONF_USERNAME): USERNAME_SELECTOR, vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR}
)


def _form_schema(schema: vol.Schema) -> Any:
    """Pass a voluptuous schema as `data_schema` on every supported Home Assistant version.

    Home Assistant 2026.11 types `data_schema` as probatio's schema, while 2026.8 to 2026.10
    type it as voluptuous's; the form itself is the same on all of them.
    """
    return schema


class NavienSmartConfigFlow(ConfigFlow, domain=DOMAIN):
    """Username and password, then a home to use if there is more than one."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlowWithReload:
        """Offer the options for the entry's connection type."""
        return NavienSmartOptionsFlow()

    def __init__(self) -> None:
        self._username: str | None = None
        self._password: str | None = None
        self._homes: list[dict[str, Any]] = []
        self._mat_address: str | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the connection type; credentials go straight to the login step."""
        if user_input is not None:
            return await self.async_step_cloud(user_input)
        return self.async_show_menu(step_id="user", menu_options=["cloud", "bluetooth_mat"])

    async def async_step_bluetooth_mat(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick a mat that is advertising and not configured yet."""
        if user_input is not None:
            self._mat_address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(self._mat_address)
            self._abort_if_unique_id_configured()
            return await self.async_step_bluetooth_mat_pair()
        try:
            found = transport.async_discovered_mats(self.hass)
        except Exception as err:
            _LOGGER.debug("블루투스 사용 불가: %s", type(err).__name__)
            return self.async_abort(reason="bluetooth_unavailable")
        configured = self._async_current_ids()
        options = {
            mat.address: f"{mat.name} ({mat.address})"
            for mat in found
            if mat.address not in configured
        }
        if not options:
            return self.async_abort(reason="no_devices")
        return self.async_show_form(
            step_id="bluetooth_mat",
            data_schema=_form_schema(
                vol.Schema({vol.Required(CONF_ADDRESS): vol.In(options)})
            ),
        )

    async def async_step_bluetooth_mat_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect only on submit, with the app closed and the mat in pairing mode."""
        errors: dict[str, str] = {}
        if user_input is not None:
            assert self._mat_address is not None
            try:
                registration = await async_register_mat(self.hass, self._mat_address)
            except RegistrationRefused:
                errors["base"] = "mat_refused"
            except RegistrationNoStatus:
                errors["base"] = "mat_no_status"
            except Exception as err:
                _LOGGER.debug("블루투스 매트 등록 실패: %s", type(err).__name__)
                errors["base"] = "mat_connect_failed"
            else:
                if not registration.is_double:
                    return self.async_abort(reason="single_mat")
                return self.async_create_entry(
                    title="나비엔 온수매트 (블루투스)",
                    data={
                        CONF_ADDRESS: self._mat_address,
                        CONF_MAT_ID: registration.issued_id.hex(),
                    },
                )
        return self.async_show_form(
            step_id="bluetooth_mat_pair",
            data_schema=_form_schema(vol.Schema({})),
            errors=errors,
        )

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The account login."""
        errors: dict[str, str] = {}

        if user_input is not None:
            username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            try:
                session = await self._async_validate(username, password)
            except NavienSmartAuthError as err:
                _LOGGER.debug("인증 실패: %s", err)
                errors["base"] = "invalid_auth"
            except NavienSmartError as err:
                _LOGGER.debug("접속 실패: %s", err)
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(str(session.user_seq))
                self._abort_if_unique_id_configured()

                self._username = username
                self._password = password
                self._homes = session.homes

                if len(self._homes) == 1:
                    return self._create_entry(self._homes[0])
                return await self.async_step_home()

        return self.async_show_form(
            step_id="cloud", data_schema=_form_schema(STEP_USER_SCHEMA), errors=errors
        )

    async def async_step_home(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Shown only when the account holds more than one home."""
        return self._home_form(user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate the existing account before changing its credentials or home."""
        entry = self._get_reconfigure_entry()
        if is_mat_entry(entry):
            return self.async_abort(reason="bluetooth_reconfigure_unsupported")

        errors: dict[str, str] = {}
        username = entry.data.get(CONF_USERNAME, "")
        if user_input is not None:
            username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            try:
                session = await self._async_validate(username, password)
            except NavienSmartAuthError:
                errors["base"] = "invalid_auth"
            except NavienSmartError:
                errors["base"] = "cannot_connect"
            else:
                if entry.unique_id is not None:
                    await self.async_set_unique_id(str(session.user_seq))
                    self._abort_if_unique_id_mismatch()
                self._username = username
                self._password = password
                self._homes = session.homes
                if len(self._homes) == 1:
                    return self._finish_reconfigure(entry, self._homes[0])
                return await self.async_step_reconfigure_home()

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_form_schema(
                vol.Schema(
                    {
                        vol.Required(
                            CONF_USERNAME, description={"suggested_value": username}
                        ): USERNAME_SELECTOR,
                        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
                    }
                )
            ),
            errors=errors,
        )

    async def async_step_reconfigure_home(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose a home from the validated account."""
        return self._home_form(user_input, self._get_reconfigure_entry())

    def _home_form(
        self, user_input: dict[str, Any] | None, entry: ConfigEntry | None = None
    ) -> ConfigFlowResult:
        homes = {str(home["homeSeq"]): home for home in self._homes}
        errors: dict[str, str] = {}
        if user_input is not None:
            home = homes.get(str(user_input[CONF_HOME_SEQ]))
            if home is not None:
                if entry is None:
                    return self._create_entry(home)
                return self._finish_reconfigure(entry, home)
            errors["base"] = "invalid_home"

        options = {
            key: f"{home.get('nickname') or 'home'} (기기 {len(home.get('devices') or [])}대)"
            for key, home in homes.items()
        }
        current = str(entry.data.get(CONF_HOME_SEQ, "")) if entry else ""
        description = {"suggested_value": current} if current in options else None
        return self.async_show_form(
            step_id="reconfigure_home" if entry else "home",
            data_schema=_form_schema(
                vol.Schema({vol.Required(CONF_HOME_SEQ, description=description): vol.In(options)})
            ),
            errors=errors,
        )

    def _finish_reconfigure(
        self, entry: ConfigEntry, home: dict[str, Any]
    ) -> ConfigFlowResult:
        new_home_seq = int(home["homeSeq"])
        title_kwargs: dict[str, Any] = {}
        if (
            new_home_seq != entry.data.get(CONF_HOME_SEQ)
            and entry.title.startswith("나비엔 스마트 (")
            and entry.title.endswith(")")
        ):
            title_kwargs["title"] = f"나비엔 스마트 ({home.get('nickname') or 'home'})"
        return self.async_update_reload_and_abort(
            entry,
            data_updates={
                CONF_USERNAME: self._username,
                CONF_PASSWORD: self._password,
                CONF_HOME_SEQ: new_home_seq,
            },
            **title_kwargs,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Entry point for re-authentication.

        Raising `ConfigEntryAuthFailed` makes HA open the flow with `SOURCE_REAUTH` and look
        for **`async_step_reauth`**. With only a confirmation step and no entry point here,
        the flow never opens, and a user who changed their password would have to delete
        and reinstall the integration — losing every entity id and all long-term statistics.

        `entry_data` is otherwise unused; the username is read from the existing entry below.
        A Bluetooth entry has no account to log in to.
        """
        if CONF_MAT_ID in entry_data:
            return self.async_abort(reason="bluetooth_reauth_unsupported")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Used when the password changed or the session keeps failing."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()

        if user_input is not None:
            try:
                session = await self._async_validate(
                    entry.data[CONF_USERNAME], user_input[CONF_PASSWORD]
                )
            except NavienSmartAuthError:
                errors["base"] = "invalid_auth"
            except NavienSmartError:
                errors["base"] = "cannot_connect"
            else:
                if entry.unique_id is not None:
                    await self.async_set_unique_id(str(session.user_seq))
                    self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_form_schema(vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR})),
            description_placeholders={CONF_USERNAME: entry.data[CONF_USERNAME]},
            errors=errors,
        )

    async def _async_validate(self, username: str, password: str) -> Any:
        http = async_create_clientsession(self.hass, auto_cleanup=False)
        try:
            api = NavienSmartApi(http, username, password)
            return await api.async_login()
        finally:
            http.detach()

    def _create_entry(self, home: dict[str, Any]) -> ConfigFlowResult:
        assert self._username is not None and self._password is not None
        return self.async_create_entry(
            title=f"나비엔 스마트 ({home.get('nickname') or 'home'})",
            data={
                CONF_USERNAME: self._username,
                CONF_PASSWORD: self._password,
                CONF_HOME_SEQ: int(home["homeSeq"]),
            },
        )


class NavienSmartOptionsFlow(OptionsFlowWithReload):
    """Select cloud heating entities and separate air monitors, or configure a mat's name and
    custom programs.
    """

    def __init__(self) -> None:
        super().__init__()
        # The Airones the open form offers, by device id.
        self._airones: dict[str, str] = {}
        self._program_number = "1"
        self._program: CustomProgram = {"left": [], "right": []}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Store the selections; Home Assistant reloads changed options.

        The stored lists are suggested values, not defaults: voluptuous fills a default in
        when the field is omitted, and an omitted field has to clear the selection.

        The Airones are known only while the entry is loaded. A stored one the form did not
        offer stays stored.
        """
        if is_mat_entry(self.config_entry):
            return await self.async_step_mat_menu(user_input)
        if user_input is not None:
            options = dict(self.config_entry.options)
            options[CONF_HEATING_ENTITIES] = user_input.get(CONF_HEATING_ENTITIES, [])
            if self._airones:
                chosen = user_input.get(CONF_SEPARATE_AIR_MONITORS, [])
                previous = separate_monitor_ids(options)
                # The stored order is kept, so an unchanged choice stays equal and does not reload.
                monitors = [
                    item for item in previous if item in chosen or item not in self._airones
                ]
                monitors.extend(item for item in chosen if item not in previous)
                if monitors or CONF_SEPARATE_AIR_MONITORS in options:
                    options[CONF_SEPARATE_AIR_MONITORS] = monitors
            return self.async_create_entry(data=options)
        stored = self.config_entry.options.get(CONF_HEATING_ENTITIES, [])
        fields: dict[Any, Any] = {
            vol.Optional(
                CONF_HEATING_ENTITIES,
                description={"suggested_value": stored},
            ): EntitySelector(EntitySelectorConfig(domain="climate", multiple=True))
        }
        if self.config_entry.state is ConfigEntryState.LOADED:
            coordinator: NavienSmartCoordinator = self.config_entry.runtime_data
            self._airones = {
                device.device_id: f"{device.nickname} ({device.model_name})"
                for device in coordinator.airone.values()
            }
        if self._airones:
            selected = [
                item
                for item in separate_monitor_ids(self.config_entry.options)
                if item in self._airones
            ]
            fields[
                vol.Optional(
                    CONF_SEPARATE_AIR_MONITORS,
                    description={"suggested_value": selected},
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=device_id, label=label)
                        for device_id, label in self._airones.items()
                    ],
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                )
            )
        return self.async_show_form(
            step_id="init", data_schema=_form_schema(vol.Schema(fields))
        )

    async def async_step_mat_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="mat_menu", menu_options=["mat_model", "custom_program"]
        )

    async def async_step_mat_model(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Store the product name; omitting the optional field clears it."""
        if user_input is not None:
            options = dict(self.config_entry.options)
            if CONF_MAT_MODEL in user_input:
                options[CONF_MAT_MODEL] = user_input[CONF_MAT_MODEL]
            else:
                options.pop(CONF_MAT_MODEL, None)
            return self.async_create_entry(data=options)
        stored = self.config_entry.options.get(CONF_MAT_MODEL)
        return self.async_show_form(
            step_id="mat_model",
            data_schema=_form_schema(
                vol.Schema(
                    {
                        vol.Optional(
                            CONF_MAT_MODEL,
                            description={"suggested_value": stored},
                        ): SelectSelector(
                            SelectSelectorConfig(
                                options=MAT_MODELS, mode=SelectSelectorMode.DROPDOWN
                            )
                        )
                    }
                )
            ),
        )

    async def async_step_custom_program(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick a local program, or remove only that program."""
        conn = getattr(self.config_entry, "runtime_data", None)
        status = getattr(conn, "status", None)
        if status is not None and status.custom_sleep_running:
            return self.async_abort(reason="custom_sleep_running")
        if user_input is not None:
            self._program_number = user_input["program"]
            if user_input.get("reset", False):
                return self._save_custom_program(None)
            self._program = read_program(
                self.config_entry.options, self._program_number
            ) or {"left": [], "right": []}
            return await self.async_step_custom_left()
        return self.async_show_form(
            step_id="custom_program",
            data_schema=_form_schema(
                vol.Schema(
                    {
                        vol.Required("program", default="1"): SelectSelector(
                            SelectSelectorConfig(
                                options=["1", "2", "3"],
                                translation_key="custom_program",
                                mode=SelectSelectorMode.DROPDOWN,
                            )
                        ),
                        vol.Required("reset", default=False): bool,
                    }
                )
            ),
        )

    async def async_step_custom_left(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._custom_side_menu("left")

    async def async_step_custom_right(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._custom_side_menu("right")

    async def async_step_custom_left_add(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._custom_section_form("left", user_input)

    async def async_step_custom_right_add(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._custom_section_form("right", user_input)

    async def async_step_custom_left_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._program["left"].pop()
        return self._custom_side_menu("left")

    async def async_step_custom_right_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._program["right"].pop()
        return self._custom_side_menu("right")

    async def async_step_custom_left_clear(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._program["left"].clear()
        return self._custom_side_menu("left")

    async def async_step_custom_right_clear(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._program["right"].clear()
        return self._custom_side_menu("right")

    async def async_step_custom_copy_left(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._program["right"] = [section.copy() for section in self._program["left"]]
        return self._custom_side_menu("right")

    async def async_step_custom_save(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._save_custom_program(self._program)

    def _custom_temperature_range(self) -> tuple[int, int]:
        conn: MatConnection | None = getattr(self.config_entry, "runtime_data", None)
        if conn is not None:
            if conn.status is not None and conn.status.reads_capabilities:
                return conn.status.heat_range
            if conn.stored_status is not None:
                return conn.stored_status.heat_range
        return (25, 50)

    def _custom_side_menu(self, side: Literal["left", "right"]) -> ConfigFlowResult:
        rows = self._program[side]
        total = sum(section["hours"] for section in rows)
        low, high = self._custom_temperature_range()
        sections = ", ".join(
            f"{index}구간 {section['hours']}시간 {section['temperature']}도"
            + (" (범위 밖)" if not low <= section["temperature"] <= high else "")
            for index, section in enumerate(rows, 1)
        ) or "구간이 없어 사용하지 않습니다."
        outside_range = any(
            not low <= section["temperature"] <= high
            for side_sections in (self._program["left"], self._program["right"])
            for section in side_sections
        )
        menu_options = []
        if len(rows) < 5 and total < 12:
            menu_options.append(f"custom_{side}_add")
        if rows:
            menu_options.extend([f"custom_{side}_remove", f"custom_{side}_clear"])
        if side == "left":
            menu_options.append("custom_right")
        else:
            if self._program["left"]:
                menu_options.append("custom_copy_left")
            menu_options.append("custom_left")
            if self._program["left"] or rows:
                menu_options.append("custom_save")
        return self.async_show_menu(
            step_id=f"custom_{side}",
            menu_options=menu_options,
            description_placeholders={
                "sections": sections,
                "total": str(total),
                "remaining": str(12 - total),
                "warning": (
                    "온도 범위 밖의 구간이 있어 이 프로그램을 시작할 수 없습니다."
                    if outside_range else ""
                ),
            },
        )

    def _custom_section_form(
        self, side: Literal["left", "right"], user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        rows = self._program[side]
        if user_input is not None:
            rows.append({
                "hours": int(user_input["hours"]),
                "temperature": int(user_input["temperature"]),
            })
            return self._custom_side_menu(side)
        remaining = 12 - sum(section["hours"] for section in rows)
        low, high = self._custom_temperature_range()
        temperature = rows[-1]["temperature"] if rows else 30
        if not low <= temperature <= high:
            temperature = 30 if low <= 30 <= high else low
        fields = {
            vol.Required("hours", default="1"): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=str(hour), label=f"{hour}시간")
                        for hour in range(1, remaining + 1)
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required("temperature", default=str(temperature)): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=str(degree), label=f"{degree}도")
                        for degree in range(low, high + 1)
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
        }
        return self.async_show_form(
            step_id=f"custom_{side}_add",
            data_schema=_form_schema(vol.Schema(fields)),
            description_placeholders={"section": str(len(rows) + 1), "remaining": str(remaining)},
        )

    def _save_custom_program(self, program: CustomProgram | None) -> ConfigFlowResult:
        options = dict(self.config_entry.options)
        stored = options.get(CONF_CUSTOM_PROGRAMS)
        programs = dict(stored) if isinstance(stored, dict) else {}
        if program is None:
            programs.pop(self._program_number, None)
        else:
            programs[self._program_number] = program
        options[CONF_CUSTOM_PROGRAMS] = programs
        return self.async_create_entry(data=options)
