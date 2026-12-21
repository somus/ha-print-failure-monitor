"""Early checks: the on-device model scores frames between scheduled checks and learns this printer.

It never decides a failure. A high score only asks the coordinator for a decision-model check sooner, and
every decision-model answer becomes a labelled frame the output layer is refit on after each print.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import statistics
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util.hass_dict import HassKey

from .const import CONF_CROP, DOMAIN
from .local_model import FIRES_AT, LEARNED, Learner, LocalModel
from .questions import VISIBLE

if TYPE_CHECKING:
    from .coordinator import PrintFailureCoordinator

_LOGGER = logging.getLogger(__name__)

# A frame is scored this often during a print. A score at or above FIRES_AT on a learned question starts a check
# early; on printers the model never trained on, that fired on about 7% of clean frames and 73% of failure frames.
SCORE_INTERVAL = timedelta(seconds=10)
# A check records the on-device scores of a frame scored at most this long before it, for judging triggers later
RECENT_SCORES = 30

# One on-device model for every printer: it never changes after loading, and each printer keeps its own output layer.
LOCAL_MODEL: HassKey[asyncio.Future[LocalModel]] = HassKey(f"{DOMAIN}_local_model")


async def _local_model(hass: HomeAssistant) -> LocalModel:
    if LOCAL_MODEL not in hass.data:
        hass.data[LOCAL_MODEL] = hass.async_add_executor_job(LocalModel)
    try:
        return await hass.data[LOCAL_MODEL]
    except Exception:
        hass.data.pop(LOCAL_MODEL, None)  # let the next printer try again
        raise


def _timed(fn, *args):
    """Run a blocking call and also return how long it took in milliseconds; for diagnostics."""
    start = time.perf_counter()
    result = fn(*args)
    return result, round((time.perf_counter() - start) * 1000)


def _learned_path(hass: HomeAssistant, entry_id: str) -> Path:
    return Path(hass.config.path(".storage", f"{DOMAIN}.{entry_id}.learned.npz"))


async def async_remove_learned(hass: HomeAssistant, entry_id: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        await hass.async_add_executor_job(os.remove, _learned_path(hass, entry_id))


class EarlyChecks:
    """One printer's on-device scoring and learning. The coordinator says when a check may start early and
    runs it; this decides when a frame looks like one is worth asking for.
    """

    def __init__(self, coordinator: PrintFailureCoordinator, model: LocalModel, source: str) -> None:
        self.coordinator = coordinator
        self.hass = coordinator.hass
        self.model = model
        self.learner = Learner(model, _learned_path(self.hass, coordinator.config_entry.entry_id), source)
        self._busy = False
        self._lock = asyncio.Lock()
        self._score_ms: deque[int] = deque(maxlen=50)  # recent scoring times, for diagnostics
        self._refit_ms: int | None = None
        self._recent: tuple[float, dict[str, float]] | None = None  # monotonic time and scores of the last frame

    @classmethod
    async def async_start(cls, coordinator: PrintFailureCoordinator, source: str) -> EarlyChecks:
        """Load the shared model and this printer's learned frames, and start scoring."""
        self = cls(coordinator, await _local_model(coordinator.hass), source)
        await self.hass.async_add_executor_job(self.learner.load)
        coordinator.config_entry.async_on_unload(async_track_time_interval(self.hass, self._tick, SCORE_INTERVAL))
        return self

    def stats(self) -> dict:
        """Learned frames and timings on this machine."""
        return {
            **self.learner.stats(),
            "score_ms": statistics.median(self._score_ms) if self._score_ms else None,
            "refit_ms": self._refit_ms,
        }

    def recent_scores(self) -> dict[str, float] | None:
        """The last scored frame's scores, if it was scored recently enough to stand for the frame being checked."""
        if self._recent and time.monotonic() - self._recent[0] <= RECENT_SCORES:
            return self._recent[1]
        return None

    async def _tick(self, _now: datetime) -> None:
        """Score the current frame and start a check early if it looks like a failure."""
        coordinator = self.coordinator
        questions = [q for q in LEARNED if q in coordinator.questions]
        if self._busy or not questions or not coordinator.early_check_allowed():
            return
        self._busy = True
        try:
            image = await coordinator.async_camera_image()
            scores, ms = await self.hass.async_add_executor_job(
                _timed, self.model.score, image.content, coordinator.option(CONF_CROP), self.learner.out
            )
            self._score_ms.append(ms)
            self._recent = (time.monotonic(), scores)
        except Exception as err:  # noqa: BLE001  the scheduled checks carry on regardless
            _LOGGER.debug("On-device scoring failed: %s", err)
            return
        finally:
            self._busy = False
        score = max(scores[q] for q in questions)
        _LOGGER.debug("On-device scores %s", scores)
        if score >= FIRES_AT and scores[VISIBLE] >= 0.5:
            _LOGGER.debug("On-device score %.2f, asking for a check now", score)
            await coordinator.async_check_early()

    async def async_learn(self, frame: bytes, answers: dict[str, float], scheduled: bool) -> None:
        """Keep a checked frame and the decision model's answers to learn from."""
        learner, source = self.learner, self.learner.source
        try:
            feats = await self.hass.async_add_executor_job(self.model.embed, frame)
        except Exception as err:  # noqa: BLE001  learning is best effort
            _LOGGER.debug("On-device model couldn't read the frame: %s", err)
            return
        async with self._lock:
            if learner.source == source:  # not cropped differently meanwhile
                learner.add(feats, answers, scheduled)

    @property
    def unsaved(self) -> bool:
        """Frames were added since the last refit."""
        return bool(self.learner.added)

    async def async_learn_from_print(self) -> None:
        """After a print, refit the output layer on this printer's frames and save them."""
        learner = self.learner
        async with self._lock:
            try:
                new_frames = learner.added
                refit, ms = await self.hass.async_add_executor_job(_timed, learner.fit)
                if refit:
                    _LOGGER.debug("On-device model refit on %s frames", learner.fitted_on)
                if new_frames and not learner.added:  # a refit ran, kept or not (fit skips with too few frames)
                    self._refit_ms = ms
                await self.hass.async_add_executor_job(learner.save)
            except Exception as err:  # noqa: BLE001  the shipped or last good fit stays in use
                _LOGGER.warning("On-device model learning failed: %s", err)

    async def async_save(self) -> None:
        """Save frames not yet saved, from a print still running at shutdown."""
        if self.unsaved:
            async with self._lock:
                await self.hass.async_add_executor_job(self.learner.save)

    def start_over(self, source: str) -> None:
        """Frames from another camera view can't be learned from: go back to the shipped model."""
        self.learner.start_over(source)
