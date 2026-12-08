from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import json
import time
from typing import Any, Callable

import aiohttp
import boto3
from botocore import UNSIGNED
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError
from warrant_lite import WarrantLite

from .const import (
    APPSYNC_GRAPHQL_URL,
    CLIENT_GROUP,
    COGNITO_CLIENT_ID,
    COGNITO_REGION,
    COGNITO_USER_POOL_ID,
    DEFAULT_LABEL,
    DEFAULT_PORTAL_URL,
)


class AthlonGroendusAuthError(Exception):
    """Authentication failed."""


class AthlonGroendusLabelError(AthlonGroendusAuthError):
    """The credentials are fine but the account is not part of the configured label."""


class AthlonGroendusMfaRequired(AthlonGroendusAuthError):
    """The password was accepted and the portal mailed a one-time code."""


class AthlonGroendusInvalidCode(AthlonGroendusAuthError):
    """The emailed code was wrong; the same login can be answered again."""


class AthlonGroendusReauthRequired(AthlonGroendusAuthError):
    """No usable refresh token: a person has to log in and enter a code."""


class AthlonGroendusApiError(Exception):
    """API request failed."""

_LOGGER = logging.getLogger(__name__)


@dataclass
class Tokens:
    id_token: str
    access_token: str
    refresh_token: str | None
    expires_in: int


@dataclass
class PortalConfig:
    """AWS backend config as published by the portal at /api/config."""

    user_pool_id: str = COGNITO_USER_POOL_ID
    client_id: str = COGNITO_CLIENT_ID
    region: str = COGNITO_REGION
    graphql_url: str = APPSYNC_GRAPHQL_URL

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "PortalConfig":
        cognito = data.get("cognito") or {}
        appsync = data.get("appSync") or {}
        return cls(
            user_pool_id=cognito.get("userPoolId") or COGNITO_USER_POOL_ID,
            client_id=cognito.get("clientId") or COGNITO_CLIENT_ID,
            region=data.get("region") or COGNITO_REGION,
            graphql_url=appsync.get("url") or APPSYNC_GRAPHQL_URL,
        )


QUERY_BOOTSTRAP = """
query bootstrap {
  getDriver {
    id
    firstName
    lastName
    email
    iban
    installationState
    chargepoints {
      id
      chargepointId
      isPublic
      currentTariff {
        id
        currency
        ... on SimpleTariff {
          energyPrice
        }
      }
      evses {
        id
        evseId
        status
      }
    }
  }
}
"""


QUERY_TRANSACTIONS = """
query TransactionListPage($page: PageInput, $filter: FilterInput) {
  listTransactions(page: $page, filter: $filter) {
    totalCount
    page {
      page
      size
      sort
    }
    items {
      id
      type
      chargepointId
      visualNumber
      tariff
      startDateTime
      endDateTime
      totalEnergy
      totalCost
      status
      errorCode
      invoicePeriod
    }
  }
}
"""


class AthlonGroendusClient:
    """Athlon Groendus AppSync GraphQL client.

    Logging in with the password is interactive: after the SRP password step the
    portal emails a one-time code (a Cognito CUSTOM_CHALLENGE) that a person has
    to type in. So the password login only ever runs from the config flow. In the
    background the client lives on the refresh token, the same way the portal
    keeps a browser signed in. When the refresh token is gone or rejected it
    raises AthlonGroendusReauthRequired instead of logging in again, because
    every password login mails the user another code.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str,
        password: str,
        *,
        portal_url: str = DEFAULT_PORTAL_URL,
        label: str = DEFAULT_LABEL,
        refresh_token: str | None = None,
        on_refresh_token: Callable[[str], None] | None = None,
    ) -> None:
        self._session = session
        self._email = email
        self._password = password
        self._portal_url = portal_url if portal_url.endswith("/") else f"{portal_url}/"
        self._label = label
        self._config: PortalConfig | None = None
        self._tokens: Tokens | None = None
        self._token_expires_at: float | None = None
        self._refresh_token = refresh_token
        self._on_refresh_token = on_refresh_token
        self._auth_lock = asyncio.Lock()
        # Cognito session of a login that is waiting for the emailed code.
        self._mfa_session: str | None = None
        self._mfa_username: str | None = None

    @property
    def refresh_token(self) -> str | None:
        return self._refresh_token

    @property
    def _client_metadata(self) -> dict[str, str]:
        # Matches the web portal (see getClientMetadata() in the frontend bundle)
        return {
            "client": CLIENT_GROUP,
            "label": self._label,
            "portalUrl": self._portal_url,
        }

    async def async_get_config(self) -> PortalConfig:
        """Fetch the portal's AWS config, falling back to the bundled defaults."""
        if self._config is not None:
            return self._config

        url = f"{self._portal_url}api/config"
        try:
            async with self._session.get(
                url,
                # The portal's WAF answers 502 unless the request carries a
                # Referer, which the browser sends automatically for the
                # frontend's own XHR to /api/config.
                headers={"Accept": "application/json", "Referer": self._portal_url},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                resp.raise_for_status()
                data = await resp.json(content_type=None)
            self._config = PortalConfig.from_api(data)
            _LOGGER.debug(
                "Discovered portal config from %s: pool=%s graphql=%s",
                url,
                self._config.user_pool_id,
                self._config.graphql_url,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Could not fetch portal config from %s (%s); using bundled defaults", url, err
            )
            self._config = PortalConfig()

        return self._config

    def _cognito(self, config: PortalConfig) -> Any:
        return boto3.client(
            "cognito-idp",
            region_name=config.region,
            # Cognito User Pool auth APIs (InitiateAuth / RespondToAuthChallenge /
            # GetTokensFromRefreshToken) are public and must be called unsigned.
            config=BotoConfig(signature_version=UNSIGNED),
        )

    async def _run(self, func: Callable[[], Any]) -> Any:
        return await asyncio.get_running_loop().run_in_executor(None, func)

    def _token_is_valid(self) -> bool:
        """Return True when we have a token that is not about to expire."""
        if self._tokens is None or self._token_expires_at is None:
            return False
        # Refresh a bit early to avoid edge cases.
        return time.time() < (self._token_expires_at - 60)

    def _store_tokens(self, auth: dict[str, Any]) -> None:
        id_token = auth.get("IdToken")
        access_token = auth.get("AccessToken")
        if not id_token or not access_token:
            raise AthlonGroendusAuthError("Missing Cognito tokens")
        self._tokens = Tokens(
            id_token=id_token,
            access_token=access_token,
            refresh_token=auth.get("RefreshToken"),
            expires_in=int(auth.get("ExpiresIn", 3600)),
        )
        self._token_expires_at = time.time() + self._tokens.expires_in
        new_refresh = auth.get("RefreshToken")
        # A refresh only returns a refresh token when the app client rotates
        # them; the old one then stops working, so the new one must be saved.
        if new_refresh and new_refresh != self._refresh_token:
            self._refresh_token = new_refresh
            if self._on_refresh_token is not None:
                self._on_refresh_token(new_refresh)

    async def _ensure_authenticated(self) -> None:
        """Ensure we have a valid token, renewing it with the refresh token."""
        if self._token_is_valid():
            return
        async with self._auth_lock:
            # Another waiter may already have refreshed.
            if self._token_is_valid():
                return
            await self.async_refresh()

    async def async_refresh(self) -> None:
        """Get new tokens from the refresh token. Never mails a code."""
        if not self._refresh_token:
            raise AthlonGroendusReauthRequired("No refresh token; log in again to enter an emailed code")

        config = await self.async_get_config()
        refresh_token = self._refresh_token

        def _do_refresh() -> dict[str, Any]:
            # The portal (Amplify v6) renews with GetTokensFromRefreshToken.
            return self._cognito(config).get_tokens_from_refresh_token(
                RefreshToken=refresh_token,
                ClientId=config.client_id,
                ClientMetadata=self._client_metadata,
            )

        try:
            response = await self._run(_do_refresh)
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code", "")
            if code in ("NotAuthorizedException", "RefreshTokenReuseException", "UserNotFoundException"):
                # Expired, revoked or rotated away: only a new login helps.
                self._refresh_token = None
                raise AthlonGroendusReauthRequired(f"Refresh token rejected: {err}") from err
            raise AthlonGroendusApiError(f"Token refresh failed: {err}") from err
        except Exception as err:  # noqa: BLE001 (network trouble: retry on the next poll)
            raise AthlonGroendusApiError(f"Token refresh failed: {err}") from err

        self._store_tokens(response.get("AuthenticationResult") or {})

    async def async_login(self) -> None:
        """Run the password step of the portal login.

        Returns when signed in. Raises AthlonGroendusMfaRequired when the portal
        has mailed a code; pass it to async_submit_mfa_code(). Only call this
        when a person is there to read that email.
        """
        config = await self.async_get_config()
        metadata = self._client_metadata

        def _do_login() -> dict[str, Any]:
            client = self._cognito(config)
            aws = WarrantLite(
                username=self._email,
                password=self._password,
                pool_id=config.user_pool_id,
                client_id=config.client_id,
                client=client,
            )
            auth_params = aws.get_auth_params()
            # The portal (Amplify authFlowType "CUSTOM_WITH_SRP") logs in via
            # CUSTOM_AUTH with an SRP first step. The app client does not allow
            # plain USER_SRP_AUTH ("USER_SRP_AUTH is not enabled for the client").
            auth_params["CHALLENGE_NAME"] = "SRP_A"
            response = client.initiate_auth(
                AuthFlow="CUSTOM_AUTH",
                AuthParameters=auth_params,
                ClientId=config.client_id,
                ClientMetadata=metadata,
            )
            if response.get("ChallengeName") != WarrantLite.PASSWORD_VERIFIER_CHALLENGE:
                raise AthlonGroendusAuthError(
                    f"The {response.get('ChallengeName')} challenge is not supported"
                )
            params = response["ChallengeParameters"]
            challenge_response = aws.process_challenge(params)
            challenge_response["USERNAME"] = params.get("USERNAME", self._email)
            kwargs: dict[str, Any] = {}
            if response.get("Session"):
                # CUSTOM_AUTH chains challenges through a session token.
                kwargs["Session"] = response["Session"]
            return client.respond_to_auth_challenge(
                ClientId=config.client_id,
                ChallengeName=WarrantLite.PASSWORD_VERIFIER_CHALLENGE,
                ChallengeResponses=challenge_response,
                ClientMetadata=metadata,
                **kwargs,
            )

        try:
            response = await self._run(_do_login)
        except AthlonGroendusAuthError:
            raise
        except Exception as err:  # noqa: BLE001 (HA uses broad handling here)
            _LOGGER.error("Authentication failed (%s): %s", type(err).__name__, err)
            # The PreAuthentication Lambda rejects accounts that belong to a
            # different tenant. Surface that as its own error so the user knows
            # to change the label/portal URL rather than their password.
            if "is not part of the" in str(err):
                raise AthlonGroendusLabelError(
                    f"Account is not part of the '{self._label}' label "
                    f"(portal {self._portal_url}): {err}"
                ) from err
            raise AthlonGroendusAuthError(str(err)) from err

        self._handle_challenge_result(response, wrong_code=False)

    async def async_submit_mfa_code(self, code: str) -> None:
        """Answer the emailed one-time code of a pending login."""
        if not self._mfa_session:
            raise AthlonGroendusAuthError("No login is waiting for a code")
        config = await self.async_get_config()
        session = self._mfa_session
        username = self._mfa_username or self._email
        metadata = self._client_metadata

        def _do_answer() -> dict[str, Any]:
            return self._cognito(config).respond_to_auth_challenge(
                ClientId=config.client_id,
                ChallengeName="CUSTOM_CHALLENGE",
                ChallengeResponses={"USERNAME": username, "ANSWER": code.strip()},
                Session=session,
                ClientMetadata=metadata,
            )

        try:
            response = await self._run(_do_answer)
        except ClientError as err:
            self._mfa_session = None
            # An expired session or too many wrong codes ends the login attempt.
            raise AthlonGroendusAuthError(f"Code rejected: {err}") from err

        self._handle_challenge_result(response, wrong_code=True)

    def _handle_challenge_result(self, response: dict[str, Any], *, wrong_code: bool) -> None:
        challenge = response.get("ChallengeName")
        if challenge == "CUSTOM_CHALLENGE":
            # Either the code was just mailed, or (when answering) the code was
            # wrong and the portal asks again in the same session.
            self._mfa_session = response.get("Session")
            self._mfa_username = (response.get("ChallengeParameters") or {}).get("USERNAME", self._email)
            if wrong_code:
                raise AthlonGroendusInvalidCode("The code is not correct")
            raise AthlonGroendusMfaRequired("The portal mailed a verification code")
        if challenge == WarrantLite.NEW_PASSWORD_REQUIRED_CHALLENGE:
            raise AthlonGroendusAuthError("Change your password in the portal first")
        if challenge:
            raise AthlonGroendusAuthError(f"The {challenge} challenge is not supported")

        self._mfa_session = None
        self._mfa_username = None
        self._store_tokens(response.get("AuthenticationResult") or {})

    async def _graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        # (Re)authenticate if needed before calling AppSync.
        await self._ensure_authenticated()
        graphql_url = (await self.async_get_config()).graphql_url

        payload: dict[str, Any] = {"query": query}
        if variables is not None:
            payload["variables"] = variables

        # Retry once on auth errors (expired token, etc.)
        for attempt in (1, 2):
            headers = {
                "Authorization": self._tokens.id_token if self._tokens else "empty",
                "Content-Type": "application/json",
            }

            try:
                async with self._session.post(
                    graphql_url,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp:
                    data = await resp.json()
            except aiohttp.ClientResponseError as err:
                # If AppSync returns 401/403, refresh token and retry once.
                if attempt == 1 and err.status in (401, 403):
                    _LOGGER.info("AppSync returned %s, refreshing token and retrying", err.status)
                    self._tokens = None
                    self._token_expires_at = None
                    await self._ensure_authenticated()
                    continue
                raise

            errors = data.get("errors")
            if errors:
                # Detect auth-related GraphQL errors and retry once.
                err_str = str(errors)
                if attempt == 1 and ("Unauthorized" in err_str or "NotAuthorized" in err_str):
                    _LOGGER.info("AppSync unauthorized, refreshing token and retrying")
                    self._tokens = None
                    self._token_expires_at = None
                    await self._ensure_authenticated()
                    continue
                raise AthlonGroendusApiError(err_str)

            return data.get("data") or {}

        raise AthlonGroendusApiError("GraphQL request failed after retry")

    async def get_driver_and_chargepoints(self) -> dict[str, Any]:
        data = await self._graphql(QUERY_BOOTSTRAP)
        return data.get("getDriver") or {}

    async def list_transactions(
        self,
        *,
        page: int = 1,
        size: int = 50,
        # AppSync schema defines PageInput.sort as AWSJSON -> must be a JSON-encoded string.
        # The portal uses: {"startDateTime":"DESC"} (stringified).
        sort: dict[str, str] | str | None = None,
        filter_: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sort_json: str
        if sort is None:
            sort_json = json.dumps({"startDateTime": "DESC"})
        elif isinstance(sort, str):
            sort_json = sort
        else:
            sort_json = json.dumps(sort)

        variables: dict[str, Any] = {
            "page": {"page": page, "size": size, "sort": sort_json},
            "filter": filter_,
        }
        data = await self._graphql(QUERY_TRANSACTIONS, variables=variables)
        return data.get("listTransactions") or {}


