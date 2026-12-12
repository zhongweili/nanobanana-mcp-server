"""``Charge``: whether Google may bill one request, for the spend guard (decision D036)."""

from __future__ import annotations


class Charge:
    """Whether Google may charge for one request of a call, its retries included.

    A request that went out counts as charged until an answer says otherwise: after a
    timeout, a cancellation, a lost connection or a 5xx the server cannot tell. The client
    reports what happened; ``SpendGate`` keeps the estimate of the requests still in doubt.
    """

    def __init__(self) -> None:
        self.possible = False
        self._before = False

    def sent(self) -> None:
        """An attempt goes out."""
        self._before = self.possible
        self.possible = True

    def cleared(self) -> None:
        """The last attempt is not booked: never sent, refused (4xx) or answered without a
        usable image. An earlier attempt still in doubt keeps counting."""
        self.possible = self._before
