"""Pure integrity, document and application-probe checks against a trusted manifest."""

from __future__ import annotations

import base64
import binascii
import re
from pathlib import Path
from typing import Any

from clawback.store import canonical_json, sha256_bytes, sha256_file

JsonDict = dict[str, Any]

REQUIRED_TABLES = ("customers", "documents", "invoices")
SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.pdf$")

RECOMMENDED_ACTIONS: dict[str, str] = {
    "manifest_mismatch": (
        "Do not trust this snapshot's evidence. Re-run the backup job so a fresh manifest is written, "
        "then repeat the drill."
    ),
    "altered_dump": (
        "Re-run the backup job for this snapshot and verify the dump checksum; do not use this dump for restore."
    ),
    "missing_table": (
        "Back up all required invoicing tables (customers, invoices, documents); this dump is incomplete."
    ),
    "wrong_count": (
        "Investigate missing or extra invoice or customer rows in this dump, re-run the backup job, and exclude "
        "this snapshot from recovery."
    ),
    "wrong_total": (
        "Reconcile invoice totals in the source database and re-run the backup job; do not use this snapshot "
        "for recovery until totals match."
    ),
    "orphan_reference": (
        "Repair referential integrity in the source database before the next backup; do not use this snapshot "
        "for recovery."
    ),
    "document_mapping_mismatch": (
        "Reconcile invoice document references between the database and document storage, then re-run the backup."
    ),
    "missing_document": (
        "Recover the missing PDF from source document storage or a newer backup, then re-run the backup job and drill."
    ),
    "document_size_mismatch": (
        "Restore the original PDF from source document storage or an older verified snapshot; "
        "investigate partial copies."
    ),
    "document_digest_mismatch": (
        "Restore the original PDF from source storage or an older verified snapshot; investigate storage corruption "
        "or overwritten files."
    ),
    "application_probe_failed": (
        "Check that the invoice application can list invoices over HTTP; restore from an older snapshot and "
        "investigate the application deployment."
    ),
    "download_mismatch": (
        "Check the invoice download path and document storage mapping; restore from an older verified snapshot "
        "while investigating why the downloaded PDF differs."
    ),
    "missing_evidence": (
        "Required evidence was not collected. Treat the attempt as incomplete and re-run it in a fresh environment."
    ),
    "restore_failed": (
        "Treat this snapshot as unusable and re-run the backup job; investigate the pg_restore failure locally."
    ),
    "recovery_point_target": (
        "Restore a newer verified snapshot that meets the recovery point target, or formally accept the gap and "
        "recover missing invoices from source systems."
    ),
    "infra_unavailable": (
        "Check Docker Desktop and local resources, then retry once in a fresh environment; an unreachable Docker "
        "daemon is not evidence that a backup is broken."
    ),
    "attempt_timeout": (
        "Check Docker Desktop responsiveness and retry once; a timeout is an infrastructure issue, not proof the "
        "backup is bad."
    ),
    "probe_transport": (
        "Check the recovery network and container runtime, then retry once; the application probe could not run."
    ),
    "cleanup_failed": (
        "Do not start another attempt until leftover project-labelled recovery resources are cleaned up."
    ),
    "proof_capture_failed": (
        "Check local disk space and artifact directory permissions, then re-run the drill; no proof artifact means "
        "the attempt cannot be verified."
    ),
    "interrupted": (
        "The controller stopped during this attempt. Reconcile cleanup and start a new drill; do not treat the "
        "interruption as a broken backup."
    ),
}


def recommended_action(category: str | None) -> str:
    if not category:
        return "Review the failing check and re-run the drill after correcting the cause."
    return RECOMMENDED_ACTIONS.get(
        category, "Review the failing check and re-run the drill after correcting the cause."
    )


def make_check(
    name: str,
    phase: str,
    expected: str,
    observed: str,
    *,
    passed: bool | None = None,
    skipped: bool = False,
    error_category: str | None = None,
    finding: str | None = None,
) -> JsonDict:
    if skipped:
        return {
            "name": name,
            "phase": phase,
            "expected": expected,
            "observed": observed,
            "outcome": "skipped",
            "finding": None,
            "recommended_action": None,
            "error_category": None,
        }
    ok = bool(passed)
    category = None if ok else (error_category or "missing_evidence")
    return {
        "name": name,
        "phase": phase,
        "expected": expected,
        "observed": observed,
        "outcome": "pass" if ok else "fail",
        "finding": None if ok else (finding or f"{name} failed: expected {expected}, observed {observed}."),
        "recommended_action": None if ok else recommended_action(category),
        "error_category": category,
    }


def manifest_integrity_checks(manifest_bytes: bytes | None, expected_digest: str) -> list[JsonDict]:
    if manifest_bytes is None:
        return [
            make_check(
                "manifest_digest",
                "preflight",
                f"sha256:{expected_digest}",
                "manifest missing",
                passed=False,
                error_category="manifest_mismatch",
                finding="Trusted reference manifest is missing; this snapshot cannot be evaluated.",
            )
        ]
    observed = sha256_bytes(manifest_bytes)
    return [
        make_check(
            "manifest_digest",
            "preflight",
            f"sha256:{expected_digest}",
            f"sha256:{observed}",
            passed=observed == expected_digest,
            error_category="manifest_mismatch",
            finding="Trusted reference manifest digest does not match the frozen inventory.",
        )
    ]


def verify_dump_file(dump_path: Path, expected_bytes: Any, expected_sha256: Any) -> list[JsonDict]:
    if not isinstance(expected_bytes, int) or not isinstance(expected_sha256, str) or expected_bytes <= 0:
        return [
            make_check(
                "evidence_present",
                "preflight",
                "dump size and sha256 from trusted manifest",
                "manifest evidence missing",
                passed=False,
                error_category="missing_evidence",
            )
        ]
    if not dump_path.is_file():
        return [
            make_check(
                "dump_sha256",
                "preflight",
                f"{expected_bytes} bytes sha256:{expected_sha256}",
                "dump file missing",
                passed=False,
                error_category="altered_dump",
                finding="Dump file is missing from fixture storage.",
            )
        ]
    actual_bytes = dump_path.stat().st_size
    actual_sha = sha256_file(dump_path)
    checks = [
        make_check(
            "dump_sha256",
            "preflight",
            f"{expected_bytes} bytes sha256:{expected_sha256}",
            f"{actual_bytes} bytes sha256:{actual_sha}",
            passed=actual_bytes == expected_bytes and actual_sha == expected_sha256,
            error_category="altered_dump",
            finding="Database dump checksum or size differs from the trusted manifest; refusing to restore it.",
        )
    ]
    return checks


def digest_totals(items: list[tuple[str, int]]) -> str:
    return sha256_bytes(canonical_json([[str(i), int(c)] for i, c in sorted(items)]))


def digest_documents(items: list[tuple[str, str]]) -> str:
    return sha256_bytes(canonical_json([[str(i), str(f)] for i, f in sorted(items)]))


_DB_KEYS = (
    "tables",
    "customer_count",
    "invoice_count",
    "total_cents",
    "invoices",
    "foreign_key_violations",
    "documents",
)


def check_database(manifest: JsonDict, observation: JsonDict | None) -> list[JsonDict]:
    if observation is None or not isinstance(observation.get("tables"), list):
        return [
            make_check(
                "evidence_present",
                "integrity",
                "restored database observations",
                "required observation fields missing",
                passed=False,
                error_category="missing_evidence",
            )
        ]
    try:
        tables = sorted(str(t) for t in observation["tables"])
        required = list(REQUIRED_TABLES)
        missing_tables = [t for t in required if t not in tables]
        checks: list[JsonDict] = [
            make_check(
                "required_tables",
                "integrity",
                ", ".join(sorted(required)),
                ", ".join(tables) if tables else "none",
                passed=not missing_tables,
                error_category="missing_table",
                finding=(
                    "Restored database is missing required table(s): " + ", ".join(missing_tables) + "."
                    if missing_tables
                    else None
                ),
            )
        ]
        if missing_tables:
            for name in (
                "customer_count",
                "invoice_count",
                "total_cents",
                "invoice_totals_digest",
                "foreign_keys",
                "document_mapping",
            ):
                checks.append(
                    make_check(
                        name,
                        "integrity",
                        "evaluated only when required tables exist",
                        "skipped: required table missing",
                        skipped=True,
                    )
                )
            return checks
        if any(key not in observation for key in _DB_KEYS):
            return [
                make_check(
                    "evidence_present",
                    "integrity",
                    "restored database observations",
                    "required observation fields missing",
                    passed=False,
                    error_category="missing_evidence",
                )
            ]

        exp_customers = int(manifest["customer_count"])
        obs_customers = int(observation["customer_count"])
        checks.append(
            make_check(
                "customer_count",
                "integrity",
                f"{exp_customers} customers",
                f"{obs_customers} customers",
                passed=obs_customers > 0 and obs_customers == exp_customers,
                error_category="wrong_count",
                finding="Restored customer count does not match the trusted manifest or is zero.",
            )
        )
        exp_invoices = int(manifest["invoice_count"])
        obs_invoices = int(observation["invoice_count"])
        checks.append(
            make_check(
                "invoice_count",
                "integrity",
                f"{exp_invoices} invoices",
                f"{obs_invoices} invoices",
                passed=obs_invoices > 0 and obs_invoices == exp_invoices,
                error_category="wrong_count",
                finding="Restored invoice count does not match the trusted manifest or is zero.",
            )
        )
        exp_total = int(manifest["total_cents"])
        obs_total = int(observation["total_cents"])
        checks.append(
            make_check(
                "total_cents",
                "integrity",
                f"{exp_total} cents",
                f"{obs_total} cents",
                passed=obs_total == exp_total,
                error_category="wrong_total",
                finding="Restored invoice totals do not equal the trusted integer-cent total.",
            )
        )
        exp_totals_digest = digest_totals([(str(i["invoice_id"]), int(i["total_cents"])) for i in manifest["invoices"]])
        obs_invoices_list = observation["invoices"]
        obs_totals_digest = digest_totals([(str(i["invoice_id"]), int(i["total_cents"])) for i in obs_invoices_list])
        checks.append(
            make_check(
                "invoice_totals_digest",
                "integrity",
                f"sha256:{exp_totals_digest}",
                f"sha256:{obs_totals_digest}",
                passed=exp_totals_digest == obs_totals_digest,
                error_category="wrong_total",
                finding="One or more restored invoice totals differ from the trusted manifest.",
            )
        )
        violations = observation["foreign_key_violations"]
        violation_count = len(violations) if isinstance(violations, list) else int(violations)
        checks.append(
            make_check(
                "foreign_keys",
                "integrity",
                "0 referential integrity violations",
                f"{violation_count} referential integrity violations",
                passed=violation_count == 0,
                error_category="orphan_reference",
                finding="Restored database contains invoices or documents with orphaned references.",
            )
        )
        exp_docs_digest = digest_documents([(str(d["invoice_id"]), str(d["filename"])) for d in manifest["documents"]])
        obs_docs_digest = digest_documents(
            [(str(d["invoice_id"]), str(d["filename"])) for d in observation["documents"]]
        )
        checks.append(
            make_check(
                "document_mapping",
                "integrity",
                f"sha256:{exp_docs_digest} over {len(manifest['documents'])} document references",
                f"sha256:{obs_docs_digest} over {len(observation['documents'])} document references",
                passed=exp_docs_digest == obs_docs_digest,
                error_category="document_mapping_mismatch",
                finding="Restored document references do not match the trusted invoice-to-file mapping.",
            )
        )
        return checks
    except (KeyError, TypeError, ValueError):
        return [
            make_check(
                "evidence_present",
                "integrity",
                "well-formed restored database observations",
                "observation evidence malformed",
                passed=False,
                error_category="missing_evidence",
            )
        ]


def observe_documents(manifest: JsonDict, documents_dir: Path) -> dict[str, JsonDict]:
    observations: dict[str, JsonDict] = {}
    docs = manifest.get("documents", [])
    for doc in docs:
        filename = str(doc.get("filename", ""))
        if not SAFE_FILENAME.match(filename):
            observations[filename] = {"exists": False, "size": None, "sha256": None}
            continue
        path = documents_dir / filename
        resolved = path.resolve()
        if not resolved.is_relative_to(documents_dir.resolve()) or not resolved.is_file():
            observations[filename] = {"exists": False, "size": None, "sha256": None}
            continue
        observations[filename] = {
            "exists": True,
            "size": resolved.stat().st_size,
            "sha256": sha256_file(resolved),
        }
    return observations


def check_documents(manifest: JsonDict, observations: dict[str, JsonDict] | None) -> list[JsonDict]:
    docs = manifest.get("documents")
    if not isinstance(docs, list) or not docs or observations is None:
        return [
            make_check(
                "evidence_present",
                "integrity",
                "manifest document list and document observations",
                "document evidence missing",
                passed=False,
                error_category="missing_evidence",
            )
        ]
    checks: list[JsonDict] = []
    for doc in docs:
        filename = str(doc.get("filename", ""))
        expected_size = doc.get("size")
        expected_sha = doc.get("sha256")
        if not SAFE_FILENAME.match(filename) or not isinstance(expected_size, int) or not isinstance(expected_sha, str):
            checks.append(
                make_check(
                    "evidence_present",
                    "integrity",
                    "valid manifest document entry",
                    "manifest document entry missing or unsafe",
                    passed=False,
                    error_category="missing_evidence",
                )
            )
            continue
        observation = observations.get(filename)
        if observation is None or "exists" not in observation:
            checks.append(
                make_check(
                    f"document_presence:{filename}",
                    "integrity",
                    "file present",
                    "no evidence collected",
                    passed=False,
                    error_category="missing_evidence",
                )
            )
            continue
        exists = bool(observation["exists"])
        checks.append(
            make_check(
                f"document_presence:{filename}",
                "integrity",
                f"{filename} present",
                f"{filename} present" if exists else f"{filename} missing",
                passed=exists,
                error_category="missing_document",
                finding=f"Expected invoice document {filename} is missing from the snapshot.",
            )
        )
        if not exists:
            checks.append(
                make_check(
                    f"document_size:{filename}",
                    "integrity",
                    f"{expected_size} bytes",
                    "not checked (file missing)",
                    skipped=True,
                )
            )
            checks.append(
                make_check(
                    f"document_digest:{filename}",
                    "integrity",
                    f"sha256:{expected_sha}",
                    "not checked (file missing)",
                    skipped=True,
                )
            )
            continue
        actual_size = observation.get("size")
        actual_sha = observation.get("sha256")
        size_ok = isinstance(actual_size, int) and actual_size == expected_size
        checks.append(
            make_check(
                f"document_size:{filename}",
                "integrity",
                f"{expected_size} bytes",
                f"{actual_size} bytes",
                passed=size_ok,
                error_category="document_size_mismatch",
                finding=f"Invoice document {filename} has an unexpected byte length.",
            )
        )
        digest_ok = isinstance(actual_sha, str) and actual_sha == expected_sha
        checks.append(
            make_check(
                f"document_digest:{filename}",
                "integrity",
                f"sha256:{expected_sha}",
                f"sha256:{actual_sha}",
                passed=digest_ok,
                error_category="document_digest_mismatch",
                finding=f"Invoice document {filename} bytes do not match the trusted SHA-256 digest.",
            )
        )
    return checks


_PROBE_KEYS = (
    "health_status",
    "list_status",
    "list_invoice_ids",
    "download_status",
    "download_invoice_id",
    "download_size",
    "download_sha256",
    "download_bytes_b64",
)


def check_download(manifest: JsonDict, probe: JsonDict | None) -> tuple[list[JsonDict], bytes | None]:
    if probe is None or any(key not in probe for key in _PROBE_KEYS):
        return (
            [
                make_check(
                    "evidence_present",
                    "application",
                    "application HTTP probe observations",
                    "required probe fields missing",
                    passed=False,
                    error_category="missing_evidence",
                )
            ],
            None,
        )
    try:
        known_id = str(manifest["known_invoice_id"])
        known_doc = next(d for d in manifest["documents"] if str(d["invoice_id"]) == known_id)
        checks: list[JsonDict] = []

        health_status = probe["health_status"]
        checks.append(
            make_check(
                "app_health",
                "application",
                "HTTP 200",
                f"HTTP {health_status}",
                passed=health_status == 200,
                error_category="application_probe_failed",
                finding="Disposable invoice application health endpoint did not return HTTP 200.",
            )
        )

        expected_ids = sorted(str(i["invoice_id"]) for i in manifest["invoices"])
        observed_ids = probe["list_invoice_ids"]
        if not isinstance(observed_ids, list):
            observed_ids = []
        observed_ids_sorted = sorted(str(i) for i in observed_ids)
        expected_ids_digest = sha256_bytes(canonical_json(expected_ids))
        observed_ids_digest = sha256_bytes(canonical_json(observed_ids_sorted))
        list_status = probe["list_status"]
        listing_ok = (
            list_status == 200
            and observed_ids_digest == expected_ids_digest
            and len(observed_ids_sorted) == len(expected_ids)
        )
        checks.append(
            make_check(
                "invoice_listing",
                "application",
                f"HTTP 200, {len(expected_ids)} invoice IDs sha256:{expected_ids_digest}",
                f"HTTP {list_status}, {len(observed_ids_sorted)} invoice IDs sha256:{observed_ids_digest}",
                passed=listing_ok,
                error_category="application_probe_failed",
                finding="Restored application invoice listing did not match the trusted manifest.",
            )
        )

        probe_invoice = str(probe["download_invoice_id"])
        checks.append(
            make_check(
                "known_invoice",
                "application",
                f"request known invoice {known_id}",
                f"requested invoice {probe_invoice}",
                passed=probe_invoice == known_id,
                error_category="application_probe_failed",
                finding="Probe did not request the manifest's known invoice ID.",
            )
        )

        download_status = probe["download_status"]
        checks.append(
            make_check(
                "download_status",
                "application",
                "HTTP 200",
                f"HTTP {download_status}",
                passed=download_status == 200,
                error_category="application_probe_failed",
                finding="Invoice download endpoint did not return HTTP 200 for the known invoice.",
            )
        )

        pdf_bytes: bytes | None = None
        if download_status != 200:
            checks.append(
                make_check(
                    "download_integrity",
                    "application",
                    f"{known_doc['size']} bytes sha256:{known_doc['sha256']}",
                    f"not checked (HTTP {download_status})",
                    skipped=True,
                )
            )
            return checks, None

        try:
            decoded = base64.b64decode(str(probe["download_bytes_b64"]), validate=True)
        except (binascii.Error, ValueError):
            decoded = b""
        actual_size = len(decoded)
        actual_sha = sha256_bytes(decoded) if decoded else ""
        reported_ok = (
            probe["download_size"] == actual_size
            and probe["download_sha256"] == actual_sha
            and isinstance(probe["download_size"], int)
            and isinstance(probe["download_sha256"], str)
        )
        matches_manifest = actual_size == known_doc["size"] and actual_sha == known_doc["sha256"]
        integrity_ok = bool(decoded) and reported_ok and matches_manifest
        checks.append(
            make_check(
                "download_integrity",
                "application",
                f"{known_doc['size']} bytes sha256:{known_doc['sha256']}",
                f"{actual_size} bytes sha256:{actual_sha or 'unavailable'}",
                passed=integrity_ok,
                error_category="download_mismatch",
                finding="Downloaded invoice PDF bytes do not match the independent manifest.",
            )
        )
        if integrity_ok:
            pdf_bytes = decoded
        return checks, pdf_bytes
    except (KeyError, StopIteration, TypeError, ValueError):
        return (
            [
                make_check(
                    "evidence_present",
                    "application",
                    "well-formed application probe observations",
                    "probe evidence malformed",
                    passed=False,
                    error_category="missing_evidence",
                )
            ],
            None,
        )


def check_repaired_download(
    manifest: JsonDict, invoice_id: str, probe: JsonDict | None
) -> tuple[list[JsonDict], bytes | None]:
    """Verify actual application download of one repaired invoice against the target manifest."""
    if probe is None or any(key not in probe for key in _PROBE_KEYS):
        return (
            [
                make_check(
                    "repaired_download_status",
                    "application",
                    "HTTP 200 application probe for repaired invoice",
                    "repaired invoice probe evidence missing",
                    passed=False,
                    error_category="missing_evidence",
                )
            ],
            None,
        )
    try:
        doc = next(d for d in manifest["documents"] if str(d["invoice_id"]) == str(invoice_id))
        filename = str(doc["filename"])
        expected_size = int(doc["size"])
        expected_sha = str(doc["sha256"])
        status = probe["download_status"]
        requested = str(probe["download_invoice_id"])
        status_ok = status == 200 and requested == str(invoice_id)
        status_check = make_check(
            f"repaired_download_status:{filename}",
            "application",
            f"HTTP 200 download for repaired invoice {invoice_id}",
            f"HTTP {status} for requested invoice {requested}",
            passed=status_ok,
            error_category="application_probe_failed" if not status_ok else None,
            finding=f"Restored application did not serve a repaired download for {filename}.",
        )
        if status != 200:
            integrity_check = make_check(
                f"repaired_download_integrity:{filename}",
                "application",
                f"{expected_size} bytes sha256:{expected_sha}",
                f"not checked (HTTP {status})",
                skipped=True,
            )
            return [status_check, integrity_check], None
        try:
            decoded = base64.b64decode(str(probe["download_bytes_b64"]), validate=True)
        except (binascii.Error, ValueError):
            decoded = b""
        actual_size = len(decoded)
        actual_sha = sha256_bytes(decoded) if decoded else ""
        reported_ok = (
            isinstance(probe["download_size"], int)
            and probe["download_size"] == actual_size
            and isinstance(probe["download_sha256"], str)
            and probe["download_sha256"] == actual_sha
        )
        matches_manifest = actual_size == expected_size and actual_sha == expected_sha
        integrity_ok = bool(decoded) and reported_ok and matches_manifest and status_ok
        integrity_check = make_check(
            f"repaired_download_integrity:{filename}",
            "application",
            f"{expected_size} bytes sha256:{expected_sha}",
            f"{actual_size} bytes sha256:{actual_sha or 'unavailable'}",
            passed=integrity_ok,
            error_category="download_mismatch",
            finding=f"Repaired invoice download {filename} does not match the target manifest bytes.",
        )
        return [status_check, integrity_check], (decoded if integrity_ok else None)
    except (KeyError, StopIteration, TypeError, ValueError):
        return (
            [
                make_check(
                    "repaired_download_evidence",
                    "application",
                    "well-formed repaired invoice probe observations",
                    "probe evidence malformed",
                    passed=False,
                    error_category="missing_evidence",
                )
            ],
            None,
        )


def document_check_counts(manifest: JsonDict, checks: list[JsonDict]) -> JsonDict:
    """Count target documents verified by persisted presence/size/digest checks."""
    by_name = {str(c.get("name")): c for c in checks if isinstance(c, dict)}
    docs = manifest.get("documents", [])
    total = 0
    verified = 0
    for doc in docs if isinstance(docs, list) else []:
        if not isinstance(doc, dict):
            continue
        filename = str(doc.get("filename", ""))
        total += 1
        presence = by_name.get(f"document_presence:{filename}")
        size_check = by_name.get(f"document_size:{filename}")
        digest = by_name.get(f"document_digest:{filename}")
        if (
            presence is not None
            and presence.get("outcome") == "pass"
            and size_check is not None
            and size_check.get("outcome") == "pass"
            and digest is not None
            and digest.get("outcome") == "pass"
        ):
            verified += 1
    return {"total_documents": total, "verified_documents": verified, "failed_or_missing_documents": total - verified}


def primary_error_category(checks: list[JsonDict]) -> str | None:
    for check in checks:
        if check.get("outcome") == "fail":
            category = check.get("error_category")
            return str(category) if category else "missing_evidence"
    return None


def all_passed(checks: list[JsonDict]) -> bool:
    return bool(checks) and all(check.get("outcome") == "pass" for check in checks)


def infra_check(
    error_category: str,
    finding: str,
    observed: str,
    phase: str = "preflight",
) -> JsonDict:
    return make_check(
        "environment_prerequisites",
        phase,
        "recovery environment operates within limits",
        observed,
        passed=False,
        error_category=error_category,
        finding=finding,
    )
