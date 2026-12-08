# Copyright (c) 2025-2026 Sunet.
# Contributor: Kristofer Hallin
#
# This file is part of Sunet Scribe.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from authlib.integrations.starlette_client import OAuth
from authlib.jose import jwt
from datetime import datetime
from db.user import UsernameTakenError, user_create
from fastapi import HTTPException
from fastapi import Request
from pydantic import BaseModel
from typing import Optional
from utils.log import get_logger
from utils.settings import get_settings

log = get_logger()
settings = get_settings()

oauth = OAuth()
oauth.register(
    name="auth0",
    server_metadata_url=settings.OIDC_METADATA_URL,
    client_id=settings.OIDC_CLIENT_ID,
    client_secret=settings.OIDC_CLIENT_SECRET,
    client_kwargs={"scope": "openid profile email"},
    redirect_uri=settings.OIDC_REDIRECT_URI,
)


async def get_current_admin_user(request: Request) -> str:
    """
    Get the current admin user from the request.

    1. Verify the user.
    2. Check if the user is an admin.
    3. Return the user ID.

    Parameters:
        request (Request): The incoming HTTP request.

    Returns:
        str: The current admin user ID.
    """

    user = await verify_user(request, admin=True)

    log.info(f"User {user["user_id"]} was granted admin access.")

    return user


async def get_current_user(request: Request) -> str:
    """
    Get the current user from the request.

    1. Verify the user.
    2. Return the user ID.

    Parameters:
        request (Request): The incoming HTTP request.

    Returns:
        str: The current user ID.
    """

    return await verify_user(request)


class UnauthenticatedError(HTTPException):
    """
    Exception raised when the user is not authenticated.

    Parameters:
        error (Optional[str]): Additional error message.

    Raises:
        HTTPException: 401 Unauthorized with the error message.

    Returns:
        None
    """

    def __init__(self, error: Optional[str] = "") -> None:
        """
        Initialize the exception.

        Parameters:
            error (Optional[str]): Additional error message.

        Raises:
            HTTPException: 401 Unauthorized with the error message.
        """
        super().__init__(status_code=401, detail="You are not authenticated: " + error)


MISSING_USERNAME_MESSAGE = (
    "Your organisation did not send a username for your account, so you cannot "
    "be logged in. Please contact your local support."
)

MISSING_REALM_MESSAGE = (
    "Your organisation could not be determined from your login, so you cannot "
    "be logged in. Please contact your local support."
)

USERNAME_TAKEN_MESSAGE = (
    "Your username already belongs to another account, so you cannot be "
    "logged in. Please contact your local support."
)


class LoginRefusedError(HTTPException):
    """
    Raised when a verified token cannot be turned into a user safely.
    The detail is a message that can be shown to the user.
    """

    def __init__(self, message: str) -> None:
        super().__init__(status_code=403, detail=message)


class MissingUsernameError(LoginRefusedError):
    """
    Raised when a verified token has no usable username (preferred_username).

    Users are looked up by username as well as by user ID, so an empty username
    must never reach user_create: every user without one would share a row.
    """

    def __init__(self) -> None:
        super().__init__(MISSING_USERNAME_MESSAGE)


class MissingRealmError(LoginRefusedError):
    """
    Raised when neither the realm claim nor the username gives a realm.
    """

    def __init__(self) -> None:
        super().__init__(MISSING_REALM_MESSAGE)


class UsernameTakenLoginError(LoginRefusedError):
    """
    Raised when a new Keycloak user (sub) has a username another user has.
    An admin has to decide whether it is the same person.
    """

    def __init__(self) -> None:
        super().__init__(USERNAME_TAKEN_MESSAGE)


def identity_from_token(decoded_jwt: dict) -> tuple[str, str]:
    """
    Get the username and realm from a verified token.

    The username is the preferred_username claim. The realm is the realm claim
    (schacHomeOrganization, mapped by Keycloak) or, without one, the domain of
    the username.

    Parameters:
        decoded_jwt (dict): The verified token payload.

    Returns:
        tuple[str, str]: The username and the realm.

    Raises:
        MissingUsernameError: If the token has no username.
        MissingRealmError: If no realm can be found.
    """

    username = decoded_jwt.get("preferred_username") or ""

    if not username.strip():
        # Logged as an error so it is reported to GlitchTip.
        log.error(
            f"[realm] login refused, no username in token: "
            f"sub={decoded_jwt.get('sub')!r} iss={decoded_jwt.get('iss')!r} "
            f"claims={sorted(decoded_jwt)}"
        )
        raise MissingUsernameError()

    realm_claim = decoded_jwt.get("realm")
    realm = realm_claim or (username.split("@")[-1] if "@" in username else "")

    if not realm.strip():
        # Logged as an error so it is reported to GlitchTip.
        log.error(
            f"[realm] login refused, no realm claim and no domain in username: "
            f"user={username!r} sub={decoded_jwt.get('sub')!r} "
            f"iss={decoded_jwt.get('iss')!r} claims={sorted(decoded_jwt)}"
        )
        raise MissingRealmError()

    log.info(
        f"[realm] user={username} claim={realm_claim!r} chosen={realm!r} "
        f"source={'schac-claim' if realm_claim else 'username-domain'}"
    )

    return username, realm


async def user_from_token(decoded_jwt: dict) -> dict:
    """
    Find or create the user for a verified token.

    Parameters:
        decoded_jwt (dict): The verified token payload.

    Returns:
        dict: The user, as returned by user_create.

    Raises:
        LoginRefusedError: If the token has no username or realm, or if the
            username already belongs to another user.
    """

    username, realm = identity_from_token(decoded_jwt)

    try:
        return await user_create(
            username=username,
            realm=realm,
            user_id=decoded_jwt["sub"],
            email=decoded_jwt.get("email", ""),
        )
    except UsernameTakenError as taken:
        # Logged as an error so it is reported to GlitchTip.
        log.error(
            f"[realm] login refused, username already belongs to another user: "
            f"user={username!r} sub={decoded_jwt.get('sub')!r} "
            f"owner_user_id={taken.owner_user_id!r} iss={decoded_jwt.get('iss')!r}"
        )
        raise UsernameTakenLoginError() from taken


class RefreshToken(BaseModel):
    """
    Refresh token model.

    Parameters:
        token (str): The refresh token.
    """

    token: str


async def verify_token(id_token: str) -> dict:
    """
    Verify the given ID token.
    1. Fetch the JWKS from the OIDC provider.
    2. Decode and verify the JWT using the JWKS.
    3. Check the issuer and expiration time.

    Parameters:
        id_token (str): The ID token to verify.

    Returns:
        dict: The decoded JWT payload.
    """

    # Fetch the JWKS from the OIDC provider
    jwks = await oauth.auth0.fetch_jwk_set()

    # Decode and verify the JWT
    try:
        decoded_jwt = jwt.decode(s=id_token, key=jwks)
    except Exception as e:
        raise UnauthenticatedError("Invalid token.") from e

    # Validate issuer and expiration
    metadata = await oauth.auth0.load_server_metadata()

    # Validate issuer
    if decoded_jwt["iss"] != metadata["issuer"]:
        raise UnauthenticatedError("Invalid issuer.")

    # Check if the token is expired
    if datetime.fromtimestamp(decoded_jwt["exp"]) < datetime.now():
        raise UnauthenticatedError("Token expired.")

    return decoded_jwt


async def verify_user(request: Request, admin: Optional[bool] = False) -> str:
    """
    Verify the user from the request.
    1. Extract the ID token from the Authorization header.
    2. Verify the ID token.
    3. Create or update the user in the database.
    4. Return the user ID.

    Parameters:
        request (Request): The incoming HTTP request.

    Returns:
        str: The verified user ID.
    """

    # Check if the Authorization header is present
    if not (auth_header := request.headers.get("Authorization")):
        raise UnauthenticatedError("No authorization header found.")

    # Check if the Authorization header is in the correct format
    if not auth_header.startswith("Bearer "):
        raise UnauthenticatedError("Invalid authorization header format.")

    # Extract the ID token
    if not (id_token := auth_header.split(" ")[1]):
        raise UnauthenticatedError("No id_token found.")

    decoded_jwt = await verify_token(id_token=id_token)

    # Create or update the user in the database
    user_id = decoded_jwt["sub"]
    user = await user_from_token(decoded_jwt)

    # Check if the user is active
    if not user["active"]:
        log.info(f"User {user_id} is not active.")
        raise HTTPException(status_code=403, detail="User is not active.")

    if admin and not user["admin"]:
        log.error(f"User {user_id} is not an admin.")
        raise HTTPException(status_code=403, detail="User is not an admin.")

    if not admin:
        log.info(f"User {user_id} authenticated successfully.")

    return user
