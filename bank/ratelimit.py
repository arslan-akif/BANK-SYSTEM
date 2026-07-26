"""A tiny fixed-window rate limiter for brute-force protection.

Backed by Django's cache framework. In development that's the in-memory
LocMemCache (per process), which is fine for the dev server. In production use
a shared cache (Redis/Memcached) so the limit holds across workers.

Failures are counted per ``(scope, identifier)`` — we key on the client IP — and
the count expires ``LOGIN_RATELIMIT_WINDOW`` seconds after the *first* failure.
A successful login resets the counter.
"""

from django.conf import settings
from django.core.cache import cache

DEFAULT_ATTEMPTS = 5
DEFAULT_WINDOW = 900  # 15 minutes


def _limit() -> int:
    return getattr(settings, "LOGIN_RATELIMIT_ATTEMPTS", DEFAULT_ATTEMPTS)


def _window() -> int:
    return getattr(settings, "LOGIN_RATELIMIT_WINDOW", DEFAULT_WINDOW)


def _key(scope: str, identifier: str) -> str:
    return f"zb-ratelimit:{scope}:{identifier}"


def is_locked(scope: str, identifier: str) -> bool:
    """True once too many recent failures have accumulated."""
    return cache.get(_key(scope, identifier), 0) >= _limit()


def record_failure(scope: str, identifier: str) -> int:
    """Count one failed attempt; return the running total for this window."""
    key = _key(scope, identifier)
    # add() only sets the seed (with its expiry) if the key is absent, so the
    # window is anchored to the first failure and incr() never refreshes it.
    cache.add(key, 0, timeout=_window())
    try:
        return cache.incr(key)
    except ValueError:
        # Key expired between add() and incr(); treat as a fresh first failure.
        cache.set(key, 1, timeout=_window())
        return 1


def reset(scope: str, identifier: str) -> None:
    cache.delete(_key(scope, identifier))
