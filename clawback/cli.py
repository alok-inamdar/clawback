"""Operator CLI and narrow, fixed-route agent CLI with compact versioned JSON."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any
from uuid import UUID, uuid4

from clawback.config import (
    Settings,
    ensure_state_dirs,
    ensure_token_file,
    load_token_if_present,
)
from clawback.contracts import (
    CLAIMED_STATUSES,
    CLI_SCHEMA_VERSION,
    PROBE_REASON_CODES,
    RECONSTRUCTION_REASON_CODES,
    SCENARIOS,
    ApiError,
    CreateAttemptRequest,
    CreateChallengeRequest,
    CreateProbeRequest,
    CreateReconstructionRequest,
    CreateRunRequest,
    CustomFaultInput,
    FinishRunRequest,
    MappingEntry,
)

JsonDict = dict[str, Any]
REASON_CODES = ("newest_first", "previous_failed", "retry_infra_error", "operator_request")
REPEATABLE_FLAGS: dict[str, set[str]] = {"reconstruct": {"--map"}}
OPERATION_KEY_MAX_LENGTH = 128
OPERATION_KEY_PREFIX_MAX_LENGTH = 48
_OPERATION_KEY_PREFIX_RE = re.compile(r"^[A-Za-z0-9-]+$")

AGENT_COMMANDS: dict[str, dict[str, tuple[bool, bool]]] = {
    # command -> flag -> (required, takes_value)
    "inventory": {"--scenario": (False, True)},
    "start": {
        "--scenario": (False, True),
        "--challenge": (False, True),
        "--target-hours": (True, True),
        "--operation-key": (True, True),
    },
    "attempt": {
        "--run": (True, True),
        "--candidate": (True, True),
        "--reason-code": (True, True),
        "--operation-key": (True, True),
    },
    "probe": {
        "--run": (True, True),
        "--base": (True, True),
        "--donor": (True, True),
        "--invoice": (True, True),
        "--reason-code": (True, True),
        "--operation-key": (True, True),
    },
    "reconstruct": {
        "--run": (True, True),
        "--base": (True, True),
        "--map": (True, True),
        "--reason-code": (True, True),
        "--operation-key": (True, True),
    },
    "inspect": {"--run": (True, True)},
    "finish": {
        "--run": (True, True),
        "--operation-key": (True, True),
        "--claim": (False, True),
    },
    "report": {"--run": (True, True)},
}


class CliError(Exception):
    def __init__(self, code: str, message: str, *, exit_code: int = 1, status: int = 0):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.status = status


def _emit(payload: JsonDict) -> None:
    print(json.dumps(payload, separators=(",", ":"), ensure_ascii=True, default=str))


def _error_payload(command: str | None, code: str, message: str, status: int = 0) -> JsonDict:
    payload: JsonDict = {"schema_version": CLI_SCHEMA_VERSION, "ok": False}
    if command:
        payload["command"] = command
    payload["error"] = {"code": code, "message": message}
    if status:
        payload["error"]["status"] = status
    return payload


def _parse_flags(command: str, args: list[str]) -> dict[str, str | bool]:
    spec = AGENT_COMMANDS[command]
    parsed: dict[str, str | bool] = {}
    index = 0
    while index < len(args):
        token = args[index]
        if not token.startswith("--"):
            raise CliError(
                "invalid_arguments", "Unexpected positional argument; only documented flags are accepted.", exit_code=2
            )
        flag = token.split("=", 1)[0]
        if flag not in spec:
            raise CliError("unsupported_argument", f"Flag {flag} is not supported for {command}.", exit_code=2)
        name = flag[2:].replace("-", "_")
        required, takes_value = spec[flag]
        if takes_value:
            if "=" in token:
                value = token.split("=", 1)[1]
            else:
                index += 1
                if index >= len(args):
                    raise CliError("invalid_arguments", f"Flag {flag} requires a value.", exit_code=2)
                value = args[index]
            if value == "" or value.startswith("--"):
                raise CliError("invalid_arguments", f"Flag {flag} requires a value.", exit_code=2)
            if name in parsed:
                if flag in REPEATABLE_FLAGS.get(command, set()):
                    parsed[name] = f"{parsed[name]},{value}"
                else:
                    raise CliError("invalid_arguments", f"Flag {flag} was repeated.", exit_code=2)
            else:
                parsed[name] = value
        else:
            parsed[name] = True
        index += 1
    for flag, (required, _) in spec.items():
        if required and flag[2:].replace("-", "_") not in parsed:
            raise CliError("invalid_arguments", f"Missing required flag {flag}.", exit_code=2)
    return parsed


def _uuid_arg(value: str, name: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, AttributeError) as exc:
        raise CliError("invalid_arguments", f"{name} must be a UUID.", exit_code=2) from exc


def _api_base_url(settings: Settings) -> str:
    raw = os.environ.get("CLAWBACK_API_URL", f"http://{settings.host}:{settings.port}")
    parsed = urllib.parse.urlsplit(raw)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in ("127.0.0.1", "localhost")
        or parsed.path not in ("", "/")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise CliError("invalid_configuration", "CLAWBACK_API_URL must be a plain loopback HTTP origin.")
    return raw.rstrip("/")


def _api_request(
    settings: Settings,
    method: str,
    path: str,
    *,
    body: JsonDict | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> tuple[int, JsonDict]:
    if not path.startswith("/api/") or ".." in path or "//" in path:
        raise CliError("invalid_request", "Agent CLI only calls fixed local API routes.")
    base = _api_base_url(settings)
    url = base + path
    headers = {"Accept": "application/json"}
    if token:
        headers["X-Clawback-Token"] = token
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            raw = exc.read()
        except Exception:
            raw = b""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CliError("controller_unreachable", "Local ClawBack controller is unreachable.") from exc
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CliError(
            "invalid_controller_response", "Controller returned an unreadable response.", status=status
        ) from exc
    if not isinstance(parsed, dict):
        raise CliError("invalid_controller_response", "Controller returned an unexpected response.", status=status)
    return status, parsed


def _mutation_token(settings: Settings) -> str:
    token = load_token_if_present(settings.token_file)
    if not token:
        raise CliError("token_unavailable", f"Agent token file is missing at {settings.token_file}.")
    return token


def _check_api_error(status: int, payload: JsonDict) -> None:
    if status < 200 or status >= 300:
        error_obj = payload.get("error")
        error: JsonDict = error_obj if isinstance(error_obj, dict) else {}
        code = str(error.get("code", "api_error"))
        message = str(error.get("message", "Controller rejected the request."))
        raise CliError(code, message, status=status)


def _agent_inventory(settings: Settings, flags: dict[str, str | bool]) -> JsonDict:
    scenario = str(flags.get("scenario", "standard"))
    if scenario not in SCENARIOS:
        raise CliError("invalid_arguments", "Scenario must be standard, clean or exhausted.", exit_code=2)
    status, payload = _api_request(settings, "GET", f"/api/snapshots?scenario={urllib.parse.quote(scenario)}")
    _check_api_error(status, payload)
    return {
        "schema_version": CLI_SCHEMA_VERSION,
        "ok": True,
        "command": "inventory",
        "scenario": payload.get("scenario"),
        "synthetic": True,
        "fixture_clock": payload.get("fixture_clock"),
        "reference_time": payload.get("reference_time"),
        "snapshots": payload.get("snapshots", []),
    }


def _agent_start(settings: Settings, flags: dict[str, str | bool]) -> JsonDict:
    scenario_raw = flags.get("scenario")
    challenge_raw = flags.get("challenge")
    if (scenario_raw is None) == (challenge_raw is None):
        raise CliError(
            "invalid_arguments",
            "Provide exactly one of --scenario or --challenge when starting a drill.",
            exit_code=2,
        )
    try:
        target_hours = int(str(flags["target_hours"]))
    except ValueError as exc:
        raise CliError("invalid_arguments", "target-hours must be an integer.", exit_code=2) from exc
    try:
        if challenge_raw is not None:
            challenge_id = UUID(_uuid_arg(str(challenge_raw), "--challenge"))
            request_model = CreateRunRequest(
                challenge_id=challenge_id,
                target_hours=target_hours,
                operation_key=str(flags["operation_key"]),
            )
        else:
            scenario = str(scenario_raw)
            if scenario not in SCENARIOS:
                raise CliError(
                    "invalid_arguments", "Scenario must be standard, clean or exhausted.", exit_code=2
                )
            request_model = CreateRunRequest(
                scenario=scenario,  # type: ignore[arg-type]
                target_hours=target_hours,
                operation_key=str(flags["operation_key"]),
            )
    except CliError:
        raise
    except Exception as exc:
        raise CliError(
            "invalid_arguments",
            "Invalid start arguments; check scenario/challenge, target-hours and operation-key.",
            exit_code=2,
        ) from exc
    body = request_model.model_dump(mode="json", exclude_none=True)
    token = _mutation_token(settings)
    status, payload = _api_request(settings, "POST", "/api/runs", body=body, token=token)
    _check_api_error(status, payload)
    result: JsonDict = {
        "schema_version": CLI_SCHEMA_VERSION,
        "ok": True,
        "command": "start",
        "run": payload.get("run"),
        "inventory": payload.get("inventory", []),
        "next": payload.get("next"),
        "verdict": payload.get("verdict"),
    }
    if payload.get("challenge") is not None:
        result["challenge"] = payload.get("challenge")
        result["available_actions"] = payload.get("available_actions")
    return result


def _compact_attempt(attempt: JsonDict, detail: JsonDict) -> JsonDict:
    snapshot = next(
        (s for s in detail.get("inventory", []) if str(s.get("id")) == str(attempt.get("snapshot_id"))), None
    )
    return {
        "attempt_id": attempt.get("id"),
        "run_id": attempt.get("run_id"),
        "sequence": attempt.get("sequence"),
        "snapshot_id": attempt.get("snapshot_id"),
        "snapshot_label": snapshot.get("label") if snapshot else None,
        "retry": attempt.get("retry"),
        "kind": attempt.get("kind", "base"),
        "phase": attempt.get("phase"),
        "outcome": attempt.get("outcome"),
        "error_category": attempt.get("error_category"),
        "reason_code": attempt.get("reason_code"),
        "cleanup_status": attempt.get("cleanup_status"),
        "database_valid": attempt.get("database_valid"),
        "elapsed_ms": attempt.get("elapsed_ms"),
        "checks": attempt.get("checks", []),
    }


def _agent_attempt(settings: Settings, flags: dict[str, str | bool]) -> JsonDict:
    run_id = _uuid_arg(str(flags["run"]), "--run")
    candidate_id = _uuid_arg(str(flags["candidate"]), "--candidate")
    reason_code = str(flags["reason_code"])
    if reason_code not in REASON_CODES:
        raise CliError("invalid_arguments", "reason-code is not a bounded reason code.", exit_code=2)
    try:
        body = CreateAttemptRequest(
            candidate_id=UUID(candidate_id),
            operation_key=str(flags["operation_key"]),
            reason_code=reason_code,  # type: ignore[arg-type]
        ).model_dump(mode="json")
    except Exception as exc:
        raise CliError("invalid_arguments", "Invalid attempt arguments.", exit_code=2) from exc
    token = _mutation_token(settings)
    status, payload = _api_request(settings, "POST", f"/api/runs/{run_id}/attempts", body=body, token=token)
    _check_api_error(status, payload)
    attempt_id = str(payload.get("attempt_id", ""))
    if not attempt_id:
        raise CliError("invalid_controller_response", "Controller did not return an attempt ID.")
    deadline = time.monotonic() + settings.attempt_timeout_seconds + 45.0
    detail: JsonDict = {}
    attempt: JsonDict | None = None
    while time.monotonic() < deadline:
        poll_status, detail = _api_request(settings, "GET", f"/api/runs/{run_id}", timeout=15.0)
        _check_api_error(poll_status, detail)
        attempt = next((a for a in detail.get("attempts", []) if str(a.get("id")) == attempt_id), None)
        if attempt is not None and attempt.get("outcome") is not None and attempt.get("phase") == "done":
            break
        time.sleep(0.5)
    if attempt is None or attempt.get("outcome") is None:
        raise CliError("attempt_wait_timeout", "Attempt did not reach a terminal state before the local wait deadline.")
    result: JsonDict = {
        "schema_version": CLI_SCHEMA_VERSION,
        "ok": True,
        "command": "attempt",
        "attempt": _compact_attempt(attempt, detail),
        "run": detail.get("run"),
        "next": detail.get("next"),
        "proof": detail.get("proof"),
    }
    if detail.get("challenge") is not None:
        result["challenge"] = detail.get("challenge")
        result["available_actions"] = detail.get("available_actions")
    return result


def _agent_probe(settings: Settings, flags: dict[str, str | bool]) -> JsonDict:
    run_id = _uuid_arg(str(flags["run"]), "--run")
    base_id = _uuid_arg(str(flags["base"]), "--base")
    donor_id = _uuid_arg(str(flags["donor"]), "--donor")
    invoice_id = _uuid_arg(str(flags["invoice"]), "--invoice")
    reason_code = str(flags["reason_code"])
    if reason_code not in PROBE_REASON_CODES:
        raise CliError("invalid_arguments", "reason-code is not a bounded probe reason code.", exit_code=2)
    try:
        body = CreateProbeRequest(
            base_snapshot_id=UUID(base_id),
            donor_snapshot_id=UUID(donor_id),
            invoice_id=UUID(invoice_id),
            reason_code=reason_code,  # type: ignore[arg-type]
            operation_key=str(flags["operation_key"]),
        ).model_dump(mode="json")
    except Exception as exc:
        raise CliError("invalid_arguments", "Invalid probe arguments.", exit_code=2) from exc
    token = _mutation_token(settings)
    status, payload = _api_request(
        settings,
        "POST",
        f"/api/runs/{run_id}/probes",
        body=body,
        token=token,
        timeout=settings.probe_timeout_seconds + 10.0,
    )
    _check_api_error(status, payload)
    return {
        "schema_version": CLI_SCHEMA_VERSION,
        "ok": True,
        "command": "probe",
        "run_id": payload.get("run_id"),
        "probe": payload.get("probe"),
        "remaining_probes": payload.get("remaining_probes"),
    }


def _agent_reconstruct(settings: Settings, flags: dict[str, str | bool]) -> JsonDict:
    run_id = _uuid_arg(str(flags["run"]), "--run")
    base_id = _uuid_arg(str(flags["base"]), "--base")
    reason_code = str(flags["reason_code"])
    if reason_code not in RECONSTRUCTION_REASON_CODES:
        raise CliError("invalid_arguments", "reason-code is not a bounded reconstruction reason code.", exit_code=2)
    raw_maps = str(flags["map"]).split(",")
    mapping: list[MappingEntry] = []
    for raw_entry in raw_maps:
        if "=" not in raw_entry:
            raise CliError("invalid_arguments", "Each --map value must be INVOICE_ID=DONOR_SNAPSHOT_ID.", exit_code=2)
        invoice_part, donor_part = raw_entry.split("=", 1)
        invoice_s = _uuid_arg(invoice_part, "--map invoice")
        donor_s = _uuid_arg(donor_part, "--map donor")
        mapping.append(MappingEntry(invoice_id=UUID(invoice_s), donor_snapshot_id=UUID(donor_s)))
    try:
        body = CreateReconstructionRequest(
            base_snapshot_id=UUID(base_id),
            mapping=mapping,
            reason_code=reason_code,  # type: ignore[arg-type]
            operation_key=str(flags["operation_key"]),
        ).model_dump(mode="json")
    except Exception as exc:
        raise CliError("invalid_arguments", "Invalid reconstruction arguments.", exit_code=2) from exc
    token = _mutation_token(settings)
    status, payload = _api_request(
        settings, "POST", f"/api/runs/{run_id}/reconstructions", body=body, token=token
    )
    _check_api_error(status, payload)
    attempt_id = str(payload.get("attempt_id", ""))
    if not attempt_id:
        raise CliError("invalid_controller_response", "Controller did not return a reconstruction attempt ID.")
    deadline = time.monotonic() + settings.reconstruction_timeout_seconds + 45.0
    detail: JsonDict = {}
    attempt: JsonDict | None = None
    while time.monotonic() < deadline:
        poll_status, detail = _api_request(settings, "GET", f"/api/runs/{run_id}", timeout=15.0)
        _check_api_error(poll_status, detail)
        attempt = next((a for a in detail.get("attempts", []) if str(a.get("id")) == attempt_id), None)
        if attempt is not None and attempt.get("outcome") is not None and attempt.get("phase") == "done":
            break
        time.sleep(0.5)
    if attempt is None or attempt.get("outcome") is None:
        raise CliError(
            "reconstruction_wait_timeout",
            "Reconstruction did not reach a terminal state before the local wait deadline.",
        )
    reconstruction = next(
        (r for r in detail.get("reconstructions", []) if str(r.get("attempt_id")) == attempt_id), None
    )
    return {
        "schema_version": CLI_SCHEMA_VERSION,
        "ok": True,
        "command": "reconstruct",
        "attempt": _compact_attempt(attempt, detail),
        "reconstruction": reconstruction,
        "run": detail.get("run"),
        "challenge": detail.get("challenge"),
        "next": detail.get("next"),
        "available_actions": detail.get("available_actions"),
        "proof": detail.get("proof"),
    }


def _compact_reveal(reveal: Any) -> Any:
    if not isinstance(reveal, dict):
        return reveal
    compact = {key: value for key, value in reveal.items() if key != "inventory"}
    comparison = reveal.get("comparison")
    if isinstance(comparison, list):
        items: list[Any] = []
        for item in comparison:
            if not isinstance(item, dict):
                items.append(item)
                continue
            raw_injected = item.get("injected_fault")
            raw_observed = item.get("observed")
            injected = raw_injected if isinstance(raw_injected, dict) else {}
            observed = raw_observed if isinstance(raw_observed, dict) else {}
            items.append(
                {
                    "filename": injected.get("filename"),
                    "day_index": injected.get("day_index"),
                    "fault_type": injected.get("fault_type"),
                    "detected": observed.get("detected"),
                    "repaired": observed.get("repaired"),
                    "outcome": observed.get("outcome"),
                    "error_category": observed.get("error_category"),
                }
            )
        compact["comparison"] = items
    return compact


def _compact_challenge(challenge: Any) -> Any:
    if not isinstance(challenge, dict) or "reveal" not in challenge:
        return challenge
    compact = dict(challenge)
    compact["reveal"] = _compact_reveal(challenge.get("reveal"))
    return compact


def _agent_inspect(settings: Settings, flags: dict[str, str | bool]) -> JsonDict:
    run_id = _uuid_arg(str(flags["run"]), "--run")
    status, detail = _api_request(settings, "GET", f"/api/runs/{run_id}")
    _check_api_error(status, detail)
    attempts_compact: list[JsonDict] = []
    for attempt in detail.get("attempts", []):
        checks = attempt.get("checks", [])
        failing = [c for c in checks if c.get("outcome") != "pass"]
        attempts_compact.append(
            {
                "attempt_id": attempt.get("id"),
                "snapshot_id": attempt.get("snapshot_id"),
                "sequence": attempt.get("sequence"),
                "retry": attempt.get("retry"),
                "kind": attempt.get("kind", "base"),
                "phase": attempt.get("phase"),
                "outcome": attempt.get("outcome"),
                "error_category": attempt.get("error_category"),
                "reason_code": attempt.get("reason_code"),
                "cleanup_status": attempt.get("cleanup_status"),
                "database_valid": attempt.get("database_valid"),
                "elapsed_ms": attempt.get("elapsed_ms"),
                "checks_total": len(checks),
                "checks_failed": sum(1 for c in checks if c.get("outcome") == "fail"),
                "non_passing_checks": failing,
            }
        )
    result: JsonDict = {
        "schema_version": CLI_SCHEMA_VERSION,
        "ok": True,
        "command": "inspect",
        "run": detail.get("run"),
        "verdict": detail.get("verdict"),
        "inventory": detail.get("inventory", []),
        "attempts": attempts_compact,
        "next": detail.get("next"),
        "proof": detail.get("proof"),
        "cleanup_blocked": detail.get("cleanup_blocked"),
    }
    if detail.get("challenge") is not None:
        result["challenge"] = _compact_challenge(detail.get("challenge"))
        result["probes"] = detail.get("probes", [])
        result["reconstructions"] = detail.get("reconstructions", [])
        result["actions"] = detail.get("actions", [])
        result["available_actions"] = detail.get("available_actions")
    return result


def _agent_finish(settings: Settings, flags: dict[str, str | bool]) -> JsonDict:
    run_id = _uuid_arg(str(flags["run"]), "--run")
    claim_raw = flags.get("claim")
    claim = str(claim_raw) if claim_raw is not None else None
    if claim is not None and claim not in CLAIMED_STATUSES:
        raise CliError(
            "invalid_arguments", "claim must be verified, exhausted, inconclusive or incomplete.", exit_code=2
        )
    try:
        body = FinishRunRequest(
            operation_key=str(flags["operation_key"]),
            claimed_status=claim,  # type: ignore[arg-type]
        ).model_dump()
    except Exception as exc:
        raise CliError("invalid_arguments", "Invalid finish arguments.", exit_code=2) from exc
    token = _mutation_token(settings)
    status, payload = _api_request(settings, "POST", f"/api/runs/{run_id}/finish", body=body, token=token)
    _check_api_error(status, payload)
    result: JsonDict = {
        "schema_version": CLI_SCHEMA_VERSION,
        "ok": True,
        "command": "finish",
        "run_id": payload.get("run_id"),
        "status": payload.get("status"),
        "verdict": payload.get("verdict"),
    }
    if payload.get("challenge") is not None:
        result["challenge"] = _compact_challenge(payload.get("challenge"))
    return result


def _agent_report(settings: Settings, flags: dict[str, str | bool]) -> JsonDict:
    run_id = _uuid_arg(str(flags["run"]), "--run")
    status, payload = _api_request(settings, "GET", f"/api/runs/{run_id}/report")
    _check_api_error(status, payload)
    payload = dict(payload)
    payload["schema_version"] = CLI_SCHEMA_VERSION
    payload["ok"] = True
    payload["command"] = "report"
    return payload


def _operation_key_prefix() -> str | None:
    raw = os.environ.get("CLAWBACK_OPERATION_KEY_PREFIX")
    if raw is None or raw == "":
        return None
    if len(raw) > OPERATION_KEY_PREFIX_MAX_LENGTH or not _OPERATION_KEY_PREFIX_RE.fullmatch(raw):
        raise CliError(
            "invalid_configuration",
            "CLAWBACK_OPERATION_KEY_PREFIX must be 1-48 characters using only letters, digits and hyphens.",
            exit_code=2,
        )
    return raw


def _apply_operation_key_prefix(flags: dict[str, str | bool]) -> None:
    prefix = _operation_key_prefix()
    if prefix is None or not isinstance(flags.get("operation_key"), str):
        return
    prefixed = prefix + str(flags["operation_key"])
    if len(prefixed) > OPERATION_KEY_MAX_LENGTH:
        raise CliError(
            "invalid_arguments",
            "Operation key with prefix exceeds the maximum length of 128 characters.",
            exit_code=2,
        )
    flags["operation_key"] = prefixed


def agent_main(args: list[str]) -> int:
    command = args[0] if args else None
    if command is None or command not in AGENT_COMMANDS:
        _emit(
            _error_payload(
                command if isinstance(command, str) else None,
                "unsupported_command",
                "Agent CLI supports only inventory, start, attempt, probe, reconstruct, inspect, finish and report.",
            )
        )
        return 2
    try:
        settings = Settings.from_env()
        flags = _parse_flags(command, args[1:])
        _apply_operation_key_prefix(flags)
        handlers = {
            "inventory": _agent_inventory,
            "start": _agent_start,
            "attempt": _agent_attempt,
            "probe": _agent_probe,
            "reconstruct": _agent_reconstruct,
            "inspect": _agent_inspect,
            "finish": _agent_finish,
            "report": _agent_report,
        }
        payload = handlers[command](settings, flags)
        _emit(payload)
        return 0
    except CliError as exc:
        _emit(_error_payload(command, exc.code, exc.message, exc.status))
        return exc.exit_code
    except Exception as exc:
        _emit(_error_payload(command, "cli_error", f"Agent CLI failed: {type(exc).__name__}"))
        return 1


# ---------------------------------------------------------------- operator commands


def _operator_flags(args: list[str], spec: dict[str, tuple[bool, bool]]) -> dict[str, str | bool]:
    parsed: dict[str, str | bool] = {}
    index = 0
    while index < len(args):
        token = args[index]
        if not token.startswith("--"):
            raise CliError("invalid_arguments", "Unexpected positional argument.", exit_code=2)
        flag = token.split("=", 1)[0]
        if flag not in spec:
            raise CliError("unsupported_argument", f"Unsupported flag {flag}.", exit_code=2)
        name = flag[2:].replace("-", "_")
        required, takes_value = spec[flag]
        if takes_value:
            if "=" in token:
                value = token.split("=", 1)[1]
            else:
                index += 1
                if index >= len(args):
                    raise CliError("invalid_arguments", f"Flag {flag} requires a value.", exit_code=2)
                value = args[index]
            parsed[name] = value
        else:
            parsed[name] = True
        index += 1
    for flag, (required, _) in spec.items():
        if required and flag[2:].replace("-", "_") not in parsed:
            raise CliError("invalid_arguments", f"Missing required flag {flag}.", exit_code=2)
    return parsed


def _parse_simple_flags(
    command: str, args: list[str], spec: dict[str, tuple[bool, bool]], repeatable: set[str]
) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    for flag, (_required, takes_value) in spec.items():
        if takes_value and flag in repeatable:
            parsed[flag[2:].replace("-", "_")] = []
    seen: set[str] = set()
    index = 0
    while index < len(args):
        token = args[index]
        if not token.startswith("--"):
            raise CliError(
                "invalid_arguments",
                "Unexpected positional argument; only documented flags are accepted.",
                exit_code=2,
            )
        flag = token.split("=", 1)[0]
        if flag not in spec:
            raise CliError("unsupported_argument", f"Flag {flag} is not supported for {command}.", exit_code=2)
        required, takes_value = spec[flag]
        name = flag[2:].replace("-", "_")
        if not takes_value:
            if name in seen:
                raise CliError("invalid_arguments", f"Flag {flag} was repeated.", exit_code=2)
            parsed[name] = True
            seen.add(name)
        else:
            if "=" in token:
                value = token.split("=", 1)[1]
            else:
                index += 1
                if index >= len(args):
                    raise CliError("invalid_arguments", f"Flag {flag} requires a value.", exit_code=2)
                value = args[index]
            if value == "" or value.startswith("--"):
                raise CliError("invalid_arguments", f"Flag {flag} requires a value.", exit_code=2)
            if flag in repeatable:
                parsed.setdefault(name, []).append(value)
            else:
                if name in seen:
                    raise CliError("invalid_arguments", f"Flag {flag} was repeated.", exit_code=2)
                parsed[name] = value
                seen.add(name)
        index += 1
    for flag, (required, _) in spec.items():
        name = flag[2:].replace("-", "_")
        if required and name not in parsed:
            raise CliError("invalid_arguments", f"Missing required flag {flag}.", exit_code=2)
    return parsed


def _challenge_main(args: list[str]) -> int:
    if not args or args[0] not in ("create", "show", "reveal"):
        raise CliError("unsupported_argument", "challenge supports create, show and reveal.", exit_code=2)
    action = args[0]
    rest = args[1:]
    settings = Settings.from_env()
    if action == "create":
        parsed = _parse_simple_flags(
            "challenge create",
            rest,
            {"--seed": (False, True), "--fault": (False, True), "--operation-key": (False, True)},
            {"--fault"},
        )
        seed_raw = parsed.get("seed")
        fault_tokens = parsed.get("fault", [])
        if seed_raw is not None and fault_tokens:
            raise CliError("invalid_arguments", "Use either --seed or --fault, not both.", exit_code=2)
        fault_inputs: list[CustomFaultInput] | None = None
        if fault_tokens:
            fault_inputs = []
            for raw in fault_tokens:
                parts = str(raw).split(":")
                if len(parts) != 3:
                    raise CliError(
                        "invalid_arguments",
                        "Each --fault must be DAY:DOCUMENT:FAULT_TYPE (for example 0:INV-2026-0001:missing_document).",
                        exit_code=2,
                    )
                day_raw, document, fault_type = parts
                try:
                    day_index = int(day_raw)
                    fault_inputs.append(
                        CustomFaultInput(day_index=day_index, document=document, fault_type=fault_type)  # type: ignore[arg-type]
                    )
                except Exception as exc:
                    raise CliError("invalid_arguments", "Invalid custom fault arguments.", exit_code=2) from exc
        operation_key = str(parsed.get("operation_key") or f"operator-challenge-{uuid4().hex}")
        mode = "custom" if fault_inputs is not None else "random"
        try:
            request = CreateChallengeRequest(
                mode=mode,  # type: ignore[arg-type]
                seed=str(seed_raw) if seed_raw is not None else None,
                faults=fault_inputs,
                operation_key=operation_key,
            ).model_dump(mode="json", exclude_none=True)
        except Exception as exc:
            raise CliError("invalid_arguments", "Invalid challenge arguments.", exit_code=2) from exc
        token = _mutation_token(settings)
        status, payload = _api_request(settings, "POST", "/api/challenges", body=request, token=token)
        _check_api_error(status, payload)
        _emit(
            {
                "schema_version": CLI_SCHEMA_VERSION,
                "ok": True,
                "command": "challenge",
                "action": "create",
                "challenge": payload.get("challenge"),
            }
        )
        return 0
    parsed = _parse_simple_flags("challenge", rest, {"--id": (True, True)}, set())
    challenge_id = _uuid_arg(str(parsed["id"]), "--id")
    status, payload = _api_request(settings, "GET", f"/api/challenges/{challenge_id}")
    _check_api_error(status, payload)
    challenge = payload.get("challenge") if isinstance(payload, dict) else None
    if action == "reveal" and (not isinstance(challenge, dict) or challenge.get("status") != "revealed"):
        raise CliError(
            "challenge_not_revealed",
            "Sealed seed, salt and fault plan are revealed only after a terminal verdict.",
            status=409,
        )
    _emit(
        {
            "schema_version": CLI_SCHEMA_VERSION,
            "ok": True,
            "command": "challenge",
            "action": action,
            "challenge": challenge,
        }
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        _emit(_error_payload(None, "unsupported_command", "Expected a ClawBack command."))
        return 2
    command = args[0]
    rest = args[1:]
    if command == "agent":
        return agent_main(rest)
    try:
        if command == "challenge":
            return _challenge_main(rest)
        if command == "serve":
            if rest:
                raise CliError("invalid_arguments", "serve takes no arguments.", exit_code=2)
            import uvicorn

            from clawback.api import create_app

            settings = Settings.from_env()
            ensure_state_dirs(settings)
            ensure_token_file(settings.token_file)
            app = create_app(settings)
            uvicorn.run(
                app,
                host=settings.host,
                port=settings.port,
                access_log=False,
                log_level="warning",
                proxy_headers=False,
                server_header=False,
            )
            return 0
        if command == "migrate":
            if rest:
                raise CliError("invalid_arguments", "migrate takes no arguments.", exit_code=2)
            from clawback.store import Database

            settings = Settings.from_env()
            ensure_state_dirs(settings)
            Database(settings.database_url).migrate()
            _emit({"schema_version": CLI_SCHEMA_VERSION, "ok": True, "command": "migrate", "migrated": True})
            return 0
        if command == "token":
            if rest:
                raise CliError("invalid_arguments", "token takes no arguments.", exit_code=2)
            settings = Settings.from_env()
            token_path = settings.token_file
            ensure_token_file(token_path)
            _emit(
                {
                    "schema_version": CLI_SCHEMA_VERSION,
                    "ok": True,
                    "command": "token",
                    "token_file": str(token_path),
                    "permissions": "600",
                    "note": "Token value is never printed; CLI and controller read this file.",
                }
            )
            return 0
        if command == "seed":
            flags = _operator_flags(rest, {"--scenario": (False, True), "--force": (False, False)})
            chosen = str(flags.get("scenario", "all"))
            scenarios = list(SCENARIOS) if chosen == "all" else [chosen]
            if any(s not in SCENARIOS for s in scenarios):
                raise CliError("invalid_arguments", "scenario must be standard, clean, exhausted or all.", exit_code=2)
            from clawback.fixtures import FixtureBuilder, FixtureSeedError
            from clawback.store import Database

            settings = Settings.from_env()
            ensure_state_dirs(settings)
            database = Database(settings.database_url)
            database.migrate()
            builder = FixtureBuilder(settings, database)
            try:
                results = builder.seed(scenarios, force=bool(flags.get("force", False)))
            except FixtureSeedError as exc:
                raise CliError("seed_failed", str(exc)) from exc
            _emit(
                {
                    "schema_version": CLI_SCHEMA_VERSION,
                    "ok": True,
                    "command": "seed",
                    "results": [r.as_dict() for r in results],
                }
            )
            return 0
        if command == "reconcile":
            if rest:
                raise CliError("invalid_arguments", "reconcile takes no arguments.", exit_code=2)
            from clawback.runs import RunService
            from clawback.store import Database

            settings = Settings.from_env()
            database = Database(settings.database_url)
            service = RunService(settings, database)
            result = service.reconcile_on_startup()
            expired = service.expire_old_artifacts()
            removed = service.cleanup_unused_artifacts()
            removed_copies = service.cleanup_challenge_orphans()
            payload: JsonDict = {
                "schema_version": CLI_SCHEMA_VERSION,
                "ok": True,
                "command": "reconcile",
                "reconciliation": result,
                "expired_run_ids": expired,
                "removed_unreferenced_artifacts": removed,
                "removed_challenge_copies": removed_copies,
            }
            _emit(payload)
            return 0
        if command == "clean-artifacts":
            if rest:
                raise CliError("invalid_arguments", "clean-artifacts takes no arguments.", exit_code=2)
            from clawback.runs import RunService
            from clawback.store import Database

            settings = Settings.from_env()
            database = Database(settings.database_url)
            service = RunService(settings, database)
            expired = service.expire_old_artifacts()
            removed = service.cleanup_unused_artifacts()
            removed_copies = service.cleanup_challenge_orphans()
            _emit(
                {
                    "schema_version": CLI_SCHEMA_VERSION,
                    "ok": True,
                    "command": "clean-artifacts",
                    "expired_run_ids": expired,
                    "removed_unreferenced_artifacts": removed,
                    "removed_challenge_copies": removed_copies,
                }
            )
            return 0
        raise CliError("unsupported_command", "Unknown ClawBack command.", exit_code=2)
    except CliError as exc:
        _emit(_error_payload(command, exc.code, exc.message, exc.status))
        return exc.exit_code
    except ApiError as exc:
        _emit(_error_payload(command, exc.code, exc.message, exc.status_code))
        return 1
    except Exception as exc:
        _emit(_error_payload(command, "operator_error", f"Command failed: {type(exc).__name__}"))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
