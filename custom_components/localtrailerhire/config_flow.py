"""Config flow for Local Trailer Hire integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow, FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import async_provider_identity, identity_conflict
from .api import APIError, AuthenticationError, SharetribeFlexAPI
from .const import (
    CONF_ARCHIVE_MESSAGES,
    CONF_AUTO_REVIEW,
    CONF_AUTO_REVIEW_CONTENT,
    CONF_AUTO_REVIEW_RATING,
    CONF_CLIENT_ID,
    CONF_CUSTOMER_HISTORY_RETENTION,
    CONF_INCLUDE_BOOKING_LISTS,
    CONF_INCLUDE_SENSITIVE,
    CONF_LAST_TRANSITIONS,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    DEFAULT_ARCHIVE_MESSAGES,
    DEFAULT_AUTO_REVIEW,
    DEFAULT_CUSTOMER_HISTORY_RETENTION,
    DEFAULT_INCLUDE_BOOKING_LISTS,
    DEFAULT_INCLUDE_SENSITIVE,
    DEFAULT_LAST_TRANSITIONS,
    DEFAULT_REVIEW_CONTENT,
    DEFAULT_REVIEW_RATING,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOCALTRAILERHIRE_CLIENT_ID,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    RETENTION_OPTIONS,
)

_LOGGER = logging.getLogger(__name__)


async def _validate_account(session: Any, **kwargs: Any) -> tuple[str | None, str | None, str | None]:
    """Use one session for authentication and account lookup."""
    api = SharetribeFlexAPI(session=session, **kwargs)
    try:
        await api.authenticate()
        return await async_provider_identity(api), api.refresh_token, None
    except AuthenticationError:
        return None, None, "invalid_auth"
    except APIError:
        return None, api.refresh_token, "cannot_connect"


class LocalTrailerHireConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Local Trailer Hire."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._client_id: str | None = None
        self._username: str | None = None
        self._password: str | None = None
        self._refresh_token: str | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Client id is hardcoded — LocalTrailerHire is a single marketplace.
            self._client_id = LOCALTRAILERHIRE_CLIENT_ID
            self._username = user_input.get(CONF_USERNAME)
            self._password = user_input.get(CONF_PASSWORD)
            self._refresh_token = user_input.get(CONF_REFRESH_TOKEN)

            # Validate that we have either username/password or refresh_token
            has_password_creds = self._username and self._password
            has_refresh_token = bool(self._refresh_token)

            if not has_password_creds and not has_refresh_token:
                errors["base"] = "missing_credentials"
            else:
                # Only create an entry once the provider confirms account identity.
                try:
                    session = async_get_clientsession(self.hass)
                    unique_id, new_refresh_token, error_code = await _validate_account(
                        session=session,
                        client_id=self._client_id,
                        username=self._username,
                        password=self._password,
                        refresh_token=self._refresh_token,
                    )

                    if unique_id:
                        # Store the refresh token from successful auth
                        if new_refresh_token:
                            self._refresh_token = new_refresh_token

                        await self.async_set_unique_id(unique_id)
                        self._abort_if_unique_id_configured()

                        return await self.async_step_options()
                    else:
                        errors["base"] = error_code or "invalid_auth"

                except AbortFlow:
                    raise
                except Exception as err:
                    _LOGGER.error("Unexpected setup error: %s", type(err).__name__)
                    errors["base"] = "unknown"

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_USERNAME): str,
                    vol.Optional(CONF_PASSWORD): str,
                    vol.Optional(CONF_REFRESH_TOKEN): str,
                }
            ),
            errors=errors,
            description_placeholders={"auth_note": "Enter username/password OR a refresh token"},
        )

    async def async_step_options(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle the options step."""
        if user_input is not None:
            # Create the config entry
            data = {
                CONF_CLIENT_ID: self._client_id,
                CONF_REFRESH_TOKEN: self._refresh_token,
            }

            # Only store username/password if provided (for re-auth fallback)
            if self._username:
                data[CONF_USERNAME] = self._username
            if self._password and not self._refresh_token:
                data[CONF_PASSWORD] = self._password

            # Get transitions - empty string means no filter (fetch all)
            transitions_input = user_input.get(CONF_LAST_TRANSITIONS, "")
            if isinstance(transitions_input, str):
                transitions_input = transitions_input.strip()

            options = {
                CONF_SCAN_INTERVAL: user_input.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                CONF_LAST_TRANSITIONS: transitions_input,
                CONF_INCLUDE_SENSITIVE: user_input.get(
                    CONF_INCLUDE_SENSITIVE, DEFAULT_INCLUDE_SENSITIVE
                ),
                CONF_INCLUDE_BOOKING_LISTS: user_input.get(
                    CONF_INCLUDE_BOOKING_LISTS, DEFAULT_INCLUDE_BOOKING_LISTS
                ),
                CONF_CUSTOMER_HISTORY_RETENTION: user_input.get(
                    CONF_CUSTOMER_HISTORY_RETENTION, DEFAULT_CUSTOMER_HISTORY_RETENTION
                ),
                CONF_ARCHIVE_MESSAGES: user_input.get(
                    CONF_ARCHIVE_MESSAGES, DEFAULT_ARCHIVE_MESSAGES
                ),
                CONF_AUTO_REVIEW: user_input.get(CONF_AUTO_REVIEW, DEFAULT_AUTO_REVIEW),
                CONF_AUTO_REVIEW_RATING: user_input.get(
                    CONF_AUTO_REVIEW_RATING, DEFAULT_REVIEW_RATING
                ),
                CONF_AUTO_REVIEW_CONTENT: user_input.get(
                    CONF_AUTO_REVIEW_CONTENT, DEFAULT_REVIEW_CONTENT
                ),
            }

            return self.async_create_entry(
                title="Local Trailer Hire",
                data=data,
                options=options,
            )

        # Default is empty = no filter, determine upcoming by dates only
        default_transitions = ",".join(DEFAULT_LAST_TRANSITIONS) if DEFAULT_LAST_TRANSITIONS else ""

        return self.async_show_form(
            step_id="options",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL),
                    ),
                    vol.Optional(
                        CONF_LAST_TRANSITIONS,
                        default=default_transitions,
                    ): str,
                    vol.Optional(
                        CONF_INCLUDE_SENSITIVE,
                        default=DEFAULT_INCLUDE_SENSITIVE,
                    ): bool,
                    vol.Optional(
                        CONF_INCLUDE_BOOKING_LISTS,
                        default=DEFAULT_INCLUDE_BOOKING_LISTS,
                    ): bool,
                    vol.Optional(
                        CONF_CUSTOMER_HISTORY_RETENTION,
                        default=DEFAULT_CUSTOMER_HISTORY_RETENTION,
                    ): vol.In(RETENTION_OPTIONS),
                    vol.Optional(
                        CONF_ARCHIVE_MESSAGES,
                        default=DEFAULT_ARCHIVE_MESSAGES,
                    ): bool,
                    vol.Optional(CONF_AUTO_REVIEW, default=DEFAULT_AUTO_REVIEW): bool,
                    vol.Optional(CONF_AUTO_REVIEW_RATING, default=DEFAULT_REVIEW_RATING): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=5)
                    ),
                    vol.Optional(CONF_AUTO_REVIEW_CONTENT, default=DEFAULT_REVIEW_CONTENT): vol.All(
                        str, vol.Length(min=1)
                    ),
                }
            ),
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Handle reauthorization."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle reauthorization confirmation."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                session = async_get_clientsession(self.hass)
                unique_id, new_refresh_token, error_code = await _validate_account(
                    session=session,
                    client_id=LOCALTRAILERHIRE_CLIENT_ID,
                    username=user_input.get(CONF_USERNAME),
                    password=user_input.get(CONF_PASSWORD),
                    refresh_token=user_input.get(CONF_REFRESH_TOKEN),
                )

                if unique_id:
                    # Update the config entry
                    entry = self.hass.config_entries.async_get_entry(
                        self.context.get("entry_id", "")
                    )
                    if entry:
                        if identity_conflict(self.hass, entry, unique_id):
                            return self.async_abort(reason="wrong_account")
                        data = dict(entry.data)
                        data[CONF_CLIENT_ID] = LOCALTRAILERHIRE_CLIENT_ID
                        if new_refresh_token:
                            data[CONF_REFRESH_TOKEN] = new_refresh_token
                        if user_input.get(CONF_USERNAME):
                            data[CONF_USERNAME] = user_input[CONF_USERNAME]
                        if user_input.get(CONF_PASSWORD) and not new_refresh_token:
                            data[CONF_PASSWORD] = user_input[CONF_PASSWORD]
                        elif new_refresh_token:
                            data.pop(CONF_PASSWORD, None)

                        self.hass.config_entries.async_update_entry(entry, data=data, unique_id=unique_id)
                        await self.hass.config_entries.async_reload(entry.entry_id)
                        return self.async_abort(reason="reauth_successful")

                errors["base"] = error_code or "invalid_auth"

            except Exception as err:
                _LOGGER.error("Reauth error: %s", type(err).__name__)
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_USERNAME): str,
                    vol.Optional(CONF_PASSWORD): str,
                    vol.Optional(CONF_REFRESH_TOKEN): str,
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> LocalTrailerHireOptionsFlow:
        """Get the options flow for this handler."""
        return LocalTrailerHireOptionsFlow()


class LocalTrailerHireOptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for Local Trailer Hire.

    This flow is bulletproof - it never crashes, never makes network calls,
    and always returns a valid form even if data is corrupted.
    """

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle options flow."""
        _LOGGER.debug("Options flow init for entry %s", self.config_entry.entry_id)

        if user_input is not None:
            # Normalize transitions - strip whitespace safely
            data = dict(user_input)
            transitions = data.get(CONF_LAST_TRANSITIONS)
            if transitions and isinstance(transitions, str):
                data[CONF_LAST_TRANSITIONS] = transitions.strip()
            elif transitions is None:
                data[CONF_LAST_TRANSITIONS] = ""

            return self.async_create_entry(title="", data=data)

        # Safely get current values with defaults - NEVER use direct indexing
        options = self.config_entry.options or {}

        current_interval = options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        # Ensure it's an int
        try:
            current_interval = int(current_interval)
        except (ValueError, TypeError):
            current_interval = DEFAULT_SCAN_INTERVAL

        # Default is empty string = no filter
        default_transitions = ",".join(DEFAULT_LAST_TRANSITIONS) if DEFAULT_LAST_TRANSITIONS else ""
        current_transitions = options.get(CONF_LAST_TRANSITIONS, default_transitions)
        if not isinstance(current_transitions, str):
            current_transitions = default_transitions

        current_sensitive = options.get(CONF_INCLUDE_SENSITIVE, DEFAULT_INCLUDE_SENSITIVE)
        if not isinstance(current_sensitive, bool):
            current_sensitive = DEFAULT_INCLUDE_SENSITIVE

        current_booking_lists = options.get(
            CONF_INCLUDE_BOOKING_LISTS, DEFAULT_INCLUDE_BOOKING_LISTS
        )
        if not isinstance(current_booking_lists, bool):
            current_booking_lists = DEFAULT_INCLUDE_BOOKING_LISTS

        current_auto_review = options.get(CONF_AUTO_REVIEW, DEFAULT_AUTO_REVIEW)
        if not isinstance(current_auto_review, bool):
            current_auto_review = DEFAULT_AUTO_REVIEW

        current_auto_review_rating = options.get(CONF_AUTO_REVIEW_RATING, DEFAULT_REVIEW_RATING)
        try:
            current_auto_review_rating = int(current_auto_review_rating)
        except (ValueError, TypeError):
            current_auto_review_rating = DEFAULT_REVIEW_RATING

        current_auto_review_content = options.get(CONF_AUTO_REVIEW_CONTENT, DEFAULT_REVIEW_CONTENT)
        if not isinstance(current_auto_review_content, str):
            current_auto_review_content = DEFAULT_REVIEW_CONTENT

        current_retention = options.get(
            CONF_CUSTOMER_HISTORY_RETENTION, DEFAULT_CUSTOMER_HISTORY_RETENTION
        )
        if current_retention not in RETENTION_OPTIONS:
            current_retention = DEFAULT_CUSTOMER_HISTORY_RETENTION
        current_archive_messages = options.get(CONF_ARCHIVE_MESSAGES, DEFAULT_ARCHIVE_MESSAGES)
        if not isinstance(current_archive_messages, bool):
            current_archive_messages = DEFAULT_ARCHIVE_MESSAGES

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_SCAN_INTERVAL, default=current_interval): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL),
                    ),
                    vol.Optional(CONF_LAST_TRANSITIONS, default=current_transitions): str,
                    vol.Optional(CONF_INCLUDE_SENSITIVE, default=current_sensitive): bool,
                    vol.Optional(CONF_INCLUDE_BOOKING_LISTS, default=current_booking_lists): bool,
                    vol.Optional(
                        CONF_CUSTOMER_HISTORY_RETENTION, default=current_retention
                    ): vol.In(RETENTION_OPTIONS),
                    vol.Optional(CONF_ARCHIVE_MESSAGES, default=current_archive_messages): bool,
                    vol.Optional(CONF_AUTO_REVIEW, default=current_auto_review): bool,
                    vol.Optional(
                        CONF_AUTO_REVIEW_RATING, default=current_auto_review_rating
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=5)),
                    vol.Optional(
                        CONF_AUTO_REVIEW_CONTENT, default=current_auto_review_content
                    ): vol.All(str, vol.Length(min=1)),
                }
            ),
        )
