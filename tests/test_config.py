"""Per-instance settings and Docker label validation."""

from __future__ import annotations

import dataclasses

import pytest

from clawback.config import Settings


def test_instance_name_defaults_to_clawback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAWBACK_INSTANCE", raising=False)
    settings = Settings.from_env()
    assert settings.instance_name == "clawback"
    assert settings.project_label == "clawback.project=clawback"


def test_instance_name_reads_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAWBACK_INSTANCE", "clawback-sentry")
    settings = Settings.from_env()
    assert settings.instance_name == "clawback-sentry"
    assert settings.project_label == "clawback.project=clawback-sentry"


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        "Clawback",
        "1clawback",
        "-clawback",
        "clawback_",
        "clawback.sentry",
        "clawback sentry",
        "a" * 32,
    ],
)
def test_instance_name_rejects_invalid_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    base = Settings.from_env()
    with pytest.raises(ValueError):
        dataclasses.replace(base, instance_name=value)
    if value.strip():
        monkeypatch.setenv("CLAWBACK_INSTANCE", value)
        with pytest.raises(ValueError):
            Settings.from_env()
