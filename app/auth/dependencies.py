from typing import List, Optional

from fastapi import HTTPException, Security, status
from fastapi.security import APIKeyHeader, HTTPBasic, HTTPBasicCredentials

from .authenticators import APIKeyAuthenticator, BasicAuthenticator, OTDSAuthenticator

# This tells FastAPI how to extract the token from the "Authorization: Bearer <token>" header.
api_key_scheme = APIKeyHeader(name="X-API-Key", auto_error=False, description="API Key for server-to-server auth.")
basic_auth_scheme = HTTPBasic(auto_error=False, description="Basic Auth for simple user/pass.")
saml_token_scheme = APIKeyHeader(name="X-SAML-Assertion", auto_error=False, description="SAML Assertion from OTDS")

class AuthEnforcer:
    """
    A configurable dependency class that enforces authentication.
    It checks for one or more allowed authentication methods.
    """
    def __init__(self, allowed_methods: List[str]):
        # Ensure method names are lowercase for consistent checking
        self.allowed_methods = [m.lower() for m in allowed_methods]

    async def __call__(
        self,
        api_key: Optional[str] = Security(api_key_scheme),
        basic_creds: Optional[HTTPBasicCredentials] = Security(basic_auth_scheme),
        saml_assertion: Optional[str] = Security(saml_token_scheme),
    ) -> dict:
        
        # Create a dictionary of provided credentials and their corresponding authenticators
        credentials_map = {
            "apikey": (api_key, APIKeyAuthenticator()),
            "basic": (basic_creds, BasicAuthenticator()),
            "saml": (saml_assertion, OTDSAuthenticator()),
        }

        # Filter to only the methods that were actually provided in the request
        provided_methods = {
            method: (cred, auth) for method, (cred, auth) in credentials_map.items() if cred is not None
        }

        if not provided_methods:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="No authentication credentials provided."
            )

        # Check which of the provided methods is allowed
        for method, (credential, authenticator) in provided_methods.items():
            if method in self.allowed_methods:
                return await authenticator.authenticate(credential)

        # If credentials were provided but none are allowed for this endpoint
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Authentication method not allowed. Please use one of: {self.allowed_methods}"
        )