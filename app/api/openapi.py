"""Shared OpenAPI response documentation for API routers."""

from typing import Any

ApiResponses = dict[int | str, dict[str, Any]]

PROTECTED_API_RESPONSES: ApiResponses = {
    401: {"description": "Missing, invalid, or expired access token"},
    500: {"description": "Unexpected server error"},
}

INACTIVE_USER_RESPONSE = {"description": "Authenticated user account is inactive"}
ADMIN_REQUIRED_RESPONSE = {
    "description": "The user account is inactive or lacks system administrator access"
}

PUBLIC_API_RESPONSES: ApiResponses = {
    500: {"description": "Unexpected server error"},
}
