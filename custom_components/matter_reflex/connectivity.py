"""Warn about sustained peer subscription failures without changing ownership."""

from homeassistant.core import CoreState, callback
from homeassistant.helpers.event import async_call_later

from .transport import CHANNEL_ERRORS, peer_counts

PEER_GRACE_SECONDS = 120


class PeerConnectivity:
    def __init__(self, runtime):
        self.runtime = runtime
        self.pending = None
        self.cancel = None
        self.warned = False
        self.generation = 0

    @callback
    def stop(self):
        if self.cancel is not None:
            self.cancel()
            self.cancel = None
        self.generation += 1
        self.pending = None
        self.warned = False
        self.runtime.clear_issue("peers")

    def missing(self):
        rt = self.runtime
        if (
            rt.hass.state is not CoreState.running
            or not rt.monitor.online
            or not rt.rules_synchronized
        ):
            return None
        counts = peer_counts(rt.status)
        if counts is None or counts[0] == counts[1]:
            return None
        return counts

    @callback
    def update(self):
        counts = self.missing()
        if counts is None:
            self.stop()
            return
        identity = (self.runtime.status["hash"], counts[1])
        if identity != self.pending:
            self.stop()
            self.pending = identity
            self.cancel = async_call_later(
                self.runtime.hass, PEER_GRACE_SECONDS, self.elapsed
            )
        elif self.warned:
            self.warn(counts)

    @callback
    def elapsed(self, _now):
        self.cancel = None
        rt = self.runtime
        rt.entry.async_create_background_task(
            rt.hass, self.check(), "peer_connectivity"
        )

    async def check(self):
        generation, identity = self.generation, self.pending
        if identity is None:
            return
        rt = self.runtime
        try:
            # Never create a Repair from a stale cached failure. Refresh through
            # the negotiated management channel before making the warning visible.
            await rt.monitor.refresh(rt.monitor.client)
        except CHANNEL_ERRORS:
            if generation == self.generation:
                self.stop()
            return
        counts = self.missing()
        if generation == self.generation and identity == self.pending and counts:
            self.warned = True
            self.warn(counts)

    def warn(self, counts):
        subscribed, required = counts
        self.runtime.issue(
            "peers", f"{subscribed} of {required} required Matter peers are subscribed."
        )
