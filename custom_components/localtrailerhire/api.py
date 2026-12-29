"""API client for Sharetribe Flex (LocalTrailerHire)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlencode

import aiohttp

from .const import (
    AUTH_TOKEN_URL,
    CURRENT_USER_URL,
    DEFAULT_LAST_TRANSITIONS,
    DEFAULT_PER_PAGE,
    MARKETPLACE_WEB_URL,
    MAX_PAGES,
    MAX_RATE_LIMIT_RETRIES,
    MAX_RETRY_AFTER_SECONDS,
    MESSAGE_SEND_URL,
    MESSAGES_QUERY_URL,
    OWN_LISTINGS_URL,
    PROVIDER_REVIEW_DONE_TRANSITIONS,
    PROVIDER_REVIEW_TRANSITIONS,
    RETRYABLE_STATUSES,
    REVIEWS_URL,
    TOKEN_REFRESH_BUFFER,
    TRANSACTIONS_URL,
    TRANSITION_URL,
)
from .util import parse_iso_datetime

_LOGGER = logging.getLogger(__name__)

# Kept private because this endpoint is only an implementation detail of the
# review safety check. It is a read-only Marketplace API endpoint.
_PROCESS_TRANSITIONS_URL = "https://flex-api.sharetribe.com/v1/api/process_transitions/query"
_TRANSACTION_SHOW_URL = "https://flex-api.sharetribe.com/v1/api/transactions/show"


def _parse_retry_after(value: str | None, default: int = 60) -> int:
    """Parse a ``Retry-After`` header value into a clamped delay in seconds.

    The header may be either a number of seconds or an HTTP-date. Unparseable
    values fall back to ``default``. The result is clamped to
    ``MAX_RETRY_AFTER_SECONDS`` so a hostile/buggy header can't stall us.
    """
    seconds = default
    if value:
        try:
            seconds = int(value)
        except (TypeError, ValueError):
            try:
                dt = parsedate_to_datetime(value)
            except (TypeError, ValueError):
                dt = None
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                seconds = int((dt - datetime.now(UTC)).total_seconds())
    return max(0, min(seconds, MAX_RETRY_AFTER_SECONDS))


class AuthenticationError(Exception):
    """Authentication failed."""


class APIError(Exception):
    """API request failed."""


class ProcessTransitionsUnavailableError(APIError):
    """The integration could not safely determine the offered transitions."""


class ProviderReviewNotOfferedError(APIError):
    """Sharetribe is not currently offering a provider-review transition."""


class SharetribeFlexAPI:
    """Client for Sharetribe Flex API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        client_id: str,
        username: str | None = None,
        password: str | None = None,
        refresh_token: str | None = None,
        refresh_token_callback: Callable[[str], None] | None = None,
    ) -> None:
        """Initialize the API client."""
        self._session = session
        self._client_id = client_id
        self._username = username
        self._password = password
        self._refresh_token = refresh_token
        self._refresh_token_callback = refresh_token_callback
        self._access_token: str | None = None
        self._token_expiry: datetime | None = None
        self._lock = asyncio.Lock()
        # Cached provider user id (from current_user/show); used to query reviews.
        self._current_user_id: str | None = None
        # Diagnostics data for debugging
        self._last_diagnostics: dict[str, Any] = {}

    @property
    def refresh_token(self) -> str | None:
        """Return the current refresh token."""
        return self._refresh_token

    @property
    def has_access_token(self) -> bool:
        """Return whether an access token is currently held."""
        return self._access_token is not None

    @property
    def token_expiry(self) -> datetime | None:
        """Return the access token expiry timestamp, if known."""
        return self._token_expiry

    @property
    def diagnostics(self) -> dict[str, Any]:
        """Return last diagnostics data for debugging."""
        return self._last_diagnostics

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        retry_auth: bool = True,
        rate_limit_attempts: int = 0,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Make a request with automatic retry on 401.

        Returns: (response_json, response_meta)
        response_meta contains status_code, content_type, headers for diagnostics
        """
        try:
            async with self._session.request(method, url, **kwargs) as response:
                content_type = response.headers.get("Content-Type", "unknown")
                status_code = response.status

                response_meta = {
                    "status_code": status_code,
                    "content_type": content_type,
                }

                _LOGGER.debug(
                    "API Response: status=%d, content_type=%s, url=%s",
                    status_code,
                    content_type,
                    url,
                )

                if status_code == 401 and retry_auth:
                    _LOGGER.debug("Got 401, attempting token refresh")
                    await self._refresh_access_token(force=True)
                    # Update authorization header
                    if "headers" in kwargs:
                        kwargs["headers"]["Authorization"] = f"Bearer {self._access_token}"
                    return await self._request_with_retry(method, url, retry_auth=False, **kwargs)

                if status_code in RETRYABLE_STATUSES:
                    # Rate limited (429) / transient 5xx: wait and retry (bounded)
                    if rate_limit_attempts >= MAX_RATE_LIMIT_RETRIES:
                        _LOGGER.error(
                            "Rate limited and out of retries (%d) for url=%s",
                            MAX_RATE_LIMIT_RETRIES,
                            url,
                        )
                        raise APIError("Rate limited (exceeded retry budget)")
                    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                    _LOGGER.warning("Rate limited, waiting %d seconds", retry_after)
                    await asyncio.sleep(retry_after)
                    return await self._request_with_retry(
                        method,
                        url,
                        retry_auth=retry_auth,
                        rate_limit_attempts=rate_limit_attempts + 1,
                        **kwargs,
                    )

                if status_code >= 400:
                    _LOGGER.error(
                        "API request failed: status=%d, content_type=%s, url=%s",
                        status_code,
                        content_type,
                        url,
                    )
                    raise APIError(f"Request failed with status {status_code}")

                # Verify we got JSON response
                if "application/json" not in content_type.lower():
                    _LOGGER.error(
                        "Unexpected content type (expected JSON): content_type=%s",
                        content_type,
                    )
                    raise APIError(f"Expected JSON but got {content_type}")

                result = await response.json()
                return result, response_meta

        except aiohttp.ClientError as err:
            _LOGGER.error("Network error during API request: %s", type(err).__name__)
            raise APIError(f"Network error: {type(err).__name__}") from err

    async def authenticate(self) -> None:
        """Authenticate with the API."""
        async with self._lock:
            await self._authenticate_internal()

    async def _authenticate_internal(self) -> None:
        """Internal authentication logic (must hold lock)."""
        if self._refresh_token:
            try:
                await self._do_refresh_token()
                return
            except AuthenticationError:
                _LOGGER.warning("Refresh token failed, falling back to password grant")

        if self._username and self._password:
            await self._do_password_grant()
        else:
            raise AuthenticationError("No valid credentials available")

    async def _do_password_grant(self) -> None:
        """Authenticate using password grant."""
        _LOGGER.debug("Authenticating with password grant")

        data = {
            "grant_type": "password",
            "client_id": self._client_id,
            "username": self._username,
            "password": self._password,
            "scope": "user",
        }

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }

        try:
            async with self._session.post(AUTH_TOKEN_URL, data=data, headers=headers) as response:
                content_type = response.headers.get("Content-Type", "unknown")
                _LOGGER.debug(
                    "Auth response: status=%d, content_type=%s",
                    response.status,
                    content_type,
                )

                if response.status == 429 or 500 <= response.status < 600:
                    raise APIError(f"Authentication temporarily unavailable (HTTP {response.status})")

                if response.status != 200:
                    _LOGGER.error(
                        "Password grant failed: status=%d",
                        response.status,
                    )
                    raise AuthenticationError("Password authentication failed")

                result = await response.json()
                self._process_token_response(result)

        except aiohttp.ClientError as err:
            # Connectivity problem, not a credential problem.
            raise APIError(f"Network error during auth: {type(err).__name__}") from err

    async def _do_refresh_token(self) -> None:
        """Refresh the access token using refresh token."""
        _LOGGER.debug("Refreshing access token")

        data = {
            "grant_type": "refresh_token",
            "client_id": self._client_id,
            "refresh_token": self._refresh_token,
        }

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }

        try:
            async with self._session.post(AUTH_TOKEN_URL, data=data, headers=headers) as response:
                content_type = response.headers.get("Content-Type", "unknown")
                _LOGGER.debug(
                    "Token refresh response: status=%d, content_type=%s",
                    response.status,
                    content_type,
                )

                if response.status == 429 or 500 <= response.status < 600:
                    raise APIError(f"Authentication temporarily unavailable (HTTP {response.status})")

                if response.status != 200:
                    _LOGGER.error(
                        "Token refresh failed: status=%d",
                        response.status,
                    )
                    raise AuthenticationError("Token refresh failed")

                result = await response.json()
                self._process_token_response(result)

        except aiohttp.ClientError as err:
            # Connectivity problem, not a credential problem.
            raise APIError(f"Network error during refresh: {type(err).__name__}") from err

    def _process_token_response(self, result: dict[str, Any]) -> None:
        """Process token response and store credentials."""
        self._access_token = result.get("access_token")
        previous_refresh_token = self._refresh_token
        self._refresh_token = result.get("refresh_token", self._refresh_token)
        if (
            self._refresh_token
            and self._refresh_token != previous_refresh_token
            and self._refresh_token_callback
        ):
            # Home Assistant supplies a synchronous config-entry callback. It
            # keeps every service-triggered token rotation durable instead of
            # waiting for the next scheduled coordinator refresh.
            self._refresh_token_callback(self._refresh_token)

        expires_in = result.get("expires_in", 600)
        self._token_expiry = datetime.now(UTC) + timedelta(seconds=expires_in)

        _LOGGER.debug("Token obtained, expires in %d seconds", expires_in)

    async def _ensure_valid_token(self) -> None:
        """Ensure we have a valid access token."""
        async with self._lock:
            if self._access_token is None:
                await self._authenticate_internal()
                return

            # Check if token is about to expire
            if self._token_expiry:
                buffer = timedelta(seconds=TOKEN_REFRESH_BUFFER)
                if datetime.now(UTC) + buffer >= self._token_expiry:
                    _LOGGER.debug("Token expiring soon, refreshing")
                    await self._authenticate_internal()

    async def _refresh_access_token(self, force: bool = False) -> None:
        """Refresh the access token."""
        async with self._lock:
            if force or self._access_token is None:
                await self._authenticate_internal()

    async def get_transactions(
        self,
        last_transitions: list[str] | None = None,
        per_page: int = DEFAULT_PER_PAGE,
        include_sensitive: bool = False,
    ) -> list[dict[str, Any]]:
        """Fetch all transactions matching the criteria.

        Each booking is categorised SOLELY by its booking dates relative to
        UTC ``now`` (see ``_categorize``):
            upcoming    = booking_start >= now
            in_progress = booking_start <= now < booking_end
            past        = booking_end < now
            unknown     = booking_start or booking_end missing

        The last_transitions filter is OPTIONAL:
        - If empty/None: fetch ALL provider transactions (recommended)
        - If provided: only fetch transactions with those last transitions

        Booking dates are the authoritative source for "upcoming" status,
        NOT the transition state.

        Args:
            last_transitions: Optional list of transitions to filter by.
            per_page: Number of results per page.
            include_sensitive: If True, include full licence and unmasked phone.
                              If False, omit licence and mask phone numbers.
        """
        await self._ensure_valid_token()

        if last_transitions is None:
            last_transitions = DEFAULT_LAST_TRANSITIONS

        # Log filter status
        if last_transitions:
            _LOGGER.debug("Using transition filter: %s", last_transitions)
        else:
            _LOGGER.debug(
                "No transition filter - fetching ALL transactions, "
                "will determine upcoming by booking dates only"
            )

        all_transactions: list[dict[str, Any]] = []
        all_included: list[dict[str, Any]] = []
        page = 1

        # Initialize diagnostics
        diagnostics: dict[str, Any] = {
            "request_time": datetime.now(UTC).isoformat(),
            "pages": [],
            "total_transactions_fetched": 0,
            "total_upcoming": 0,
            "total_past": 0,
            "total_unknown_dates": 0,
            "sample_transactions": [],
        }

        while True:
            params = {
                "only": "sale",
                "per_page": str(per_page),
                "page": str(page),
                "include": "booking,customer,listing",
            }

            # Add transitions filter
            if last_transitions:
                params["lastTransitions"] = ",".join(last_transitions)

            headers = {
                "Authorization": f"Bearer {self._access_token}",
                "Accept": "application/json",
            }

            # Log the request URL (sanitized - no token in URL)
            query_string = urlencode(params)
            _LOGGER.debug(
                "Fetching transactions: url=%s?%s",
                TRANSACTIONS_URL,
                query_string,
            )

            result, response_meta = await self._request_with_retry(
                "GET", TRANSACTIONS_URL, headers=headers, params=params
            )

            data = result.get("data", [])
            included = result.get("included", [])
            meta = result.get("meta", {})

            # Extract pagination info
            total_items = meta.get("totalItems", 0)
            total_pages = meta.get("totalPages", 1)
            current_page = meta.get("page", page)

            # Log detailed pagination info
            _LOGGER.debug(
                "Transactions response: page=%d/%d, per_page=%d, "
                "transactions_this_page=%d, total_items=%d, content_type=%s",
                current_page,
                total_pages,
                per_page,
                len(data),
                total_items,
                response_meta.get("content_type", "unknown"),
            )

            # Store page diagnostics
            page_diag = {
                "page": current_page,
                "total_pages": total_pages,
                "per_page": per_page,
                "transactions_count": len(data),
                "included_count": len(included),
                "total_items": total_items,
                "status_code": response_meta.get("status_code"),
                "content_type": response_meta.get("content_type"),
            }
            diagnostics["pages"].append(page_diag)

            all_transactions.extend(data)
            all_included.extend(included)

            # Robust pagination: stop when we get fewer results than requested
            # OR when we hit the safety cap on max pages
            if len(data) < per_page:
                _LOGGER.debug(
                    "Pagination complete: received %d items (less than per_page=%d)",
                    len(data),
                    per_page,
                )
                break

            if page >= MAX_PAGES:
                _LOGGER.warning(
                    "Hit MAX_PAGES safety limit (%d). There may be more transactions.",
                    MAX_PAGES,
                )
                break

            page += 1

        diagnostics["total_transactions_fetched"] = len(all_transactions)

        # Process transactions with detailed logging
        processed = self._process_transactions(
            all_transactions, all_included, diagnostics, include_sensitive
        )

        # Store diagnostics for later retrieval
        self._last_diagnostics = diagnostics

        _LOGGER.debug(
            "Transaction processing complete: total_fetched=%d, upcoming=%d, "
            "past=%d, unknown_dates=%d",
            diagnostics["total_transactions_fetched"],
            diagnostics["total_upcoming"],
            diagnostics["total_past"],
            diagnostics["total_unknown_dates"],
        )

        return processed

    async def send_message(
        self,
        transaction_id: str,
        message: str,
    ) -> dict[str, Any]:
        """Send a message to a transaction using Transit format.

        The Sharetribe Marketplace API requires Transit encoding for messages.
        This matches the exact format used by the web application.

        Args:
            transaction_id: The UUID of the transaction to message.
            message: The message content to send.

        Returns:
            Dict with success status and message_id if available.

        Raises:
            APIError: If the request fails.
            AuthenticationError: If authentication fails.
        """
        # Validate inputs
        if not transaction_id:
            raise APIError("transaction_id is required")
        if not message:
            raise APIError("message is required")

        _LOGGER.debug(
            "SEND_MESSAGE: Starting - transaction_id=%s, message_length=%d chars",
            transaction_id,
            len(message),
        )

        # Ensure we have a valid token
        try:
            await self._ensure_valid_token()
        except AuthenticationError as err:
            _LOGGER.error("Failed to authenticate before sending message: %s", err)
            raise

        if not self._access_token:
            raise AuthenticationError("No access token available")

        # Use Transit format exactly as the web app does
        # Transit array format: ["^ ", "~:transactionId", "~u<uuid>", "~:content", "<message>"]
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/transit+json",
            "Content-Type": "application/transit+json",
        }

        # Build Transit payload as a JSON array (NOT object)
        # "~u" prefix indicates UUID type in Transit
        transit_payload = [
            "^ ",
            "~:transactionId",
            f"~u{transaction_id}",
            "~:content",
            message,
        ]

        _LOGGER.debug(
            "Sending message via Transit API: url=%s",
            MESSAGE_SEND_URL,
        )

        # Send with retry on 401
        result = await self._send_message_with_retry(
            headers=headers,
            payload=transit_payload,
            retry_auth=True,
        )

        return result

    async def _send_message_with_retry(
        self,
        headers: dict[str, str],
        payload: list,
        retry_auth: bool = True,
        rate_limit_attempts: int = 0,
    ) -> dict[str, Any]:
        """Send message request with automatic retry on 401.

        Args:
            headers: Request headers.
            payload: Transit-encoded payload (JSON array).
            retry_auth: Whether to retry on 401.

        Returns:
            Dict with success status.

        Raises:
            APIError: If the request fails.
            AuthenticationError: If authentication fails after retry.
        """
        try:
            async with self._session.post(
                MESSAGE_SEND_URL,
                json=payload,  # aiohttp will JSON-encode the array
                headers=headers,
            ) as response:
                status_code = response.status
                content_type = response.headers.get("Content-Type", "unknown")

                _LOGGER.debug(
                    "Message API response: status=%d, content_type=%s",
                    status_code,
                    content_type,
                )

                # Handle 401 - refresh token and retry once
                if status_code == 401 and retry_auth:
                    _LOGGER.debug("Got 401 on message send, refreshing token")
                    await self._refresh_access_token(force=True)

                    # Update authorization header with new token
                    headers["Authorization"] = f"Bearer {self._access_token}"

                    return await self._send_message_with_retry(
                        headers=headers,
                        payload=payload,
                        retry_auth=False,  # Don't retry again
                    )

                # Handle rate limiting
                if status_code in RETRYABLE_STATUSES:
                    if rate_limit_attempts >= MAX_RATE_LIMIT_RETRIES:
                        _LOGGER.error(
                            "Rate limited on message send and out of retries (%d)",
                            MAX_RATE_LIMIT_RETRIES,
                        )
                        raise APIError("Rate limited (exceeded retry budget)")
                    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                    _LOGGER.warning(
                        "Rate limited on message send, waiting %d seconds",
                        retry_after,
                    )
                    await asyncio.sleep(retry_after)
                    return await self._send_message_with_retry(
                        headers=headers,
                        payload=payload,
                        retry_auth=retry_auth,
                        rate_limit_attempts=rate_limit_attempts + 1,
                    )

                # Handle errors
                if status_code >= 400:
                    _LOGGER.error(
                        "Message send failed: status=%d",
                        status_code,
                    )
                    raise APIError(f"Message send failed with status {status_code}")

                # Success!
                _LOGGER.debug(
                    "SEND_MESSAGE: SUCCESS - status=%d, transaction_id from payload=%s",
                    status_code,
                    payload[2] if len(payload) > 2 else "unknown",  # ~u<uuid>
                )

                return {
                    "success": True,
                    "status_code": status_code,
                }

        except aiohttp.ClientError as err:
            _LOGGER.error(
                "Network error sending message: %s",
                type(err).__name__,
            )
            raise APIError(f"Network error: {type(err).__name__}") from err

    async def transition_transaction(
        self,
        transaction_id: str,
        transition: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Transition a transaction to a new state (accept, decline, cancel, ...).

        Sharetribe accepts both JSON and Transit payloads on this endpoint;
        we use JSON because the body is plain string fields plus an optional
        params object. Returns ``{"success": True, "status_code": ...}``.
        """
        if not transaction_id:
            raise APIError("transaction_id is required")
        if not transition:
            raise APIError("transition is required")

        await self._ensure_valid_token()
        if not self._access_token:
            raise AuthenticationError("No access token available")

        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        body = {
            "id": transaction_id,
            "transition": transition,
            "params": params or {},
        }

        return await self._post_transition_with_retry(body=body, headers=headers, retry_auth=True)

    async def leave_review(
        self,
        transaction_id: str,
        rating: int,
        content: str,
        transition: str | None = None,
    ) -> dict[str, Any]:
        """Post a provider review on a completed booking.

        Sharetribe's default trailer-hire process exposes two provider-review
        transitions: ``transition/review-1-by-provider`` (provider goes first)
        and ``transition/review-2-by-provider`` (after the customer has
        already reviewed). Before posting, the current process transitions are
        queried and only a provider transition explicitly offered by Sharetribe
        may be used. Lookup failures and unrecognised payloads fail closed.

        Returns ``{"success": True, "status_code": ..., "transition": <used>}``.
        """
        if not 1 <= int(rating) <= 5:
            raise APIError("rating must be between 1 and 5")
        if not content or not content.strip():
            raise APIError("review content cannot be empty")

        params = {
            "reviewRating": int(rating),
            "reviewContent": content.strip(),
        }

        if transition and transition not in PROVIDER_REVIEW_TRANSITIONS:
            raise APIError("Unsupported provider review transition; review was not posted")

        offered = await self.get_available_process_transitions(transaction_id)
        offered_provider = [
            candidate for candidate in PROVIDER_REVIEW_TRANSITIONS if candidate in offered
        ]
        if transition:
            if transition not in offered_provider:
                raise ProviderReviewNotOfferedError(
                    "The requested provider review transition is not currently offered; "
                    "review was not posted"
                )
            selected = transition
        elif offered_provider:
            selected = offered_provider[0]
        else:
            raise ProviderReviewNotOfferedError(
                "Sharetribe is not currently offering a provider review transition; "
                f"{len(offered)} other transition(s) were offered and the review was not posted"
            )

        result = await self.transition_transaction(transaction_id, selected, params=params)
        return {**result, "transition": selected}

    async def get_available_process_transitions(self, transaction_id: str) -> tuple[str, ...]:
        """Return transitions currently offered for one transaction.

        The live marketplace accepts ``transactionId`` by itself. Older API
        behaviour required a process name, so a failed primary lookup retries
        read-only with both the transaction id and the process name obtained
        from ``transactions/show``. A failure never falls through to a write.
        """
        if not transaction_id:
            raise APIError("transaction_id is required")

        await self._ensure_valid_token()
        if not self._access_token:
            raise AuthenticationError("No access token available")

        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
        }
        params = {"transactionId": transaction_id}

        try:
            result, _meta = await self._request_with_retry(
                "GET", _PROCESS_TRANSITIONS_URL, headers=headers, params=params
            )
        except APIError:
            try:
                process_name = await self._get_transaction_process_name(transaction_id, headers)
                if not process_name:
                    raise ProcessTransitionsUnavailableError(
                        "Unable to determine the transaction process; review was not posted"
                    )
                result, _meta = await self._request_with_retry(
                    "GET",
                    _PROCESS_TRANSITIONS_URL,
                    headers=headers,
                    params={
                        "transactionId": transaction_id,
                        "processName": process_name,
                    },
                )
            except (APIError, AuthenticationError) as fallback_error:
                raise ProcessTransitionsUnavailableError(
                    "Unable to verify Sharetribe's offered transitions; review was not posted"
                ) from fallback_error
            _LOGGER.debug("Process-transition lookup required the process-name compatibility path")

        transitions = self.parse_process_transitions(result)
        if not transitions:
            raise ProcessTransitionsUnavailableError(
                "Sharetribe returned no recognised offered transitions; review was not posted"
            )
        return transitions

    async def _get_transaction_process_name(
        self, transaction_id: str, headers: dict[str, str]
    ) -> str | None:
        """Fetch a transaction's process name for the compatibility lookup."""
        result, _meta = await self._request_with_retry(
            "GET",
            _TRANSACTION_SHOW_URL,
            headers=headers,
            params={"id": transaction_id},
        )
        data = result.get("data") or {}
        attributes = data.get("attributes") if isinstance(data, dict) else {}
        process_name = (attributes or {}).get("processName")
        return process_name if isinstance(process_name, str) and process_name else None

    @staticmethod
    def parse_process_transitions(payload: dict[str, Any]) -> tuple[str, ...]:
        """Parse offered transition names from tolerant JSON:API shapes.

        The marketplace has returned transition names either as the resource
        id or under ``attributes.transition``/``attributes.name``. Unknown ids
        are ignored so callers fail closed instead of guessing.
        """
        data = payload.get("data")
        items = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
        parsed: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            attributes = item.get("attributes") or {}
            item_id = item.get("id")
            # Prefer explicit attribute names. A JSON:API resource ``id`` may
            # be an opaque UUID; treating that as a transition would mask a
            # valid attribute on the same item. String ids are accepted only
            # in the live, self-identifying ``transition/...`` shape.
            raw_values = [
                attributes.get("transition") if isinstance(attributes, dict) else None,
                attributes.get("name") if isinstance(attributes, dict) else None,
                item_id.get("name") if isinstance(item_id, dict) else None,
                item_id if isinstance(item_id, str) and item_id.startswith("transition/") else None,
            ]
            for raw in raw_values:
                if not isinstance(raw, str) or not raw:
                    continue
                transition_name = raw if raw.startswith("transition/") else f"transition/{raw}"
                if transition_name not in parsed:
                    parsed.append(transition_name)
                break
        return tuple(parsed)

    async def _post_transition_with_retry(
        self,
        body: dict[str, Any],
        headers: dict[str, str],
        retry_auth: bool,
        rate_limit_attempts: int = 0,
    ) -> dict[str, Any]:
        """POST to /transactions/transition with one 401 retry."""
        try:
            async with self._session.post(TRANSITION_URL, json=body, headers=headers) as response:
                status_code = response.status

                if status_code == 401 and retry_auth:
                    _LOGGER.debug("Got 401 on transition, refreshing token")
                    await self._refresh_access_token(force=True)
                    headers["Authorization"] = f"Bearer {self._access_token}"
                    return await self._post_transition_with_retry(
                        body=body, headers=headers, retry_auth=False
                    )

                if status_code in RETRYABLE_STATUSES:
                    if rate_limit_attempts >= MAX_RATE_LIMIT_RETRIES:
                        _LOGGER.error(
                            "Rate limited on transition and out of retries (%d)",
                            MAX_RATE_LIMIT_RETRIES,
                        )
                        raise APIError("Rate limited (exceeded retry budget)")
                    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                    _LOGGER.warning("Rate limited on transition, waiting %ds", retry_after)
                    await asyncio.sleep(retry_after)
                    return await self._post_transition_with_retry(
                        body=body,
                        headers=headers,
                        retry_auth=retry_auth,
                        rate_limit_attempts=rate_limit_attempts + 1,
                    )

                if status_code >= 400:
                    _LOGGER.error(
                        "Transition failed: status=%d, transition=%s",
                        status_code,
                        body.get("transition"),
                    )
                    raise APIError(
                        f"Transition {body.get('transition')} failed (status {status_code})"
                    )

                _LOGGER.info(
                    "Transition succeeded: %s on %s",
                    body.get("transition"),
                    body.get("id"),
                )
                return {"success": True, "status_code": status_code}

        except aiohttp.ClientError as err:
            _LOGGER.error("Network error during transition: %s", type(err).__name__)
            raise APIError(f"Network error: {type(err).__name__}") from err

    async def get_own_listings(self) -> list[dict[str, Any]]:
        """Fetch all of the authenticated provider's own listings.

        Returns a list of simplified dicts:
        ``{id, title, state, price_aud, deleted, image_url}``.
        """
        await self._ensure_valid_token()
        if not self._access_token:
            raise AuthenticationError("No access token available")

        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
        }
        params = {
            "per_page": "100",
            "include": "images",
        }

        listings: list[dict[str, Any]] = []
        page = 1
        while True:
            params["page"] = str(page)
            result, _meta = await self._request_with_retry(
                "GET", OWN_LISTINGS_URL, headers=headers, params=params
            )

            data = result.get("data", [])
            included = result.get("included", [])
            images_map = self._build_images_map(included)

            for item in data:
                listing = self._extract_listing(item, images_map)
                if listing is not None:
                    listings.append(listing)

            if len(data) < int(params["per_page"]):
                break
            if page >= MAX_PAGES:
                _LOGGER.warning("Hit MAX_PAGES while fetching own_listings")
                break
            page += 1

        _LOGGER.debug("Fetched %d own listings", len(listings))
        return listings

    async def get_current_user(self) -> dict[str, Any]:
        """Fetch the authenticated provider's profile + performance stats.

        Returns ``{id, display_name, payouts_enabled, charges_enabled, stats}``
        where ``stats`` is the latest annual ``bookingStats``. Caches the user id
        (used as the reviews ``subjectId``) as a side effect.
        """
        await self._ensure_valid_token()
        if not self._access_token:
            raise AuthenticationError("No access token available")

        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
        }
        result, _meta = await self._request_with_retry("GET", CURRENT_USER_URL, headers=headers)
        parsed = self.parse_current_user(result)
        if parsed.get("id"):
            self._current_user_id = parsed["id"]
        return parsed

    async def get_current_user_id(self) -> str | None:
        """Return the provider user id (cached after the first fetch)."""
        if self._current_user_id:
            return self._current_user_id
        await self.get_current_user()
        return self._current_user_id

    @staticmethod
    def parse_current_user(payload: dict[str, Any]) -> dict[str, Any]:
        """Parse ``current_user/show`` into a simplified profile + stats dict.

        ``stats`` is taken from the most recent *annual* ``bookingStats-<YYYY>``
        entry in ``profile.privateData`` (monthly ``-<YYYY-MM>`` buckets ignored).
        """
        data = payload.get("data", {}) or {}
        attrs = data.get("attributes", {}) or {}
        profile = attrs.get("profile", {}) or {}
        private = profile.get("privateData", {}) or {}

        annual = {
            k: v
            for k, v in private.items()
            if re.fullmatch(r"bookingStats-\d{4}", k) and isinstance(v, dict)
        }
        stats: dict[str, Any] = {}
        if annual:
            year_key = max(annual)  # "bookingStats-YYYY" sorts correctly as text
            s = annual[year_key]
            stats = {
                "year": year_key.replace("bookingStats-", ""),
                "acceptance_rate": s.get("acceptanceRate"),
                "response_rate": s.get("responseRate"),
                "num_bookings": s.get("numBookings"),
                "num_hires": s.get("numHires"),
                "num_transactions": s.get("numTransactions"),
                "num_booking_requests": s.get("numBookingRequests"),
                "num_accepted_bookings": s.get("numAcceptedBookings"),
                "num_declined_bookings": s.get("numDeclinedBookings"),
                "num_expired_bookings": s.get("numExpiredBookings"),
                "num_cancelled_bookings": s.get("numCancelledBookings"),
                "num_aborted_bookings": s.get("numAbortedBookings"),
                "missed_earnings": s.get("missedEarnings"),
                "missed_earnings_declined": s.get("missedEarningsDueToDeclinedBookings"),
                "missed_earnings_expired": s.get("missedEarningsDueToExpiredBookings"),
                "missed_earnings_aborted": s.get("missedEarningsDueToAbortedBookings"),
                "updated_at": s.get("updatedAt"),
            }

        return {
            "id": SharetribeFlexAPI._extract_uuid(data.get("id")),
            "display_name": profile.get("displayName"),
            "payouts_enabled": attrs.get("stripePayoutsEnabled"),
            "charges_enabled": attrs.get("stripeChargesEnabled"),
            "stats": stats,
        }

    async def get_reviews(self) -> list[dict[str, Any]]:
        """Fetch reviews left about the authenticated provider.

        Queries ``reviews/query?subjectId=<provider id>`` and returns simplified
        dicts ``{rating, content, type, state, created_at, deleted}``. Reviews
        about a provider have ``type == "ofProvider"`` and ``state == "public"``
        (verified against the live API).
        """
        user_id = await self.get_current_user_id()
        if not user_id:
            _LOGGER.warning("Cannot fetch reviews without a provider user id")
            return []

        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
        }

        reviews: list[dict[str, Any]] = []
        page = 1
        while True:
            params = {
                "subjectId": user_id,
                "per_page": str(DEFAULT_PER_PAGE),
                "page": str(page),
            }
            result, _meta = await self._request_with_retry(
                "GET", REVIEWS_URL, headers=headers, params=params
            )
            data = result.get("data", [])
            reviews.extend(self.parse_reviews(result))

            if len(data) < DEFAULT_PER_PAGE:
                break
            if page >= MAX_PAGES:
                _LOGGER.warning("Hit MAX_PAGES while fetching reviews")
                break
            page += 1

        _LOGGER.debug("Fetched %d reviews", len(reviews))
        return reviews

    @staticmethod
    def parse_reviews(payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Extract simplified review dicts from a reviews/query JSON-API payload."""
        parsed: list[dict[str, Any]] = []
        for item in payload.get("data", []):
            attrs = item.get("attributes", {}) or {}
            relationships = item.get("relationships", {}) or {}
            parsed.append(
                {
                    "id": SharetribeFlexAPI._extract_uuid(item.get("id")),
                    "rating": attrs.get("rating"),
                    "content": attrs.get("content"),
                    "type": attrs.get("type"),
                    "state": attrs.get("state"),
                    "created_at": attrs.get("createdAt"),
                    "deleted": attrs.get("deleted", False),
                    "author_id": SharetribeFlexAPI._related_id(relationships, "author"),
                    "subject_id": SharetribeFlexAPI._related_id(relationships, "subject"),
                }
            )
        return parsed

    @staticmethod
    def average_rating(reviews: list[dict[str, Any]]) -> float | None:
        """Mean rating across public, non-deleted provider reviews.

        Returns ``None`` when there are no qualifying reviews. Rounded to one
        decimal place.
        """
        ratings = [
            r["rating"]
            for r in reviews
            if r.get("type") == "ofProvider"
            and r.get("state") == "public"
            and not r.get("deleted")
            and isinstance(r.get("rating"), (int, float))
        ]
        if not ratings:
            return None
        return round(sum(ratings) / len(ratings), 1)

    async def get_messages(self, transaction_id: str) -> list[dict[str, Any]]:
        """Fetch messages for a transaction, including each message's sender.

        Returns simplified dicts ``{content, created_at, sender_id, deleted}``
        (verified shape: ``messages/query?transactionId&include=sender``).
        """
        messages, _complete, _anchor = await self.get_messages_incremental(transaction_id)
        return messages

    async def get_messages_incremental(
        self,
        transaction_id: str,
        known_ids: frozenset[str] = frozenset(),
        *,
        max_pages: int = MAX_PAGES,
        resume_after_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], bool, str | None]:
        """Fetch newest messages until a known id or the history end is reached.

        Sharetribe returns newest messages first and offers no created-at filter,
        so stopping at a previously archived stable id is the cheapest reliable
        incremental sync. A capped initial backfill returns its oldest message id
        as a stable anchor. Passing that id as ``resume_after_id`` scans back to
        the anchor before collecting older pages, so page shifts caused by new
        messages cannot make a later batch falsely report completion.

        Returns ``(messages, complete, backfill_anchor_id)``. The anchor is only
        populated while more historical pages remain.
        """
        if not transaction_id:
            raise APIError("transaction_id is required")

        await self._ensure_valid_token()
        if not self._access_token:
            raise AuthenticationError("No access token available")

        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
        }

        messages: list[dict[str, Any]] = []
        page = 1
        anchor_found = resume_after_id is None
        backfill_pages = 0
        oldest_backfill_id: str | None = None
        while True:
            params = {
                "transactionId": transaction_id,
                "include": "sender",
                "per_page": str(DEFAULT_PER_PAGE),
                "page": str(page),
            }
            result, _meta = await self._request_with_retry(
                "GET", MESSAGES_QUERY_URL, headers=headers, params=params
            )
            data = result.get("data", [])
            parsed = self.parse_messages(result)

            if resume_after_id is not None:
                if not anchor_found:
                    anchor_index = next(
                        (
                            index
                            for index, item in enumerate(parsed)
                            if item.get("id") == resume_after_id
                        ),
                        None,
                    )
                    # Preserve messages that arrived while the older-history
                    # backfill was in progress, without duplicating stored ids.
                    prefix = parsed if anchor_index is None else parsed[:anchor_index]
                    messages.extend(item for item in prefix if item.get("id") not in known_ids)
                    if anchor_index is not None:
                        anchor_found = True
                        older = parsed[anchor_index + 1 :]
                        messages.extend(older)
                        backfill_pages = 1
                        if older:
                            oldest_backfill_id = older[-1].get("id")
                else:
                    messages.extend(parsed)
                    backfill_pages += 1
                    if parsed:
                        oldest_backfill_id = parsed[-1].get("id")
            else:
                boundary = next(
                    (index for index, item in enumerate(parsed) if item.get("id") in known_ids),
                    None,
                )
                messages.extend(parsed if boundary is None else parsed[:boundary])
                if boundary is not None:
                    return messages, True, None

            if len(data) < DEFAULT_PER_PAGE:
                return messages, True, None

            if resume_after_id is not None and anchor_found and backfill_pages >= max_pages:
                return messages, False, oldest_backfill_id or resume_after_id
            if resume_after_id is None and page >= max_pages:
                _LOGGER.warning("Hit message page limit while fetching messages")
                anchor = messages[-1].get("id") if messages else None
                return messages, False, anchor
            if page >= MAX_PAGES:
                _LOGGER.warning("Could not reach the message backfill anchor within MAX_PAGES")
                return messages, False, resume_after_id
            page += 1

    @classmethod
    def parse_messages(cls, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Extract simplified message dicts from a messages/query payload."""
        parsed: list[dict[str, Any]] = []
        for item in payload.get("data", []):
            attrs = item.get("attributes", {}) or {}
            relationships = item.get("relationships", {}) or {}
            parsed.append(
                {
                    "id": cls._extract_uuid(item.get("id")),
                    "content": attrs.get("content"),
                    "created_at": attrs.get("createdAt"),
                    "deleted": attrs.get("deleted", False),
                    "sender_id": cls._related_id(relationships, "sender"),
                }
            )
        return parsed

    @staticmethod
    def latest_message(
        messages: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Return the most recent non-deleted message (by created_at)."""
        live = [m for m in messages if not m.get("deleted")]
        if not live:
            return None
        return max(live, key=lambda m: m.get("created_at") or "")

    @classmethod
    def awaiting_reply(cls, messages: list[dict[str, Any]], provider_id: str | None) -> bool:
        """True if the latest non-deleted message was sent by someone other than
        the provider (i.e. the host has not replied yet).

        Approximation — the Marketplace API has no per-message read flag.
        """
        latest = cls.latest_message(messages)
        if latest is None or not provider_id:
            return False
        return latest.get("sender_id") != provider_id

    @classmethod
    def _build_images_map(cls, included: list[dict[str, Any]]) -> dict[str, str]:
        """Build ``{image_id: best_url}`` from the JSON-API included array."""
        images: dict[str, str] = {}
        for item in included:
            if item.get("type") != "image":
                continue
            image_id = cls._extract_uuid(item.get("id"))
            if not image_id:
                continue
            variants = item.get("attributes", {}).get("variants", {}) or {}
            # Prefer a reasonably sized variant; fall back to anything.
            for preferred in ("landscape-crop2x", "landscape-crop", "default"):
                variant = variants.get(preferred)
                if variant and variant.get("url"):
                    images[image_id] = variant["url"]
                    break
            else:
                for variant in variants.values():
                    if isinstance(variant, dict) and variant.get("url"):
                        images[image_id] = variant["url"]
                        break
        return images

    @classmethod
    def _extract_listing(
        cls,
        item: dict[str, Any],
        images_map: dict[str, str],
    ) -> dict[str, Any] | None:
        """Extract a simplified listing dict from one own_listings entry."""
        listing_id = cls._extract_uuid(item.get("id"))
        if not listing_id:
            return None

        attrs = item.get("attributes", {}) or {}
        relationships = item.get("relationships", {}) or {}

        # First image, if any
        image_url: str | None = None
        images_rel = relationships.get("images", {}).get("data") or []
        if isinstance(images_rel, list) and images_rel:
            first_image_id = cls._extract_uuid(images_rel[0].get("id"))
            if first_image_id:
                image_url = images_map.get(first_image_id)

        return {
            "id": listing_id,
            "title": attrs.get("title"),
            "description": attrs.get("description"),
            "state": attrs.get("state"),
            "deleted": attrs.get("deleted", False),
            "created_at": attrs.get("createdAt"),
            "price_aud": cls._format_money(attrs.get("price")),
            "price_currency": (attrs.get("price") or {}).get("currency"),
            "image_url": image_url,
            "public_url": (
                f"{MARKETPLACE_WEB_URL}/l/{cls._listing_slug(attrs.get('title'))}/{listing_id}"
            ),
        }

    @staticmethod
    def _listing_slug(title: str | None) -> str:
        """Slugify a listing title for the public ``/l/<slug>/<id>`` URL.

        The slug is cosmetic on Sharetribe Web Template (the id resolves the
        listing), so any title-derived slug works.
        """
        slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
        return slug or "trailer"

    def _process_transactions(
        self,
        transactions: list[dict[str, Any]],
        included: list[dict[str, Any]],
        diagnostics: dict[str, Any],
        include_sensitive: bool = False,
    ) -> list[dict[str, Any]]:
        """Process raw transactions into structured booking data.

        Categorization rules:
        - upcoming: booking_start >= now AND dates are known
        - in_progress: booking_start <= now < booking_end AND dates are known
        - past: booking_end < now AND dates are known
        - unknown: booking_start or booking_end is null/missing

        Returns ALL bookings with a 'category' field.
        """
        # Build lookup maps for included entities
        bookings_map: dict[str, dict] = {}
        customers_map: dict[str, dict] = {}
        listings_map: dict[str, dict] = {}

        _LOGGER.debug(
            "Building entity maps from %d included items",
            len(included),
        )

        for item in included:
            item_type = item.get("type")
            # Handle both {uuid: "..."} and direct string ID formats
            item_id_obj = item.get("id", {})
            item_id = item_id_obj.get("uuid") if isinstance(item_id_obj, dict) else item_id_obj

            if not item_id:
                continue

            if item_type == "booking":
                bookings_map[item_id] = item
                _LOGGER.debug(
                    "Found booking entity: id=%s, attrs=%s",
                    item_id,
                    list(item.get("attributes", {}).keys()),
                )
            elif item_type == "user":
                customers_map[item_id] = item
            elif item_type == "listing":
                listings_map[item_id] = item

        _LOGGER.debug(
            "Entity maps: bookings=%d, customers=%d, listings=%d",
            len(bookings_map),
            len(customers_map),
            len(listings_map),
        )

        all_bookings: list[dict[str, Any]] = []
        now = datetime.now(UTC)
        sample_count = 0

        # Store now_utc in diagnostics for verification
        diagnostics["now_utc"] = now.isoformat()

        # Initialize category counts
        diagnostics["upcoming_count"] = 0
        diagnostics["in_progress_count"] = 0
        diagnostics["past_count"] = 0
        diagnostics["unknown_dates_count"] = 0

        for txn in transactions:
            try:
                booking_data, debug_info = self._extract_booking_data(
                    txn, bookings_map, customers_map, listings_map, now, include_sensitive
                )

                # Log first 3 transactions for debugging
                if sample_count < 3:
                    diagnostics["sample_transactions"].append(debug_info)
                    _LOGGER.debug(
                        "Sample transaction [%d]: id=%s, last_transition=%s, "
                        "booking_start=%s, booking_end=%s, category=%s, reason=%s",
                        sample_count,
                        debug_info.get("transaction_id", "unknown"),
                        debug_info.get("last_transition", "unknown"),
                        debug_info.get("booking_start", "missing"),
                        debug_info.get("booking_end", "missing"),
                        debug_info.get("category", "unknown"),
                        debug_info.get("category_reason", "n/a"),
                    )
                    sample_count += 1

                if booking_data:
                    category = debug_info.get("category", "unknown")
                    booking_data["category"] = category
                    booking_data["dates_known"] = category != "unknown"

                    # Update category counts
                    if category == "upcoming":
                        diagnostics["upcoming_count"] += 1
                        diagnostics["total_upcoming"] += 1  # Legacy
                    elif category == "in_progress":
                        diagnostics["in_progress_count"] += 1
                    elif category == "past":
                        diagnostics["past_count"] += 1
                        diagnostics["total_past"] += 1  # Legacy
                    else:  # unknown
                        diagnostics["unknown_dates_count"] += 1
                        diagnostics["total_unknown_dates"] += 1  # Legacy

                    all_bookings.append(booking_data)

            except Exception as err:
                _LOGGER.warning(
                    "Error processing transaction %s: %s",
                    txn.get("id", {}).get("uuid", "unknown"),
                    err,
                )
                continue

        # Sort by booking start date (unknown dates go to end)
        all_bookings.sort(key=lambda x: x.get("booking_start") or "9999-12-31T00:00:00Z")

        return all_bookings

    @staticmethod
    def _extract_uuid(node: Any) -> str | None:
        """Extract a UUID string from a Sharetribe id object.

        Handles both ``{"uuid": "..."}`` and bare-string id formats.
        """
        if isinstance(node, dict):
            return node.get("uuid")
        if isinstance(node, str) and node:
            return node
        return None

    @classmethod
    def _related_id(cls, relationships: dict[str, Any], key: str) -> str | None:
        """Pull a related entity id from a relationships dict."""
        ref = relationships.get(key, {}).get("data")
        if not isinstance(ref, dict):
            return None
        return cls._extract_uuid(ref.get("id"))

    @staticmethod
    def _categorize(
        start_dt: datetime | None, end_dt: datetime | None, now: datetime
    ) -> tuple[str, str]:
        """Categorize a booking by its start/end times relative to now.

        Returns ``(category, reason)`` where category is one of
        ``upcoming``, ``in_progress``, ``past``, or ``unknown``.
        """
        if start_dt is None or end_dt is None:
            missing = []
            if start_dt is None:
                missing.append("booking_start")
            if end_dt is None:
                missing.append("booking_end")
            return "unknown", f"missing dates: {', '.join(missing)}"

        if start_dt >= now:
            return "upcoming", (
                f"booking_start ({start_dt.isoformat()}) >= now ({now.isoformat()})"
            )
        if end_dt < now:
            return "past", (f"booking_end ({end_dt.isoformat()}) < now ({now.isoformat()})")
        return "in_progress", (
            f"booking_start ({start_dt.isoformat()}) <= now ({now.isoformat()}) "
            f"< booking_end ({end_dt.isoformat()})"
        )

    def _extract_booking_data(
        self,
        txn: dict[str, Any],
        bookings_map: dict[str, dict],
        customers_map: dict[str, dict],
        listings_map: dict[str, dict],
        now: datetime,
        include_sensitive: bool = False,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Extract structured booking data from a transaction.

        Returns ``(booking_data, debug_info)``; ``booking_data`` is None when
        the transaction has no usable id.
        """
        txn_id = self._extract_uuid(txn.get("id"))
        debug_info: dict[str, Any] = {
            "transaction_id": txn_id,
            "is_upcoming": None,
            "upcoming_reason": None,
        }

        if not txn_id:
            debug_info["upcoming_reason"] = "no_transaction_id"
            return None, debug_info

        attrs = txn.get("attributes", {})
        relationships = txn.get("relationships", {})

        transition_history = {
            item.get("transition")
            for item in (attrs.get("transitions") or [])
            if isinstance(item, dict) and item.get("transition")
        }
        provider_review_done = bool(
            transition_history.intersection(PROVIDER_REVIEW_DONE_TRANSITIONS)
        )

        debug_info["last_transition"] = attrs.get("lastTransition")
        debug_info["state"] = attrs.get("state")

        # Resolve related entities
        booking_id = self._related_id(relationships, "booking")
        customer_id = self._related_id(relationships, "customer")
        listing_id = self._related_id(relationships, "listing")

        booking = bookings_map.get(booking_id, {}) if booking_id else {}
        booking_attrs = booking.get("attributes", {})
        customer = customers_map.get(customer_id, {}) if customer_id else {}
        customer_attrs = customer.get("attributes", {}) or {}
        customer_profile = customer_attrs.get("profile", {}) or {}
        listing = listings_map.get(listing_id, {}) if listing_id else {}
        listing_attrs = listing.get("attributes", {})

        # Booking dates and category
        booking_start = booking_attrs.get("start")
        booking_end = booking_attrs.get("end")
        start_dt = parse_iso_datetime(booking_start)
        end_dt = parse_iso_datetime(booking_end)

        if booking_start and start_dt is None:
            _LOGGER.warning("Failed to parse booking_start for transaction %s", txn_id)
        if booking_end and end_dt is None:
            _LOGGER.warning("Failed to parse booking_end for transaction %s", txn_id)

        category, reason = self._categorize(start_dt, end_dt, now)

        debug_info.update(
            {
                "booking_id": booking_id,
                "booking_start": booking_start,
                "booking_end": booking_end,
                "booking_found_in_included": bool(booking),
                "category": category,
                "category_reason": reason,
                "is_upcoming": category == "upcoming",
                "upcoming_reason": reason,
            }
        )

        # Customer/financial extraction
        protected_data = attrs.get("protectedData", {}) or {}
        customer_obj = self._build_customer_object(
            customer_profile,
            protected_data,
            include_sensitive,
            customer_id=customer_id,
            customer_attrs=customer_attrs,
        )
        raw_phone = protected_data.get("customerPhoneNumber") or protected_data.get("phoneNumber")

        booking_data = {
            "transaction_id": txn_id,
            "customer_id": customer_id,
            "booking_id": booking_id,
            "booking_start": booking_start,
            "booking_end": booking_end,
            "booking_display_start": booking_attrs.get("displayStart"),
            "booking_display_end": booking_attrs.get("displayEnd"),
            "booking_seats": booking_attrs.get("seats"),
            # Legacy flat fields (deprecated, use customer object)
            "customer_first_name": customer_obj.get("first_name"),
            "customer_last_name": customer_obj.get("last_name"),
            "customer_display_name": customer_profile.get("displayName"),
            "customer_phone": raw_phone if include_sensitive else self._mask_phone(raw_phone),
            "pickup_address": (
                protected_data.get("pickupAddress")
                or protected_data.get("address")
                or protected_data.get("residentialAddress")
            )
            if include_sensitive
            else None,
            "pickup_suburb": protected_data.get("suburb"),
            "customer": customer_obj,
            "payout_total_aud": self._format_money(attrs.get("payoutTotal")),
            "payout_currency": (attrs.get("payoutTotal") or {}).get("currency"),
            "payin_total_aud": self._format_money(attrs.get("payinTotal")),
            "payin_currency": (attrs.get("payinTotal") or {}).get("currency"),
            "line_items": self._extract_line_items(attrs.get("lineItems")),
            "transaction_created_at": attrs.get("createdAt"),
            "transaction_state": attrs.get("state"),
            "process_name": attrs.get("processName"),
            "process_version": attrs.get("processVersion"),
            "transition_count": len(attrs.get("transitions") or []),
            "last_transition": attrs.get("lastTransition"),
            # ``lastTransition`` alone is insufficient: when the provider
            # reviews first and the customer reviews second, the provider's
            # review is only visible in the full transition history.
            "provider_review_done": provider_review_done,
            "state": booking_attrs.get("state"),
            "last_transitioned_at": attrs.get("lastTransitionedAt"),
            "listing_title": listing_attrs.get("title"),
            "listing_id": listing_id,
            "booking_details": {
                "booking_type": protected_data.get("bookingType"),
                "liability_excess": protected_data.get("liabilityExcess"),
                "promo_code": protected_data.get("promoCode") or protected_data.get("discountCode"),
                "how_heard": protected_data.get("howDidYouHearAboutUs"),
                "signup_method": protected_data.get("signupMethod"),
                "referrer_name": (
                    protected_data.get("referrerName") if include_sensitive else None
                ),
                "terms_accepted": protected_data.get("termsAccept"),
            },
        }

        return booking_data, debug_info

    def _build_customer_object(
        self,
        profile: dict[str, Any],
        protected_data: dict[str, Any],
        include_sensitive: bool,
        *,
        customer_id: str | None = None,
        customer_attrs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build structured customer object with optional sensitive data.

        Args:
            profile: Customer profile from user entity.
            protected_data: Transaction protected data.
            include_sensitive: Whether to include sensitive identifiers.

        Returns:
            Structured customer dict with nested licence and address.
        """
        customer_attrs = customer_attrs or {}
        public_data = profile.get("publicData", {}) or {}
        review_stats = public_data.get("customerReviewStats", {}) or {}
        first_name = profile.get("firstName") or protected_data.get("firstName")
        last_name = profile.get("lastName") or protected_data.get("lastName")

        # Phone number - mask if sensitive data disabled
        raw_phone = protected_data.get("customerPhoneNumber") or protected_data.get("phoneNumber")
        phone = raw_phone if include_sensitive else self._mask_phone(raw_phone)

        customer: dict[str, Any] = {
            "id": customer_id,
            "first_name": first_name,
            "last_name": last_name,
            "display_name": profile.get("displayName"),
            "abbreviated_name": profile.get("abbreviatedName"),
            "phone": phone,
            "account_created_at": customer_attrs.get("createdAt"),
            "account_state": customer_attrs.get("state"),
            "account_deleted": customer_attrs.get("deleted", False),
            "account_banned": customer_attrs.get("banned", False),
            "num_hires": public_data.get("numCustomerHires"),
            "review_stats": {
                "average_rating": review_stats.get("avgCustomerReviewRating"),
                "review_count": review_stats.get("numCustomerReviews"),
                "updated_at": review_stats.get("updatedAt"),
            },
        }

        # Address - building + residential address
        building = protected_data.get("building")
        residential_address = (
            protected_data.get("residentialAddress")
            or protected_data.get("pickupAddress")
            or protected_data.get("address")
        )
        suburb = protected_data.get("suburb")

        if include_sensitive and (residential_address or building):
            full_address = residential_address or ""
            if building and full_address:
                full_address = f"{building}, {full_address}"
            elif building:
                full_address = building

            customer["address"] = {
                "building": building,
                "suburb": suburb,
                "full": full_address if full_address else None,
            }

        # Licence - only include if sensitive data enabled
        if include_sensitive:
            licence_number = protected_data.get("driversLicenceNumber")
            licence_state = protected_data.get("driversLicenceIssuedBy")
            licence_expiry_obj = protected_data.get("driversLicenceExpiryDate")

            if licence_number or licence_state or licence_expiry_obj:
                expiry_iso, expiry_display = self._format_licence_expiry(licence_expiry_obj)
                customer["licence"] = {
                    "number": licence_number,
                    "state": licence_state,
                    "expiry_iso": expiry_iso,
                    "expiry_display": expiry_display,
                }

        return customer

    @classmethod
    def _extract_line_items(cls, line_items: Any) -> list[dict[str, Any]]:
        """Return stable financial fields from Sharetribe transaction line items."""
        if not isinstance(line_items, list):
            return []

        extracted: list[dict[str, Any]] = []
        for item in line_items:
            if not isinstance(item, dict):
                continue
            unit_price = item.get("unitPrice") or {}
            line_total = item.get("lineTotal") or {}
            extracted.append(
                {
                    "code": item.get("code"),
                    "unit_price": cls._format_money(unit_price),
                    "line_total": cls._format_money(line_total),
                    "currency": line_total.get("currency") or unit_price.get("currency"),
                    "quantity": item.get("quantity"),
                    "reversal": item.get("reversal", False),
                    "include_for": item.get("includeFor", []),
                }
            )
        return extracted

    @staticmethod
    def _mask_phone(phone: str | None) -> str | None:
        """Mask a phone number, showing only first 4 and last 2 digits.

        Example: 0412345678 -> 0412****78
        """
        if not phone:
            return None

        # Remove non-digit characters for processing
        digits = "".join(c for c in phone if c.isdigit())

        if len(digits) < 6:
            # Too short to mask meaningfully
            return "*" * len(phone) if phone else None

        # Show first 4 and last 2 digits
        masked = digits[:4] + "*" * (len(digits) - 6) + digits[-2:]
        return masked

    @staticmethod
    def _format_licence_expiry(expiry_obj: dict[str, Any] | None) -> tuple[str | None, str | None]:
        """Format licence expiry date object to ISO and display strings.

        Args:
            expiry_obj: Dict with day, month, year keys.

        Returns:
            Tuple of (iso_date, display_date) e.g. ("2025-12-31", "31/12/2025")
        """
        if not expiry_obj or not isinstance(expiry_obj, dict):
            return None, None

        day = expiry_obj.get("day")
        month = expiry_obj.get("month")
        year = expiry_obj.get("year")

        if not all([day, month, year]):
            return None, None

        try:
            day_int = int(day)
            month_int = int(month)
            year_int = int(year)

            iso_date = f"{year_int:04d}-{month_int:02d}-{day_int:02d}"
            display_date = f"{day_int:02d}/{month_int:02d}/{year_int:04d}"

            return iso_date, display_date
        except (ValueError, TypeError):
            return None, None

    @staticmethod
    def _format_money(money: dict[str, Any] | None) -> float | None:
        """Format money object to decimal amount."""
        if not money:
            return None
        amount = money.get("amount")
        if amount is not None:
            # Amount is in cents
            return amount / 100
        return None


async def validate_credentials(
    session: aiohttp.ClientSession,
    client_id: str,
    username: str | None = None,
    password: str | None = None,
    refresh_token: str | None = None,
) -> tuple[bool, str | None, str | None]:
    """Validate credentials.

    Returns ``(success, refresh_token, error_code)`` where ``error_code`` is
    ``None`` on success, ``"invalid_auth"`` for rejected credentials, or
    ``"cannot_connect"`` for a connectivity/network failure.
    """
    api = SharetribeFlexAPI(
        session=session,
        client_id=client_id,
        username=username,
        password=password,
        refresh_token=refresh_token,
    )

    try:
        await api.authenticate()
        return True, api.refresh_token, None
    except AuthenticationError as err:
        _LOGGER.error("Credential validation failed (invalid auth): %s", err)
        return False, None, "invalid_auth"
    except APIError as err:
        _LOGGER.error("Credential validation failed (cannot connect): %s", err)
        return False, None, "cannot_connect"
