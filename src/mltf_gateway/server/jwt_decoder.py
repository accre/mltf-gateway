import jwt
from flask import abort
from jwt import PyJWKClient

from .constants import OAUTH2_CONFIG

jwks_url = OAUTH2_CONFIG["jwks_url"]
issuer = OAUTH2_CONFIG["issuer"]
audience = OAUTH2_CONFIG["client_id"]

jwks_client = None


def get_jwks_client():
    global jwks_client
    if jwks_client is None:
        try:
            jwks_client = PyJWKClient(jwks_url)
        except Exception as e:
            abort(401, description=f"Failed to load JWKS from {jwks_url}: {e}")
    return jwks_client


def decode(token):
    """
    Validate and decode a JWT access token locally.

    The token must be signed for this realm and issued for this client.
    Newer Keycloak (>= 26) omits the ``aud`` claim on several grant types
    (ROPC, authorization code) while always setting ``azp`` to the client
    the token was issued to, so either claim is accepted as proof of
    audience.
    """
    try:
        client = get_jwks_client()
        signing_key = client.get_signing_key_from_jwt(token)
        payload = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],  # or the alg your provider uses
            issuer=issuer,
            options={"verify_aud": False},
        )
        aud = payload.get("aud") or []
        if isinstance(aud, str):
            aud = [aud]
        if audience not in aud and payload.get("azp") != audience:
            abort(
                401, description=f"Invalid token: wrong audience (expected {audience})"
            )
        return payload
    except jwt.ExpiredSignatureError:
        abort(401, description="Token expired")
    except jwt.InvalidTokenError as e:
        abort(401, description=f"Invalid token: {e}")
    except Exception as e:
        abort(401, description=f"Token validation error: {e}")
