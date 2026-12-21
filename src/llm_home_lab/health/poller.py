"""The background health poll: one probe round of every node per interval."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

health_logger = logging.getLogger("llm_home_lab.health")

ProbeRound = Callable[[], Awaitable[list[dict[str, object]]]]


class HealthPoller:
    """Runs a probe round every interval and keeps the newest complete one.

    /health/ready serves that round, so a readiness check sends no traffic to the nodes
    (ADR 0032). ``latest`` is None until the first round finishes, after a round fails, and
    whenever the poller is not running.
    """

    def __init__(self, probe_round: ProbeRound) -> None:
        self._probe_round = probe_round
        self._latest: list[dict[str, object]] | None = None

    @property
    def latest(self) -> list[dict[str, object]] | None:
        return self._latest

    async def run(self, interval: float) -> None:
        try:
            while True:
                try:
                    self._latest = await self._probe_round()
                except Exception:
                    # One bad tick (a host timing out, an unexpected error) must not kill the
                    # loop — that would silently reintroduce the exact bug this poller fixes.
                    self._latest = None
                    health_logger.exception("background health poll tick failed; retrying")
                await asyncio.sleep(interval)
        finally:
            self._latest = None
