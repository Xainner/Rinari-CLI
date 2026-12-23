"""What one answer may spend in asking again, and who has to wait.

Several roads ask a provider again after a failure: a renewed sign-in, a request
without what was refused, the search for the protocol that a model speaks, a
retry, the fallback model. One `Allowance` per answer is shared by all of them,
so that they do not multiply each other. The router counts every request where
it goes out: when none is left, whoever asks again gets the last failure back.

`HOLDS` is what this process knows of the waits that providers asked for. A call
that comes meanwhile waits for what is left of it when that is short (one wait of
its own), and those who waited go one after another instead of all at once. For a
longer one it asks (`insists`): what another call was told may not hold for it, a
limit can be lifted before its time, and only the provider knows. So it never makes
a call fail, nor keeps somebody minutes without asking. If it answers, the wait is
over for everybody.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Hashable
from typing import Any

from rinari.providers.errors import ProviderError

#: What the search for a protocol may take, once per answer.
_PROBES = 3
#: The attempts of a fallback model when those before it left it fewer.
FALLBACK_ATTEMPTS = 3
#: Between two calls that waited for the same moment, and in how long all go.
SPACING_S = 0.5
SPREAD_S = 10.0


def _requests(attempts: int) -> int:
    """Requests for so many attempts: each may need a correction, which the next
    one does not remember."""
    return 2 * attempts + _PROBES


class Allowance:
    """What is left to one answer: requests, waits and the time of its turn.

    `wait_s` is the longest that one wait took before a provider's was respected
    whole. A longer one counts as the several it takes the place of, so nothing
    takes more time in all than it did.
    """

    def __init__(
        self,
        attempts: int = 3,
        wait_s: float = 30.0,
        time_left: Callable[[], float] | None = None,
    ) -> None:
        self.waits = attempts - 1
        self.wait_s = wait_s
        self.requests = _requests(attempts)
        self.time_left = time_left or (lambda: math.inf)
        #: What the last request came back with, None when it was answered.
        self.failure: Exception | None = None
        #: What it has taken so far, for whoever tells how it went: the attempt of
        #: the model that is asked now, all that went out, and what was waited.
        self.attempt = 1
        self.asked = 0
        self.waited_s = 0.0
        #: It asks even while a wait that another call was told is not over.
        self.insists = False

    def cost(self, seconds: float) -> int:
        return max(1, math.ceil(seconds / self.wait_s))

    def fits(self, seconds: float) -> bool:
        return (
            self.requests > 0 and self.cost(seconds) <= self.waits and seconds <= self.time_left()
        )

    def spend(self, seconds: float) -> None:
        self.waits -= self.cost(seconds)
        self.waited_s += seconds

    def take(self) -> bool:
        """Count one more request, unless the last one failed and none is left."""
        if self.requests <= 0 and self.failure is not None:
            return False
        self.requests -= 1
        self.asked += 1
        return True

    def hand_over(self) -> None:
        """Another model goes on with what is left, or with a few attempts."""
        self.waits = max(self.waits, FALLBACK_ATTEMPTS - 1)
        self.requests = max(self.requests, _requests(FALLBACK_ATTEMPTS))
        self.failure = None
        self.attempt = 1
        self.insists = False


def may_ask_again(request: Any, failure: Exception) -> bool:
    """For an adapter that corrects its own request: whether it may go out at
    once, which counts it."""
    if getattr(failure, "retry_after", None):
        return False
    if request.allowance is None:
        return True
    request.allowance.failure = failure
    return request.allowance.take()


class _Hold:
    __slots__ = ("code", "said", "until", "waiting")

    def __init__(self) -> None:
        self.until = 0.0
        self.code: Any = None
        self.said: dict[str, Any] = {}
        self.waiting = 0

    def turn(self) -> float:
        place, self.waiting = self.waiting, self.waiting + 1
        return (place * SPACING_S) % SPREAD_S


class Holds:
    """Until when each account is not asked for a model, as its provider said."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._held: dict[Hashable, _Hold] = {}

    def learn(self, key: Hashable, failure: ProviderError) -> None:
        """Keep the wait that `failure` brought, and give it its turn after it."""
        with self._lock:
            now = self.clock()
            self._held = {k: hold for k, hold in self._held.items() if hold.until > now}
            hold = self._held.setdefault(key, _Hold())
            hold.until = max(hold.until, now + (failure.retry_after or 0.0))
            hold.code = failure.error_code
            hold.said = {
                name: failure.details[name]
                for name in ("http_status", "limit_kind", "resets_at")
                if name in failure.details
            }
            failure.spread_s = hold.turn()

    def over(self, key: Hashable) -> None:
        """It answered before its time: whoever waits for that may ask."""
        with self._lock:
            self._held.pop(key, None)

    def refusal(self, key: Hashable, model: str | None) -> ProviderError | None:
        """What stops a call that would come before its time, None once it may ask."""
        with self._lock:
            hold = self._held.get(key)
            left = hold.until - self.clock() if hold is not None else 0.0
            if hold is None or left <= 0:
                return None
            failure = ProviderError(
                "The provider asked for a wait that is not over, so it was not asked",
                code=hold.code,
                retryable=True,
                retry_after=left,
                model=model,
            )
            failure.details.update(hold.said, held=True)
            failure.spread_s = hold.turn()
            return failure


HOLDS = Holds()
