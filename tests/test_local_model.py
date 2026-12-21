"""The on-device model's learning, without Home Assistant."""

import numpy as np
import pytest

from custom_components.print_failure_monitor import local_model
from custom_components.print_failure_monitor.local_model import LEARNED, Learner, LocalModel

CLEAN = {"plate_visible": 0.9, "spaghetti": 0.15, "detached": 0.15, "nozzle_blob": 0.1}


@pytest.fixture(scope="module")
def model():
    return LocalModel()


@pytest.fixture
def learner(model, tmp_path):
    return Learner(model, tmp_path / "learned.npz", "camera.p1s")


def _anchor(model, failing):
    cols = [model.questions.index(q) for q in LEARNED]
    keep = (np.nan_to_num(model.anchor_t[:, cols], nan=0).max(1) > 0.5) == failing
    return model.anchor_x[keep], model.anchor_t[keep]


def _add_clean(model, learner, n):
    """Frames like the anchor set's clean ones, with the decision model's answers for them."""
    x, t = _anchor(model, failing=False)
    for i in np.random.default_rng(0).integers(0, len(x), n):
        learner.add(x[i], dict(zip(model.questions, t[i].tolist(), strict=True)), scheduled=True)


def _fires_on_failures(model, out=None):
    x, _ = _anchor(model, failing=True)
    cols = [model.questions.index(q) for q in LEARNED]
    return (model.probs(x, out)[:, cols].max(1) >= local_model.FIRES_AT).mean()


def test_learns_after_enough_frames(model, learner):
    _add_clean(model, learner, local_model.MIN_FRAMES - 1)
    assert not learner.fit()  # too few frames yet
    _add_clean(model, learner, 1)
    assert learner.fit()
    assert learner.fitted_on == local_model.MIN_FRAMES
    assert not np.array_equal(learner.out[0], model.shipped[0])
    assert _fires_on_failures(model, learner.out) >= _fires_on_failures(model, model.shipped)
    assert not learner.fit()  # nothing new since


def _refit_to(monkeypatch, model, change):
    """Make every refit return change(question, shipped weights, shipped bias) instead of fitting."""

    def fit_output(parts, w0, b0):
        [k] = [k for k in range(len(model.questions)) if np.array_equal(model.shipped[0][k], w0)]
        return change(model.questions[k], w0, b0)

    monkeypatch.setattr(local_model, "fit_output", fit_output)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda q, w0, b0: (np.zeros_like(w0), -10.0), id="never fires"),
        pytest.param(
            lambda q, w0, b0: (np.zeros_like(w0), -10.0) if q == "detached" else (w0, b0), id="one question stops"
        ),
        pytest.param(lambda q, w0, b0: (np.zeros_like(w0), 10.0), id="always fires"),
    ],
)
def test_refits_that_would_do_worse_are_thrown_away(model, learner, monkeypatch, change):
    """Each question must still fire on its held-out failures, and clean frames mustn't fire more often."""
    _add_clean(model, learner, local_model.MIN_FRAMES)
    _refit_to(monkeypatch, model, change)
    assert not learner.fit()
    np.testing.assert_array_equal(learner.out[0], model.shipped[0])


def test_keeps_the_largest_step_toward_a_refit_that_passes(model, learner, monkeypatch):
    _add_clean(model, learner, local_model.MIN_FRAMES)
    _refit_to(monkeypatch, model, lambda q, w0, b0: (w0 + 1, b0))
    tried = []

    def passes(self, out):
        tried.append(out)
        return len(tried) == 3  # the full refit and 75% fail

    monkeypatch.setattr(Learner, "_better_than_shipped", passes)
    assert learner.fit()
    assert learner.stats()["step"] == 0.5
    k = model.questions.index("spaghetti")
    np.testing.assert_allclose(learner.out[0][k], model.shipped[0][k] + 0.5, atol=1e-6)
    np.testing.assert_array_equal(learner.out[0][0], model.shipped[0][0])  # plate_visible is never learned


def test_holds_out_some_clean_frames_from_scheduled_checks(model, learner):
    """Only scheduled checks are a fair sample of the printer, so only they judge false triggers."""
    x, _ = _anchor(model, failing=False)
    for i in range(10):
        learner.add(x[i], CLEAN, scheduled=True)
        learner.add(x[i], CLEAN, scheduled=False)
    learner.add(x[0], {**CLEAN, "spaghetti": 0.9}, scheduled=True)
    assert learner.stats()["held_out"] == 2  # every 5th frame, and only scheduled clean ones
    assert learner.stats()["scheduled"] == 11


def test_anchor_set_outweighs_failures_called_clean(model, learner):
    """Local answers can't talk it out of failures the anchor set knows."""
    x, _ = _anchor(model, failing=True)
    for frame in x[: local_model.MIN_FRAMES]:
        learner.add(frame, CLEAN, scheduled=True)
    learner.fit()
    assert _fires_on_failures(model, learner.out) >= _fires_on_failures(model, model.shipped)


def test_few_failures_still_count(model, learner, monkeypatch):
    """A printer's rare failures weigh more than their share of its frames, so they move the refit."""
    x, _ = _anchor(model, failing=False)
    rng = np.random.default_rng(1)
    failures = x[rng.choice(len(x), 10, replace=False)]
    for frame in x[rng.integers(0, len(x), 500)]:
        learner.add(frame, CLEAN, scheduled=True)
    for frame in failures:
        learner.add(frame, {**CLEAN, "spaghetti": 0.9}, scheduled=False)
    monkeypatch.setattr(Learner, "_better_than_shipped", lambda self, out: True)
    k = model.questions.index("spaghetti")

    def spaghetti_after_fit(weight):
        monkeypatch.setattr(local_model, "FAILURE_WEIGHT", weight)
        learner.added = 1
        assert learner.fit()
        return model.probs(failures, learner.out)[:, k].mean()

    assert spaghetti_after_fit(local_model.FAILURE_WEIGHT) > spaghetti_after_fit(1) + 0.05  # 1: per frame


def test_learned_frames_reload_only_for_the_same_source_and_model(model, learner, tmp_path):
    _add_clean(model, learner, local_model.MIN_FRAMES)
    assert learner.fit()
    learner.save()
    learned_w = learner.out[0].copy()

    again = Learner(model, learner.path, "camera.p1s")
    again.load()
    assert again.stats() == learner.stats()
    assert again.stats()["fitted_on"] == local_model.MIN_FRAMES
    np.testing.assert_array_equal(again.out[0], learned_w)

    other_source = Learner(model, learner.path, "camera.other")
    other_source.load()
    assert other_source.stats()["frames"] == 0
    np.testing.assert_array_equal(other_source.out[0], model.shipped[0])

    model.version, version = "new-release", model.version
    try:
        newer = Learner(model, learner.path, "camera.p1s")
        newer.load()
        assert newer.stats()["frames"] == 0
    finally:
        model.version = version


def test_oldest_clean_frames_make_room(model, learner, monkeypatch):
    monkeypatch.setattr(local_model, "MAX_FRAMES", 10)
    x, _ = _anchor(model, failing=False)
    learner.add(x[0], {**CLEAN, "spaghetti": 0.9}, scheduled=True)
    for frame in x[1:12]:
        learner.add(frame, CLEAN, scheduled=True)
    assert learner.stats()["frames"] == 10
    assert learner.stats()["failures"] == 1  # the failure is older than every clean frame but stays
