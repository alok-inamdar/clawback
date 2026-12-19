"""Narrow agent CLI contract, resumable decision flow and command rejection."""

from __future__ import annotations

import json
from typing import Any

import pytest

import clawback.cli as cli
from clawback.store import Database


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any]]:
    code = cli.main(["agent", *args])
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert len(lines) == 1, captured.out
    payload = json.loads(lines[0])
    assert isinstance(payload, dict)
    return code, payload


def test_json_contract(live_server: tuple[str, Any, Any], capsys: pytest.CaptureFixture[str]) -> None:
    code, inventory = _run(capsys, "inventory", "--scenario", "standard")
    assert code == 0
    assert inventory["schema_version"] == "clawback.cli.v1"
    assert inventory["ok"] is True
    assert inventory["command"] == "inventory"
    assert inventory["scenario"] == "standard"
    assert inventory["synthetic"] is True
    assert len(inventory["snapshots"]) == 7
    assert all(s["receipt"]["status"] == "succeeded" for s in inventory["snapshots"])
    assert inventory["snapshots"][0]["label"] == "day 0"

    code, started = _run(
        capsys, "start", "--scenario", "standard", "--target-hours", "24", "--operation-key", "cli-contract-run-01"
    )
    assert code == 0
    assert started["schema_version"] == "clawback.cli.v1"
    assert started["command"] == "start"
    assert started["run"]["status"] == "queued"
    assert started["run"]["synthetic"] is True
    assert len(started["inventory"]) == 7
    action = started["next"]["actions"][0]
    assert action["action"] == "attempt"
    assert action["candidate_id"] == inventory["snapshots"][0]["id"]
    assert action["reason_codes"] == ["newest_first"]

    code, inspected = _run(capsys, "inspect", "--run", started["run"]["id"])
    assert code == 0
    assert inspected["command"] == "inspect"
    assert inspected["run"]["status"] == "queued"
    assert inspected["attempts"] == []
    assert inspected["next"]["actions"][0]["action"] == "attempt"

    code, bad = _run(capsys, "inventory", "--scenario", "bogus")
    assert code == 2
    assert bad["ok"] is False
    assert bad["error"]["code"] == "invalid_arguments"
    code, bad_flag = _run(capsys, "inventory", "--url", "http://evil.example")
    assert code == 2
    assert bad_flag["ok"] is False
    assert bad_flag["error"]["code"] == "unsupported_argument"


def test_agent_resumes_run(live_server: tuple[str, Any, Any], capsys: pytest.CaptureFixture[str]) -> None:
    code, started = _run(
        capsys, "start", "--scenario", "standard", "--target-hours", "24", "--operation-key", "cli-resume-run-01"
    )
    assert code == 0
    run_id = started["run"]["id"]
    action = started["next"]["actions"][0]
    assert action["action"] == "attempt"

    code, first = _run(
        capsys,
        "attempt",
        "--run",
        run_id,
        "--candidate",
        action["candidate_id"],
        "--reason-code",
        "newest_first",
        "--operation-key",
        "cli-resume-attempt-01",
    )
    assert code == 0
    assert first["command"] == "attempt"
    assert first["attempt"]["outcome"] == "failed"
    assert first["attempt"]["error_category"] == "missing_document"
    failing = [c for c in first["attempt"]["checks"] if c["outcome"] == "fail"]
    assert failing and failing[0]["recommended_action"]
    assert first["run"]["status"] == "active"
    assert first["next"]["actions"][0]["action"] == "attempt"

    code, resumed = _run(capsys, "inspect", "--run", run_id)
    assert code == 0
    assert resumed["run"]["status"] == "active"
    assert len(resumed["attempts"]) == 1
    day_minus_1 = resumed["next"]["actions"][0]["candidate_id"]
    assert day_minus_1 != action["candidate_id"]

    code, second = _run(
        capsys,
        "attempt",
        "--run",
        run_id,
        "--candidate",
        day_minus_1,
        "--reason-code",
        "previous_failed",
        "--operation-key",
        "cli-resume-attempt-02",
    )
    assert code == 0
    assert second["attempt"]["outcome"] == "failed"
    assert second["attempt"]["error_category"] == "document_digest_mismatch"
    assert second["attempt"]["error_category"] != first["attempt"]["error_category"]

    day_minus_2 = second["next"]["actions"][0]["candidate_id"]
    code, third = _run(
        capsys,
        "attempt",
        "--run",
        run_id,
        "--candidate",
        day_minus_2,
        "--reason-code",
        "previous_failed",
        "--operation-key",
        "cli-resume-attempt-03",
    )
    assert code == 0
    assert third["attempt"]["outcome"] == "passed"
    assert third["proof"]["available"] is True
    assert third["next"]["actions"][0]["action"] == "finish"

    code, inspected = _run(capsys, "inspect", "--run", run_id)
    assert code == 0
    states = {item["label"]: item["verification"]["state"] for item in inspected["inventory"]}
    assert states["day 0"] == "failed"
    assert states["day -1"] == "failed"
    assert states["day -2"] == "passed"
    assert states["day -3"] == "untested"
    assert inspected["proof"]["available"] is True

    code, finished = _run(
        capsys, "finish", "--run", run_id, "--operation-key", "cli-resume-finish-01", "--claim", "verified"
    )
    assert code == 0
    assert finished["status"] == "verified"
    verdict = finished["verdict"]
    assert verdict["answer"] == "yes"
    assert verdict["verified_snapshot"]["label"] == "day -2"
    assert verdict["recovery_point_age_hours"] == 48.0
    assert verdict["target_met"] is False
    assert verdict["beyond_target_hours"] == 24.0
    assert verdict["missing_invoice_count"] == 2
    assert verdict["measured"]["real_outage_recovery_estimate"] is None

    code, report = _run(capsys, "report", "--run", run_id)
    assert code == 0
    assert report["ok"] is True
    assert report["schema_version"] == "clawback.cli.v1"
    assert report["run"]["status"] == "verified"
    assert report["proof"]["available"] is True
    assert report["redaction"]

    code, rejected = _run(
        capsys,
        "attempt",
        "--run",
        run_id,
        "--candidate",
        "not-a-uuid",
        "--reason-code",
        "previous_failed",
        "--operation-key",
        "cli-resume-attempt-04",
    )
    assert code == 2
    assert rejected["ok"] is False
    assert rejected["error"]["code"] == "invalid_arguments"


def test_agent_cli_applies_operation_key_prefix(
    live_server: tuple[str, Any, Any],
    database: Database,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_prefix = "live-0123456789ab-"
    second_prefix = "live-ba9876543210-"
    monkeypatch.setenv("CLAWBACK_OPERATION_KEY_PREFIX", first_prefix)
    code, first = _run(
        capsys, "start", "--scenario", "standard", "--target-hours", "24", "--operation-key", "start"
    )
    assert code == 0
    assert first["command"] == "start"
    with database.session() as conn:
        conn.execute("UPDATE runs SET status = 'interrupted' WHERE id = %s", (first["run"]["id"],))
    monkeypatch.setenv("CLAWBACK_OPERATION_KEY_PREFIX", second_prefix)
    code, second = _run(
        capsys, "start", "--scenario", "clean", "--target-hours", "24", "--operation-key", "start"
    )
    assert code == 0
    assert second["command"] == "start"
    assert second["run"]["id"] != first["run"]["id"]
    with database.session() as conn:
        rows = conn.execute(
            "SELECT operation_key FROM operations WHERE operation_key IN (%s, %s)",
            (first_prefix + "start", second_prefix + "start"),
        ).fetchall()
    stored = {str(row["operation_key"]) for row in rows}
    assert stored == {first_prefix + "start", second_prefix + "start"}
    assert len(stored) == 2


def test_agent_reveal_compact_in_finish_and_inspect(
    live_server: tuple[str, Any, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = cli.main(
        ["challenge", "create", "--seed", "commit-seed-0001", "--operation-key", "cli-compact-ch-01"]
    )
    created = json.loads(capsys.readouterr().out.strip())
    assert code == 0, created
    challenge_id = created["challenge"]["id"]

    code, started = _run(
        capsys,
        "start",
        "--challenge",
        challenge_id,
        "--target-hours",
        "24",
        "--operation-key",
        "cli-compact-start-01",
    )
    assert code == 0, started
    run_id = started["run"]["id"]
    choice = started["available_actions"]["base_attempts"][0]

    code, attempted = _run(
        capsys,
        "attempt",
        "--run",
        run_id,
        "--candidate",
        choice["snapshot_id"],
        "--reason-code",
        choice["reason_codes"][0],
        "--operation-key",
        "cli-compact-attempt-01",
    )
    assert code == 0, attempted

    code, finished = _run(capsys, "finish", "--run", run_id, "--operation-key", "cli-compact-finish-01")
    assert code == 0, finished
    reveal = finished["challenge"]["reveal"]
    assert "inventory" not in reveal
    assert reveal["commitment_verified"] is True
    assert reveal["faults"]
    assert reveal["comparison"]
    expected_keys = {
        "filename",
        "day_index",
        "fault_type",
        "detected",
        "repaired",
        "outcome",
        "error_category",
    }
    for item in reveal["comparison"]:
        assert set(item) == expected_keys
    for key in ("seed", "salt", "commitment", "algorithm", "note"):
        assert key in reveal

    code, inspected = _run(capsys, "inspect", "--run", run_id)
    assert code == 0, inspected
    assert inspected["challenge"]["reveal"] == reveal

    code, report = _run(capsys, "report", "--run", run_id)
    assert code == 0, report
    report_reveal = report["challenge"]["reveal"]
    assert report_reveal["inventory"]
    assert "injected_fault" in report_reveal["comparison"][0]
    assert "observed" in report_reveal["comparison"][0]


def test_rejects_arbitrary_command(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _must_not_call(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("arbitrary command must be rejected before any HTTP call")

    monkeypatch.setattr(cli, "_api_request", _must_not_call)
    for args in (
        ["agent", "execute", "docker", "ps"],
        ["agent", "run", "--candidate", "../../etc/passwd"],
        ["agent", "inspect", "--run", "../../etc/passwd"],
        ["agent", "inspect", "--run", "00000000-0000-4000-8000-000000000000", "--extra", "x"],
        [
            "agent",
            "attempt",
            "--run",
            "00000000-0000-4000-8000-000000000000",
            "--candidate",
            "00000000-0000-4000-8000-000000000000",
            "--reason-code",
            "arbitrary",
            "--operation-key",
            "abcdefgh",
        ],
        ["docker", "ps"],
        [],
    ):
        code = cli.main(args)
        captured = capsys.readouterr()
        assert code == 2, (args, captured.out)
        payload = json.loads(captured.out.strip())
        assert payload["schema_version"] == "clawback.cli.v1"
        assert payload["ok"] is False
        assert payload["error"]["code"] in (
            "unsupported_command",
            "unsupported_argument",
            "invalid_arguments",
        )
