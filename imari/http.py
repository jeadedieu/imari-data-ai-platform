"""An HTTP GET that survives unreliable APIs (the same idea as the Karoo project)."""
from __future__ import annotations

import logging
import random
import time

import requests

log = logging.getLogger("http")


class SourceError(Exception):
    """A source could not be read. The message says which and why."""


def get_json(session: requests.Session, url: str, params: dict | None = None,
             max_attempts: int = 5, timeout: tuple[float, float] = (5, 30)) -> object:
    """
    Retry temporary problems (429, 5xx, timeouts, dropped connections) with exponential
    backoff; fail immediately on other 4xx errors, which retrying cannot fix.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            response = session.get(url, params=params, timeout=timeout)
        except (requests.Timeout, requests.ConnectionError) as exc:
            reason, wait = type(exc).__name__, backoff(attempt)
        else:
            if response.status_code == 200:
                return response.json()
            if response.status_code == 429:
                reason = "429 rate limited"
                wait = float(response.headers.get("Retry-After", backoff(attempt)))
            elif response.status_code >= 500:
                reason, wait = f"{response.status_code} server error", backoff(attempt)
            else:
                raise SourceError(f"{response.status_code} from {url}: {response.text[:200]}")
        if attempt == max_attempts:
            raise SourceError(f"Gave up on {url} after {max_attempts} attempts ({reason})")
        log.warning("%s - retry %d/%d in %.1fs", reason, attempt, max_attempts - 1, wait)
        time.sleep(wait)
    raise AssertionError("unreachable")


def backoff(attempt: int) -> float:
    return min(2 ** (attempt - 1), 30) + random.uniform(0, 0.5)
