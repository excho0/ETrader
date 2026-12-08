"""Bounded exception descriptions for caller-visible connection diagnostics."""


def connection_failure_category(error: Exception) -> str:
    if isinstance(error, TimeoutError):
        return "Connection timed out"
    if isinstance(error, ConnectionRefusedError):
        return "Connection refused"
    if isinstance(error, ConnectionError):
        return "Connection failed"
    if isinstance(error, OSError):
        return "Network error"
    return "Connection or broker operation failed"
