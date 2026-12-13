"""Minimal production bearer-token sanity checks; not an entropy test."""
import re

_BEARER = re.compile(r'[A-Za-z0-9._~+/-]{24,}={0,2}', re.ASCII)
_PLACEHOLDER_PREFIXES = ('replace-with-', 'change-me', 'example-', 'placeholder-')


def is_plausible_production_bearer(value: object) -> bool:
    """Reject invalid header syntax and obvious repetition, not all weak secrets.

    A passing value is not proof of randomness. Generate each credential with a
    cryptographically secure random generator and store it as a secret.
    """
    if (not isinstance(value, str) or not _BEARER.fullmatch(value)
            or value.lower().startswith(_PLACEHOLDER_PREFIXES)):
        return False
    core = value.rstrip('=')
    if len(set(core)) < 8:
        return False
    for length in range(1, min(32, len(core) // 2) + 1):
        if len(core) % length == 0 and core == core[:length] * (len(core) // length):
            return False
    return True
