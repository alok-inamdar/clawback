"""Donor probing, evidence-bound mapping validation, staging and reveal comparison."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from clawback.contracts import ProbeOutcome
from clawback.store import sha256_bytes

JsonDict = dict[str, Any]

SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.pdf$")
MAX_DOCUMENT_BYTES = 512 * 1024


class DonorError(Exception):
    """Bounded donor validation failure that never exposes paths or bytes."""

    def __init__(self, code: str, message: str, *, status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class ProbeResult:
    outcome: ProbeOutcome
    filename: str
    expected_size: int
    expected_sha256: str
    observed_size: int | None
    observed_sha256: str | None
    finding: str


@dataclass(frozen=True)
class ValidatedRepair:
    base_snapshot_id: str
    donor_snapshot_id: str
    invoice_id: str
    filename: str
    expected_size: int
    expected_sha256: str
    observed_sha256: str
    probe_id: str
    file_bytes: bytes


def _manifest_documents(manifest: JsonDict) -> list[JsonDict]:
    docs = manifest.get("documents")
    if not isinstance(docs, list):
        raise DonorError("corrupted_manifest", "Trusted manifest has no document list.")
    return [d for d in docs if isinstance(d, dict)]


def target_document_for_invoice(manifest: JsonDict, invoice_id: str) -> JsonDict:
    try:
        UUID(invoice_id)
    except (ValueError, TypeError) as exc:
        raise DonorError("unknown_invoice", "Invoice ID is not a valid identifier.", status_code=422) from exc
    for doc in _manifest_documents(manifest):
        if str(doc.get("invoice_id")) == invoice_id:
            filename = str(doc.get("filename"))
            size = doc.get("size")
            digest = doc.get("sha256")
            if (
                not SAFE_FILENAME.match(filename)
                or not isinstance(size, int)
                or size <= 0
                or not isinstance(digest, str)
            ):
                raise DonorError("corrupted_manifest", "Trusted manifest document entry is malformed.")
            return {
                "invoice_id": invoice_id,
                "filename": filename,
                "size": size,
                "sha256": digest,
            }
    raise DonorError("unknown_invoice", "Invoice is not present in the target reference manifest.", status_code=422)


def safe_contained_file(root: Path, filename: str) -> Path:
    if not isinstance(filename, str) or not SAFE_FILENAME.match(filename):
        raise DonorError("unsafe_donor_document", "Donor document filename is not a bounded PDF name.")
    root_resolved = root.resolve()
    if not root_resolved.is_dir():
        raise DonorError("donor_missing", "Donor document directory is absent.")
    raw = root / filename
    if raw.is_symlink():
        raise DonorError("unsafe_donor_document", "Donor document is a symlink; refusing to read it.")
    resolved = raw.resolve()
    if not resolved.is_relative_to(root_resolved) or resolved != (root_resolved / filename):
        raise DonorError("unsafe_donor_document", "Donor document path escapes its snapshot directory.")
    return resolved


def evaluate_donor_document(
    target_manifest: JsonDict,
    donor_manifest: JsonDict,
    donor_documents_dir: Path,
    invoice_id: str,
) -> ProbeResult:
    """Compare actual donor bytes with the target reference identity, length and SHA-256."""
    target = target_document_for_invoice(target_manifest, invoice_id)
    expected_size = int(target["size"])
    expected_sha = str(target["sha256"])
    expected_filename = str(target["filename"])
    donor_doc = next(
        (d for d in _manifest_documents(donor_manifest) if str(d.get("invoice_id")) == invoice_id),
        None,
    )
    if donor_doc is None:
        return ProbeResult(
            outcome="missing",
            filename=expected_filename,
            expected_size=expected_size,
            expected_sha256=expected_sha,
            observed_size=None,
            observed_sha256=None,
            finding="Selected donor day does not contain the target invoice.",
        )
    donor_filename = str(donor_doc.get("filename", ""))
    if donor_filename != expected_filename:
        return ProbeResult(
            outcome="identity_mismatch",
            filename=expected_filename,
            expected_size=expected_size,
            expected_sha256=expected_sha,
            observed_size=None,
            observed_sha256=None,
            finding="Donor document identity or filename differs from the target reference.",
        )
    path = safe_contained_file(donor_documents_dir, donor_filename)
    if not path.is_file():
        return ProbeResult(
            outcome="missing",
            filename=expected_filename,
            expected_size=expected_size,
            expected_sha256=expected_sha,
            observed_size=None,
            observed_sha256=None,
            finding="Donor document file is missing from its snapshot copy.",
        )
    data = path.read_bytes()
    if len(data) > MAX_DOCUMENT_BYTES:
        raise DonorError("unsafe_donor_document", "Donor document exceeds the bounded size limit.")
    observed_size = len(data)
    observed_sha = sha256_bytes(data)
    if observed_size != expected_size:
        return ProbeResult(
            outcome="document_size_mismatch",
            filename=expected_filename,
            expected_size=expected_size,
            expected_sha256=expected_sha,
            observed_size=observed_size,
            observed_sha256=observed_sha,
            finding=(
                f"Donor document length {observed_size} bytes differs from target reference {expected_size} bytes."
            ),
        )
    if observed_sha != expected_sha:
        return ProbeResult(
            outcome="document_digest_mismatch",
            filename=expected_filename,
            expected_size=expected_size,
            expected_sha256=expected_sha,
            observed_size=observed_size,
            observed_sha256=observed_sha,
            finding="Donor document bytes do not match the target reference SHA-256 (wrong content or version).",
        )
    return ProbeResult(
        outcome="valid",
        filename=expected_filename,
        expected_size=expected_size,
        expected_sha256=expected_sha,
        observed_size=observed_size,
        observed_sha256=observed_sha,
        finding="Donor document matches target invoice identity, byte length and SHA-256.",
    )


def validate_repair_at_use(
    *,
    base_snapshot_id: str,
    donor_snapshot_id: str,
    target_manifest: JsonDict,
    donor_manifest: JsonDict,
    donor_documents_dir: Path,
    invoice_id: str,
    probe_row: JsonDict | None,
) -> ValidatedRepair:
    """Require prior observed valid evidence and revalidate actual donor bytes at use."""
    if probe_row is None:
        raise DonorError("probe_required", "Observed donor probe evidence is required before mapping submission.")
    if str(probe_row.get("outcome")) != "valid":
        raise DonorError(
            "probe_invalid",
            "Observed probe for this donor mapping did not show a valid matching document.",
        )
    target = target_document_for_invoice(target_manifest, invoice_id)
    expected_size = int(target["size"])
    expected_sha = str(target["sha256"])
    expected_filename = str(target["filename"])
    if str(probe_row.get("base_snapshot_id")) != base_snapshot_id:
        raise DonorError("stale_probe_evidence", "Probe evidence belongs to another target base.")
    if str(probe_row.get("donor_snapshot_id")) != donor_snapshot_id:
        raise DonorError("stale_probe_evidence", "Probe evidence belongs to another donor snapshot.")
    if str(probe_row.get("invoice_id")) != invoice_id:
        raise DonorError("stale_probe_evidence", "Probe evidence belongs to another invoice.")
    if (
        str(probe_row.get("filename")) != expected_filename
        or probe_row.get("expected_size") != expected_size
        or str(probe_row.get("expected_sha256")) != expected_sha
        or probe_row.get("observed_size") != expected_size
        or str(probe_row.get("observed_sha256")) != expected_sha
    ):
        raise DonorError("stale_probe_evidence", "Observed probe evidence does not match the target reference.")
    current = evaluate_donor_document(target_manifest, donor_manifest, donor_documents_dir, invoice_id)
    if current.outcome != "valid":
        raise DonorError(
            "stale_probe_evidence",
            "Donor bytes changed or no longer match the observed valid probe; evidence is stale.",
        )
    path = safe_contained_file(donor_documents_dir, expected_filename)
    data = path.read_bytes()
    if len(data) > MAX_DOCUMENT_BYTES or len(data) != expected_size or sha256_bytes(data) != expected_sha:
        raise DonorError("stale_probe_evidence", "Donor bytes changed after observation; evidence is stale.")
    if current.observed_sha256 != str(probe_row.get("observed_sha256")):
        raise DonorError("stale_probe_evidence", "Donor SHA-256 differs from observed probe evidence.")
    return ValidatedRepair(
        base_snapshot_id=base_snapshot_id,
        donor_snapshot_id=donor_snapshot_id,
        invoice_id=invoice_id,
        filename=expected_filename,
        expected_size=expected_size,
        expected_sha256=expected_sha,
        observed_sha256=str(current.observed_sha256),
        probe_id=str(probe_row["id"]),
        file_bytes=data,
    )


def stage_reconstruction_documents(
    *,
    target_manifest: JsonDict,
    base_documents_dir: Path,
    repairs: list[ValidatedRepair],
    staging_documents_dir: Path,
) -> list[JsonDict]:
    """Stage the base copy's surviving files plus validated donor files into a fresh workspace."""
    repairs_by_invoice = {repair.invoice_id: repair for repair in repairs}
    staging_documents_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(staging_documents_dir, 0o700)
    staged: list[JsonDict] = []
    for doc in _manifest_documents(target_manifest):
        invoice_id = str(doc.get("invoice_id"))
        filename = str(doc.get("filename"))
        if not SAFE_FILENAME.match(filename):
            raise DonorError("corrupted_manifest", "Target manifest contains an unsafe filename.")
        destination = staging_documents_dir / filename
        repair = repairs_by_invoice.get(invoice_id)
        if repair is not None:
            if repair.filename != filename:
                raise DonorError("wrong_version", "Validated repair filename does not match target document identity.")
            data = repair.file_bytes
            raw_size = doc.get("size")
            if not isinstance(raw_size, int) or len(data) != raw_size or sha256_bytes(data) != str(doc.get("sha256")):
                raise DonorError("stale_probe_evidence", "Validated donor bytes no longer match the target manifest.")
            destination.write_bytes(data)
            os.chmod(destination, 0o600)
            staged.append({"invoice_id": invoice_id, "filename": filename, "source": "donor"})
        else:
            try:
                source = safe_contained_file(base_documents_dir, filename)
            except DonorError:
                continue
            if not source.is_file():
                continue
            destination.write_bytes(source.read_bytes())
            os.chmod(destination, 0o600)
            staged.append({"invoice_id": invoice_id, "filename": filename, "source": "base"})
    return staged


def revalidate_repair_for_worker(
    *,
    base_snapshot_id: str,
    donor_snapshot_id: str,
    target_manifest: JsonDict,
    donor_manifest: JsonDict,
    donor_documents_dir: Path,
    invoice_id: str,
    probe_row: JsonDict,
) -> ValidatedRepair:
    return validate_repair_at_use(
        base_snapshot_id=base_snapshot_id,
        donor_snapshot_id=donor_snapshot_id,
        target_manifest=target_manifest,
        donor_manifest=donor_manifest,
        donor_documents_dir=donor_documents_dir,
        invoice_id=invoice_id,
        probe_row=probe_row,
    )


def compare_faults_to_observed(
    faults: list[JsonDict],
    *,
    attempts_by_day: dict[int, list[JsonDict]],
    repairs_by_base_invoice: dict[tuple[str, str], JsonDict],
) -> list[JsonDict]:
    comparison: list[JsonDict] = []
    for fault in faults:
        day = int(fault.get("day_index", 0))
        fault_type = str(fault.get("fault_type"))
        filename = fault.get("filename")
        invoice_id = fault.get("invoice_id")
        day_attempts = attempts_by_day.get(day, [])
        latest = day_attempts[-1] if day_attempts else None
        detected = False
        matched: list[JsonDict] = []
        observed_result = "Not observed: this snapshot day was not attempted."
        if latest is not None:
            checks = latest.get("checks", [])
            if fault_type == "damaged_dump":
                names = ("dump_sha256",)
                wanted = None
            elif fault_type == "missing_document":
                names = (f"document_presence:{filename}",)
                wanted = "document_presence"
            else:
                names = (f"document_digest:{filename}",)
                wanted = "document_digest"
            for check in checks if isinstance(checks, list) else []:
                name = str(check.get("name", ""))
                if name in names and check.get("outcome") == "fail":
                    detected = True
                    matched.append(
                        {
                            "name": name,
                            "outcome": check.get("outcome"),
                            "expected": check.get("expected"),
                            "observed": check.get("observed"),
                            "error_category": check.get("error_category"),
                        }
                    )
            if not detected and wanted == "document_digest" and fault_type == "altered_document":
                for check in checks if isinstance(checks, list) else []:
                    if str(check.get("name", "")).startswith("document_size:") and check.get("outcome") == "fail":
                        detected = True
                        matched.append(
                            {
                                "name": check.get("name"),
                                "outcome": check.get("outcome"),
                                "expected": check.get("expected"),
                                "observed": check.get("observed"),
                                "error_category": check.get("error_category"),
                            }
                        )
            observed_result = (
                f"Base attempt {latest.get('sequence')} on {latest.get('label', 'snapshot')} "
                f"ended {latest.get('outcome')}"
                + (f" ({latest.get('error_category')})" if latest.get("error_category") else "")
                + "."
            )
        repair = None
        if isinstance(invoice_id, str) and invoice_id:
            repair = repairs_by_base_invoice.get((str(fault.get("snapshot_id")), invoice_id))
        comparison.append(
            {
                "injected_fault": {
                    "day_index": day,
                    "snapshot_id": fault.get("snapshot_id"),
                    "snapshot_label": fault.get("snapshot_label"),
                    "fault_key": fault.get("fault_key"),
                    "invoice_id": invoice_id,
                    "filename": filename,
                    "fault_type": fault_type,
                },
                "observed": {
                    "attempt_id": str(latest.get("id")) if latest and latest.get("id") else None,
                    "attempt_sequence": latest.get("sequence") if latest else None,
                    "outcome": latest.get("outcome") if latest else None,
                    "error_category": latest.get("error_category") if latest else None,
                    "detected": detected,
                    "matched_checks": matched,
                    "repaired": repair is not None,
                    "repair": repair,
                    "summary": observed_result,
                },
            }
        )
    return comparison
