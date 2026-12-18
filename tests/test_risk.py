from __future__ import annotations

import copy
import math

import pytest

from rerack.models import Drive, Grade, MediaType, Protocol
from rerack.risk import RiskModel, assess, default_model


def test_shipped_model_is_trained_on_backblaze_and_sane():
    m = default_model()
    assert "Backblaze" in m.spec["source"]
    assert m.spec["train_rows"] > 10_000
    assert m.spec["metrics"]["roc_auc"] > 0.75
    assert 0 < m.threshold_a <= m.threshold_b < 1
    # the grades separate risk on held-out drives
    assert m.spec["metrics"]["fail_rate_C"] > 10 * m.spec["metrics"]["fail_rate_A"]


def test_healthy_vs_failing(healthy_drive, failing_drive):
    good, bad = assess(healthy_drive), assess(failing_drive)
    assert good.grade is Grade.A
    assert bad.grade is Grade.C
    assert bad.probability > 20 * good.probability
    assert any("Reallocated" in r or "Pending" in r or "uncorrectable" in r.lower() for r in bad.reasons)


@pytest.mark.parametrize("attr", ["smart_5_raw", "smart_197_raw"])
def test_key_error_counters_raise_risk(healthy_drive, attr):
    worse = copy.deepcopy(healthy_drive)
    worse.smart[attr] = 500
    assert assess(worse).probability > assess(healthy_drive).probability


def test_error_counters_are_monotone():
    """Trained with non-negative weights: more errors never lowers the risk."""
    m = default_model()
    for name in m.spec["monotone_increasing"]:
        assert m.coef[m.features.index(name)] >= 0


def test_contributions_explain_the_prediction(failing_drive):
    m = default_model()
    p, contrib = m.predict(failing_drive)
    logit = m.intercept + sum(contrib.values())
    assert math.isclose(p, 1 / (1 + math.exp(-logit)), rel_tol=1e-9)
    assert set(contrib) == set(m.features)


def test_drive_predicting_its_own_failure_is_always_c(healthy_drive):
    healthy_drive.failure_predicted = True
    r = assess(healthy_drive)
    assert r.grade is Grade.C and r.method == "override"


def test_bmc_warning_caps_at_b(healthy_drive):
    healthy_drive.health = "Warning"
    assert assess(healthy_drive).grade is Grade.B


def test_missing_telemetry_is_conservative():
    r = assess(Drive("X", media=MediaType.HDD, protocol=Protocol.SATA))
    assert r.grade is Grade.B
    r = assess(Drive("X", media=MediaType.HDD, protocol=Protocol.SATA, health="Warning"))
    assert r.grade is Grade.C


@pytest.mark.parametrize(
    ("log", "grade"),
    [
        ({"percentage_used": 5, "available_spare": 100, "media_errors": 0, "critical_warning": 0}, Grade.A),
        ({"percentage_used": 70, "available_spare": 100, "media_errors": 0, "critical_warning": 0}, Grade.B),
        ({"percentage_used": 95, "available_spare": 100, "media_errors": 0, "critical_warning": 0}, Grade.C),
        ({"percentage_used": 5, "available_spare": 5, "media_errors": 0, "critical_warning": 0}, Grade.C),
        ({"percentage_used": 5, "available_spare": 100, "media_errors": 2, "critical_warning": 0}, Grade.C),
        ({"percentage_used": 5, "available_spare": 100, "media_errors": 0, "critical_warning": 1}, Grade.C),
    ],
)
def test_nvme_rules(log, grade):
    d = Drive("N", media=MediaType.SSD, protocol=Protocol.NVME, capacity_bytes=1_600_000_000_000, nvme=log)
    assert assess(d).grade is grade


def test_sata_ssd_uses_bmc_life_left():
    d = Drive("S", media=MediaType.SSD, protocol=Protocol.SATA, life_left_pct=80, smart={"smart_5_raw": 0})
    assert assess(d).grade is Grade.A
    d.life_left_pct = 5
    assert assess(d).grade is Grade.C


def test_model_spec_validation():
    spec = copy.deepcopy(default_model().spec)
    spec["coef"] = spec["coef"][:-1]
    with pytest.raises(ValueError):
        RiskModel(spec)
    spec = copy.deepcopy(default_model().spec)
    spec["thresholds"] = {"A": 0.5, "B": 0.1}
    with pytest.raises(ValueError):
        RiskModel(spec)
