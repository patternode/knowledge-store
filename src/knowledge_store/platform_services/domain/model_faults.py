"""Why a call to the model failed, when the cause is the connection and not the question.

An exception's own text can name ARNs, buckets and endpoints, so it is logged and never shown. What a
person is told is one fixed sentence per kind of fault, chosen from the class names, service error codes
and HTTP statuses along the exception's chain of causes, for Bedrock and the Anthropic API alike. A fault
that is none of these has no sentence here, and the caller says its own.
"""

from __future__ import annotations

REASONS = {
    "credentials": "The store could not sign in to its model provider. Whoever runs it has to renew the sign-in or the key.",
    "denied": "The model provider refused the call. Whoever runs the store has to give it access to the model.",
    "setup": "The store's model is not set up: a region, a profile or a model id is missing or wrong.",
    "throttled": "The model is over its rate limit or quota just now. Ask again in a few minutes.",
    "timeout": "The model took too long to reply. Ask again, or ask for less at a time.",
    "network": "The model provider could not be reached. Ask again in a few minutes.",
}

# In order: a refresh that fails inside a timeout is a sign-in problem, not a slow network.
_NAMES = {
    "credentials": {"NoCredentialsError", "PartialCredentialsError", "CredentialRetrievalError", "TokenRetrievalError",
                    "SSOTokenLoadError", "UnauthorizedSSOTokenError", "ExpiredTokenException", "ExpiredToken",
                    "UnrecognizedClientException", "InvalidClientTokenId", "InvalidSignatureException", "AuthenticationError"},
    "setup": {"NoRegionError", "ProfileNotFound", "ResourceNotFoundException"},
    "denied": {"AccessDeniedException", "AccessDenied", "PermissionDeniedError"},
    "throttled": {"ThrottlingException", "TooManyRequestsException", "ServiceQuotaExceededException",
                  "ModelThrottledException", "ModelNotReadyException", "RateLimitError"},
    "timeout": {"ReadTimeoutError", "ConnectTimeoutError", "TimeoutError", "ModelTimeoutException", "APITimeoutError"},
    "network": {"EndpointConnectionError", "ConnectionClosedError", "ProxyConnectionError", "SSLError", "ConnectionError",
                "ServiceUnavailableException", "APIConnectionError"},
}
_STATUS = {401: "credentials", 403: "denied", 408: "timeout", 429: "throttled", 503: "network", 504: "timeout", 529: "throttled"}


def _kind(exc: BaseException) -> str | None:
    names = {c.__name__ for c in type(exc).__mro__}
    response = getattr(exc, "response", None)
    code = (response.get("Error") or {}).get("Code") if isinstance(response, dict) else None
    if isinstance(code, str):
        names.add(code)
    named = next((kind for kind, known in _NAMES.items() if names & known), None)
    if named:
        return named
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    return _STATUS.get(status) if isinstance(status, int) else None


def kind(exc: BaseException | None) -> str | None:
    """The kind of fault behind an exception or any of its causes, or None."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        found = _kind(exc)
        if found:
            return found
        exc = exc.__cause__ or exc.__context__
    return None


def reason(exc: BaseException | None) -> str | None:
    """What to tell the person who asked, or None when the fault is not the connection to the model."""
    found = kind(exc)
    return REASONS[found] if found else None
