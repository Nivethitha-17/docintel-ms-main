import secrets
from abc import ABC, abstractmethod
from typing import Optional

import aiohttp
from fastapi import HTTPException, status
from fastapi.security import HTTPBasicCredentials

from ..settings import settings


class Authenticator(ABC):
    """Abstract base class for all authentication providers."""
    @abstractmethod
    async def authenticate(self, token: str) -> dict:
        """
        Validates a token and returns user information.
        Raises HTTPException on failure.
        """
        pass

class NoAuthAuthenticator(Authenticator):
    """A pass-through authenticator for development or when auth is disabled."""
    async def authenticate(self, token: str) -> dict:
        return {"username": "anonymous", "roles": ["user"]}

class APIKeyAuthenticator(Authenticator):
    """Authenticator for simple secret API keys."""
    async def authenticate(self, api_key: Optional[str]) -> dict:
        if not settings.API_SECRET_KEY:
            raise HTTPException(status_code=500, detail="API_SECRET_KEY not configured on server.")
        if api_key and secrets.compare_digest(api_key, settings.API_SECRET_KEY):
            return {"username": "anonymous", "method": 'API Key'}
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API Key")

class BasicAuthenticator(Authenticator):
    """Authenticator for Basic Auth credentials."""
    async def authenticate(self, creds: Optional[HTTPBasicCredentials]) -> dict:
        if creds and secrets.compare_digest(creds.username, "admin") and secrets.compare_digest(creds.password, "secret"):
             return {"username": creds.username, "method": 'Basic Auth'}
        elif creds and secrets.compare_digest(creds.username, "demouser") and secrets.compare_digest(creds.password, "Opentext@123"):
             return {"username": creds.username, "method": 'Basic Auth'}
        else:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password")

class OTDSAuthenticator(Authenticator):
    """Authenticator for OpenText Directory Services (OTDS) using resource validation."""

    async def authenticate(self, token: str) -> dict:
        """
        Validates a SAML assertion (ticket) against the OTDS resource validation API.

        Args:
            token: The SAML token (ticket) to validate.

        Returns:
            A dictionary containing user information upon successful validation.
        
        Raises:
            HTTPException: If the authenticator is not configured, the token is invalid,
                           or the OTDS service is unavailable.
        """
        if not all([settings.AUTH_API_URL, settings.AUTH_RESOURCE_ID, settings.AUTH_RESOURCE_SECRET]):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="OTDS authenticator is not configured."
            )

        validate_url = f"{settings.AUTH_API_URL}/authentication/resource/validation"
        
        # Payload constructed to match the cURL request body
        payload = {
            "ticket": token,
            "sourceResourceId": settings.AUTH_RESOURCE_ID,
            "secureSecret": settings.AUTH_RESOURCE_SECRET
        }
        headers = {
            'Accept': 'application/json'
        }

        async with aiohttp.ClientSession() as session:
            try:
                async with session.post(validate_url, json=payload, headers=headers) as response:
                    if response.status == 200:
                        response_data = await response.json()
                        return {
                            "username": response_data.get("credentialUserName"), 
                            "method": 'OTDS SAML Assertion'
                        }
                    else:
                        error_detail = await response.text()
                        raise HTTPException(
                            status_code=status.HTTP_401_UNAUTHORIZED,
                            detail=f"Invalid OTDS ticket: {error_detail}"
                        )
            except aiohttp.ClientConnectorError as e:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=f"Could not connect to OTDS authentication service: {e}"
                )

class KeycloakAuthenticator(Authenticator):
    async def authenticate(self, token: str) -> dict:
        # Logic to validate Keycloak token would go here
        raise NotImplementedError("Keycloak authenticator is not implemented.")

class OktaAuthenticator(Authenticator):
    async def authenticate(self, token: str) -> dict:
        # Logic to validate Okta token would go here
        raise NotImplementedError("Okta authenticator is not implemented.")