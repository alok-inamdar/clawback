"""Blind challenge sealing, feasibility, run-scoped copies and reveal verification."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg

from clawback.config import Settings
from clawback.contracts import (
    CHALLENGE_SCHEMA_VERSION,
    FAULT_TYPES,
    MAX_CUSTOM_FAULTS,
    ApiError,
    CustomFaultInput,
)
from clawback.fixtures import replace_pdf_bytes
from clawback.store import canonical_json, sha256_bytes, sha256_file, to_iso, utcnow

JsonDict = dict[str, Any]

SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.pdf$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
DUMP_ALTER_OFFSET = 16


@dataclass(frozen=True)
class CleanDocument:
    invoice_id: str
    invoice_number: str
    filename: str
    size: int
    sha256: str

    def binding(self) -> JsonDict:
        return {
            "invoice_id": self.invoice_id,
            "invoice_number": self.invoice_number,
            "filename": self.filename,
            "size": self.size,
            "sha256": self.sha256,
        }

    def identity(self) -> tuple[str, str, str, int, str]:
        return (self.invoice_id, self.invoice_number, self.filename, self.size, self.sha256)


@dataclass(frozen=True)
class CleanSnapshot:
    snapshot_id: str
    day_index: int
    row: JsonDict
    manifest: JsonDict
    documents: tuple[CleanDocument, ...]

    def doc_by_invoice(self, invoice_id: str) -> CleanDocument | None:
        return next((d for d in self.documents if d.invoice_id == invoice_id), None)


@dataclass(frozen=True)
class CleanInventory:
    snapshots: tuple[CleanSnapshot, ...]
    by_day: dict[int, CleanSnapshot]
    binding: list[JsonDict]


def _safe_source_file(settings: Settings, rel: str, allowed_root: Path) -> Path:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel or ".." in Path(rel).parts:
        raise ApiError(409, "clean_fixtures_invalid", "Pristine clean fixture path is not a bounded relative path.")
    candidate = (settings.state_dir / rel).resolve()
    root = allowed_root.resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file() or candidate.is_symlink():
        raise ApiError(409, "clean_fixtures_invalid", "Pristine clean fixture file is missing or unsafe.")
    return candidate


def _parse_manifest(settings: Settings, row: JsonDict, manifest_bytes: bytes) -> JsonDict:
    if sha256_bytes(manifest_bytes) != str(row["manifest_digest"]):
        raise ApiError(409, "clean_fixtures_invalid", "Pristine clean manifest digest does not match inventory.")
    try:
        parsed = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ApiError(409, "clean_fixtures_invalid", "Pristine clean manifest is not valid JSON.") from exc
    if not isinstance(parsed, dict):
        raise ApiError(409, "clean_fixtures_invalid", "Pristine clean manifest has an invalid shape.")
    if (
        parsed.get("scenario") != "clean"
        or parsed.get("day_index") != int(row["day_index"])
        or parsed.get("capture_time") != to_iso(row["capture_time"])
        or parsed.get("synthetic") is not True
    ):
        raise ApiError(409, "clean_fixtures_invalid", "Pristine clean manifest metadata does not match inventory.")
    if parsed.get("dump_bytes") != int(row["dump_bytes"]) or parsed.get("dump_sha256") != str(row["dump_sha256"]):
        raise ApiError(409, "clean_fixtures_invalid", "Pristine clean manifest dump binding does not match inventory.")
    return parsed


def _parse_documents(manifest: JsonDict) -> tuple[CleanDocument, ...]:
    docs = manifest.get("documents")
    invoices = manifest.get("invoices")
    if not isinstance(docs, list) or not docs or not isinstance(invoices, list):
        raise ApiError(409, "clean_fixtures_invalid", "Pristine clean manifest has no document inventory.")
    numbers: dict[str, str] = {}
    for item in invoices:
        if not isinstance(item, dict):
            raise ApiError(409, "clean_fixtures_invalid", "Pristine clean invoice metadata is malformed.")
        invoice_id = str(item.get("invoice_id"))
        number = str(item.get("number"))
        try:
            UUID(invoice_id)
        except ValueError as exc:
            raise ApiError(409, "clean_fixtures_invalid", "Pristine clean invoice ID is invalid.") from exc
        numbers[invoice_id] = number
    parsed_docs: list[CleanDocument] = []
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    for raw in docs:
        if not isinstance(raw, dict):
            raise ApiError(409, "clean_fixtures_invalid", "Pristine clean document metadata is malformed.")
        invoice_id = str(raw.get("invoice_id"))
        filename = str(raw.get("filename"))
        size = raw.get("size")
        digest = raw.get("sha256")
        try:
            UUID(invoice_id)
        except ValueError as exc:
            raise ApiError(409, "clean_fixtures_invalid", "Pristine clean document invoice ID is invalid.") from exc
        if (
            not SAFE_FILENAME.match(filename)
            or invoice_id not in numbers
            or invoice_id in seen_ids
            or filename in seen_names
            or not isinstance(size, int)
            or size <= 0
            or not isinstance(digest, str)
            or not HEX64.match(digest)
        ):
            raise ApiError(409, "clean_fixtures_invalid", "Pristine clean document metadata is unsafe or incomplete.")
        seen_ids.add(invoice_id)
        seen_names.add(filename)
        parsed_docs.append(
            CleanDocument(
                invoice_id=invoice_id,
                invoice_number=numbers[invoice_id],
                filename=filename,
                size=size,
                sha256=digest,
            )
        )
    parsed_docs.sort(key=lambda d: (d.filename, d.invoice_id))
    return tuple(parsed_docs)


def load_clean_inventory(
    settings: Settings, conn: psycopg.Connection[dict[str, Any]]
) -> CleanInventory:
    """Read and verify the seven pristine clean snapshots before sealing or copying."""
    rows = conn.execute(
        "SELECT * FROM snapshots WHERE scenario = 'clean' ORDER BY day_index ASC"
    ).fetchall()
    if len(rows) != 7 or [int(r["day_index"]) for r in rows] != list(range(7)):
        raise ApiError(
            409,
            "fixtures_not_ready",
            "Seven pristine clean snapshots (days 0 to -6) are required. Run make seed first.",
        )
    snapshots: list[CleanSnapshot] = []
    scenario_root = settings.fixtures_dir / "clean"
    for raw in rows:
        row = dict(raw)
        if str(row["receipt_status"]) != "succeeded":
            raise ApiError(409, "clean_fixtures_invalid", "Pristine clean snapshot lacks a successful receipt.")
        day = int(row["day_index"])
        snapshot_id = str(row["id"])
        try:
            UUID(snapshot_id)
        except ValueError as exc:
            raise ApiError(409, "clean_fixtures_invalid", "Pristine clean snapshot ID is invalid.") from exc
        manifest_path = _safe_source_file(settings, str(row["manifest_path"]), settings.manifests_dir / "clean")
        manifest_bytes = manifest_path.read_bytes()
        manifest = _parse_manifest(settings, row, manifest_bytes)
        dump_path = _safe_source_file(settings, str(row["dump_path"]), scenario_root)
        if (
            dump_path.stat().st_size != int(row["dump_bytes"])
            or sha256_file(dump_path) != str(row["dump_sha256"])
        ):
            raise ApiError(409, "clean_fixtures_invalid", "Pristine clean dump checksum does not match inventory.")
        documents_dir_rel = str(row["documents_dir"])
        documents_dir = (settings.state_dir / documents_dir_rel).resolve()
        if not documents_dir.is_relative_to(scenario_root.resolve()) or not documents_dir.is_dir():
            raise ApiError(409, "clean_fixtures_invalid", "Pristine clean documents directory is missing or unsafe.")
        documents = _parse_documents(manifest)
        for doc in documents:
            doc_path = (documents_dir / doc.filename).resolve()
            if (
                not doc_path.is_relative_to(documents_dir)
                or doc_path.is_symlink()
                or not doc_path.is_file()
                or doc_path.stat().st_size != doc.size
                or sha256_file(doc_path) != doc.sha256
            ):
                raise ApiError(
                    409,
                    "clean_fixtures_invalid",
                    f"Pristine clean document {doc.filename} is missing, unsafe or differs from its manifest.",
                )
        snapshots.append(
            CleanSnapshot(
                snapshot_id=snapshot_id,
                day_index=day,
                row=row,
                manifest=manifest,
                documents=documents,
            )
        )
    binding = [
        {
            "snapshot_id": snap.snapshot_id,
            "day_index": snap.day_index,
            "label": str(snap.row["label"]),
            "capture_time": to_iso(snap.row["capture_time"]),
            "manifest_digest": str(snap.row["manifest_digest"]),
            "dump_bytes": int(snap.row["dump_bytes"]),
            "dump_sha256": str(snap.row["dump_sha256"]),
            "documents": [doc.binding() for doc in snap.documents],
        }
        for snap in snapshots
    ]
    return CleanInventory(
        snapshots=tuple(snapshots),
        by_day={snap.day_index: snap for snap in snapshots},
        binding=binding,
    )


# ---------------------------------------------------------------- deterministic PRNG


class SeededChooser:
    """Small SHA-256 counter PRNG so a reproducible seed replays the same plan."""

    def __init__(self, seed: str):
        self.seed = seed
        self.counter = 0

    def randbelow(self, upper: int) -> int:
        if upper <= 0:
            raise ValueError("upper bound must be positive")
        self.counter += 1
        digest = sha256_bytes(f"clawback.challenge.choice.v1:{self.seed}:{self.counter}".encode())
        return int(digest[:16], 16) % upper

    def choice(self, items: list[Any]) -> Any:
        if not items:
            raise ValueError("cannot choose from an empty sequence")
        return items[self.randbelow(len(items))]

    def shuffle(self, items: list[Any]) -> None:
        for index in range(len(items) - 1, 0, -1):
            swap = self.randbelow(index + 1)
            items[index], items[swap] = items[swap], items[index]


# ---------------------------------------------------------------- sealing and faults


def derive_salt(seed: str) -> str:
    return sha256_bytes(f"clawback.challenge.salt.v1:{seed}".encode())


def canonical_fault(
    *,
    day_index: int,
    snapshot_id: str,
    fault_key: str,
    invoice_id: str | None,
    filename: str | None,
    fault_type: str,
) -> JsonDict:
    return {
        "day_index": day_index,
        "snapshot_id": snapshot_id,
        "fault_key": fault_key,
        "invoice_id": invoice_id,
        "filename": filename,
        "fault_type": fault_type,
    }


def canonical_faults(faults: list[JsonDict]) -> list[JsonDict]:
    return sorted(
        faults,
        key=lambda f: (int(f["day_index"]), str(f["fault_key"]), str(f["fault_type"])),
    )


def seal_payload(
    inventory_binding: list[JsonDict], faults: list[JsonDict], *, salt: str
) -> tuple[JsonDict, str]:
    payload: JsonDict = {
        "schema_version": CHALLENGE_SCHEMA_VERSION,
        "source_scenario": "clean",
        "inventory": inventory_binding,
        "faults": canonical_faults(faults),
    }
    commitment = sha256_bytes(canonical_json({"salt": salt, "payload": payload}))
    return payload, commitment


def compute_commitment(salt: str, payload: JsonDict) -> str:
    return sha256_bytes(canonical_json({"salt": salt, "payload": payload}))


def verify_commitment(salt: str, payload: JsonDict, commitment: str) -> bool:
    return secrets.compare_digest(compute_commitment(salt, payload), commitment)


def _document_fault(clean: CleanInventory, day_index: int, doc: CleanDocument, fault_type: str) -> JsonDict:
    snap = clean.by_day[day_index]
    return canonical_fault(
        day_index=day_index,
        snapshot_id=snap.snapshot_id,
        fault_key=f"document:{doc.invoice_id}",
        invoice_id=doc.invoice_id,
        filename=doc.filename,
        fault_type=fault_type,
    )


def _database_fault(clean: CleanInventory, day_index: int) -> JsonDict:
    snap = clean.by_day[day_index]
    return canonical_fault(
        day_index=day_index,
        snapshot_id=snap.snapshot_id,
        fault_key="database",
        invoice_id=None,
        filename=None,
        fault_type="damaged_dump",
    )


def _validate_default_feasibility(clean: CleanInventory, faults: list[JsonDict]) -> None:
    by_day: dict[int, list[JsonDict]] = {}
    for fault in faults:
        by_day.setdefault(int(fault["day_index"]), []).append(fault)
    if set(by_day) != set(range(7)):
        raise ApiError(409, "challenge_infeasible", "Default fault plan must damage every snapshot day.")
    affected_invoices: dict[int, set[str]] = {}
    for day in range(7):
        snap = clean.by_day[day]
        day_faults = by_day[day]
        if not day_faults:
            raise ApiError(409, "challenge_infeasible", "Every day must fail at least one deterministic check.")
        affected: set[str] = set()
        for fault in day_faults:
            invoice_id = fault.get("invoice_id")
            filename = fault.get("filename")
            if not isinstance(invoice_id, str) or not isinstance(filename, str):
                raise ApiError(409, "challenge_infeasible", "Default faults must target existing documents.")
            doc = snap.doc_by_invoice(invoice_id)
            if doc is None or doc.filename != filename:
                raise ApiError(409, "challenge_infeasible", "Default fault target is absent from that snapshot.")
            affected.add(invoice_id)
        affected_invoices[day] = affected
    day0_faults = by_day[0]
    day0_invoices = affected_invoices[0]
    if len(day0_faults) < 2 or len(day0_invoices) < 2:
        raise ApiError(409, "challenge_infeasible", "Day 0 requires at least two damaged shared documents.")
    unique_day0 = {
        doc.invoice_id
        for doc in clean.by_day[0].documents
        if all(clean.by_day[day].doc_by_invoice(doc.invoice_id) is None for day in range(1, 7))
    }
    if day0_invoices & unique_day0:
        raise ApiError(409, "challenge_infeasible", "Newest unique invoices must stay intact in the default plan.")
    donor_sets: dict[str, set[int]] = {}
    for invoice_id in day0_invoices:
        target = clean.by_day[0].doc_by_invoice(invoice_id)
        assert target is not None
        donors: set[int] = set()
        for day in range(1, 7):
            doc = clean.by_day[day].doc_by_invoice(invoice_id)
            if doc is not None and doc.identity() == target.identity() and invoice_id not in affected_invoices[day]:
                donors.add(day)
        if not donors:
            raise ApiError(409, "challenge_infeasible", "Each damaged shared document needs a viable older donor.")
        donor_sets[invoice_id] = donors
    ordered = sorted(day0_invoices)
    if len(ordered) < 2:
        raise ApiError(409, "challenge_infeasible", "At least two shared damaged invoices are required.")
    # No single older day may supply every damaged day-0 invoice.
    for day in range(1, 7):
        if all(day in donor_sets[invoice_id] for invoice_id in ordered):
            raise ApiError(409, "challenge_infeasible", "Complementary faults require at least two donor days.")
    donor_days = {day for days in donor_sets.values() for day in days}
    if len(donor_days) < 2:
        raise ApiError(409, "challenge_infeasible", "Damaged day-0 documents must have distinct donor days.")


def _matching_older_days(clean: CleanInventory, target: CleanDocument) -> set[int]:
    matching: set[int] = set()
    for day in range(1, 7):
        doc = clean.by_day[day].doc_by_invoice(target.invoice_id)
        if doc is not None and doc.identity() == target.identity():
            matching.add(day)
    return matching


def build_random_faults(clean: CleanInventory, seed: str) -> tuple[list[JsonDict], list[str]]:
    """Choose a seeded day-0 anchor plus a variable second target and complementary older-day faults."""
    chooser = SeededChooser(seed)
    day0_docs = sorted(clean.by_day[0].documents, key=lambda d: (d.filename, d.invoice_id))
    older_matches = {doc.invoice_id: _matching_older_days(clean, doc) for doc in day0_docs}
    anchors = [doc for doc in day0_docs if older_matches[doc.invoice_id] == set(range(1, 7))]
    if not anchors:
        raise ApiError(
            409,
            "challenge_infeasible",
            "No day-0 invoice has matching hashes across all seven pristine clean snapshots.",
        )
    chooser.shuffle(anchors)
    anchor = anchors[0]
    seconds = [
        doc
        for doc in day0_docs
        if doc.invoice_id != anchor.invoice_id and len(older_matches[doc.invoice_id]) >= 2
    ]
    if not seconds:
        raise ApiError(
            409,
            "challenge_infeasible",
            "No second day-0 invoice has at least two matching older donor days.",
        )
    chooser.shuffle(seconds)
    second = seconds[0]
    second_days = sorted(older_matches[second.invoice_id])
    chooser.shuffle(second_days)
    split = 1 + chooser.randbelow(len(second_days) - 1)
    second_fault_days = set(second_days[:split])
    fault_types = ["missing_document", "altered_document"]
    faults: list[JsonDict] = [
        _document_fault(clean, 0, anchor, str(chooser.choice(fault_types))),
        _document_fault(clean, 0, second, str(chooser.choice(fault_types))),
    ]
    for day in range(1, 7):
        target = second if day in second_fault_days else anchor
        faults.append(_document_fault(clean, day, target, str(chooser.choice(fault_types))))
    ordered = canonical_faults(faults)
    _validate_default_feasibility(clean, ordered)
    return ordered, [anchor.invoice_id, second.invoice_id]


def build_custom_faults(clean: CleanInventory, inputs: list[CustomFaultInput]) -> list[JsonDict]:
    if not inputs or len(inputs) > MAX_CUSTOM_FAULTS:
        raise ApiError(422, "invalid_custom_fault", "Custom challenge requires 1 to 64 bounded faults.")
    faults: list[JsonDict] = []
    seen: set[tuple[int, str]] = set()
    for item in inputs:
        day = int(item.day_index)
        if day not in clean.by_day:
            raise ApiError(422, "invalid_custom_fault", "Custom fault day is outside the seven frozen days.")
        snap = clean.by_day[day]
        fault_type = str(item.fault_type)
        if fault_type not in FAULT_TYPES:
            raise ApiError(422, "invalid_custom_fault", "Custom fault type is not supported.")
        token = item.document
        if fault_type == "damaged_dump":
            if token not in ("database", "dump"):
                raise ApiError(422, "invalid_custom_fault", "Database faults must name document 'database'.")
            fault = _database_fault(clean, day)
        else:
            if token in ("database", "dump"):
                raise ApiError(422, "invalid_custom_fault", "Document faults must name a synthetic invoice document.")
            doc = next(
                (d for d in snap.documents if token in (d.invoice_number, d.filename)),
                None,
            )
            if doc is None:
                raise ApiError(422, "invalid_custom_fault", "Custom fault target document is not in that snapshot.")
            fault = _document_fault(clean, day, doc, fault_type)
        key = (day, str(fault["fault_key"]))
        if key in seen:
            raise ApiError(422, "invalid_custom_fault", "Duplicate or conflicting custom fault for one snapshot item.")
        seen.add(key)
        faults.append(fault)
    return canonical_faults(faults)


@dataclass(frozen=True)
class SealedChallenge:
    mode: str
    seed: str | None
    salt: str
    commitment: str
    payload: JsonDict
    faults: tuple[JsonDict, ...]


def seal_random_challenge(clean: CleanInventory, seed: str | None = None) -> SealedChallenge:
    chosen_seed = seed or secrets.token_hex(16)
    salt = derive_salt(chosen_seed)
    faults, _selected = build_random_faults(clean, chosen_seed)
    payload, commitment = seal_payload(clean.binding, faults, salt=salt)
    return SealedChallenge(
        mode="random",
        seed=chosen_seed,
        salt=salt,
        commitment=commitment,
        payload=payload,
        faults=tuple(payload["faults"]),
    )


def seal_custom_challenge(clean: CleanInventory, inputs: list[CustomFaultInput]) -> SealedChallenge:
    salt = secrets.token_hex(32)
    faults = build_custom_faults(clean, inputs)
    payload, commitment = seal_payload(clean.binding, faults, salt=salt)
    return SealedChallenge(
        mode="custom",
        seed=None,
        salt=salt,
        commitment=commitment,
        payload=payload,
        faults=tuple(payload["faults"]),
    )


# ---------------------------------------------------------------- run-scoped copy


def _alter_dump_bytes(data: bytes) -> bytes:
    if not data:
        raise ApiError(409, "challenge_generation_failed", "Cannot alter an empty database dump copy.")
    index = min(DUMP_ALTER_OFFSET, len(data) - 1)
    altered = bytearray(data)
    altered[index] ^= 0x01
    return bytes(altered)


def _alter_document_bytes(data: bytes) -> bytes:
    try:
        return replace_pdf_bytes(data)
    except ValueError:
        if not data:
            raise ApiError(409, "challenge_generation_failed", "Cannot alter an empty document copy.") from None
        altered = bytearray(data)
        altered[-1] ^= 0x01
        return bytes(altered)


def run_copy_root(settings: Settings, run_id: UUID) -> Path:
    return settings.challenges_dir / str(run_id)


def remove_challenge_copy(settings: Settings, run_id: UUID) -> bool:
    root = settings.challenges_dir.resolve()
    raw = settings.challenges_dir / str(run_id)
    if not (settings.challenges_dir.exists()):
        return False
    if raw.is_symlink():
        raw.unlink()
        return True
    target = raw.resolve()
    if target == root or not target.is_relative_to(root) or not target.exists():
        return False
    if raw.is_dir():
        shutil.rmtree(raw)
        return True
    raw.unlink()
    return True


def cleanup_challenge_copies(settings: Settings, active_run_ids: set[str]) -> list[str]:
    root = settings.challenges_dir
    if not root.exists():
        return []
    removed: list[str] = []
    active = set(active_run_ids)
    root_resolved = root.resolve()
    for entry in sorted(root.iterdir()):
        name = entry.name
        if name in active:
            continue
        if entry.is_symlink():
            entry.unlink()
            removed.append(name)
            continue
        target = entry.resolve()
        if not target.is_relative_to(root_resolved) or target == root_resolved:
            continue
        if target.is_dir():
            shutil.rmtree(target)
            removed.append(name)
        else:
            target.unlink()
            removed.append(name)
    return removed


def build_run_copy(
    settings: Settings,
    conn: psycopg.Connection[dict[str, Any]],
    run_id: UUID,
    challenge_row: JsonDict,
) -> list[JsonDict]:
    """Copy seven pristine clean snapshots privately for one run and apply sealed faults to the copy."""
    plan = challenge_row.get("sealed_plan")
    if (
        not isinstance(plan, dict)
        or not isinstance(plan.get("inventory"), list)
        or not isinstance(plan.get("faults"), list)
    ):
        raise ApiError(409, "challenge_invalid", "Sealed challenge plan is malformed.")
    clean = load_clean_inventory(settings, conn)
    if clean.binding != plan["inventory"]:
        raise ApiError(
            409,
            "challenge_inventory_changed",
            "Pristine clean snapshots changed after this challenge was sealed; create a new challenge.",
        )
    run_root = run_copy_root(settings, run_id)
    if run_root.exists():
        raise ApiError(409, "challenge_copy_exists", "Private run copy directory already exists.")
    settings.challenges_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(settings.challenges_dir, 0o700)
    tmp_root = settings.challenges_dir / f".{run_id}.tmp"
    if tmp_root.exists():
        shutil.rmtree(tmp_root)
    tmp_root.mkdir(parents=True, mode=0o700)
    os.chmod(tmp_root, 0o700)
    faults_by_day: dict[int, list[JsonDict]] = {}
    for fault in plan["faults"]:
        if not isinstance(fault, dict):
            raise ApiError(409, "challenge_invalid", "Sealed fault plan is malformed.")
        faults_by_day.setdefault(int(fault["day_index"]), []).append(fault)
    rows: list[JsonDict] = []
    try:
        for snap in clean.snapshots:
            day = snap.day_index
            day_slug = f"day-{day:02d}"
            fixture_dir = tmp_root / "fixtures" / day_slug
            docs_dir = fixture_dir / "documents"
            manifest_dir = tmp_root / "manifests" / day_slug
            docs_dir.mkdir(parents=True, mode=0o700)
            manifest_dir.mkdir(parents=True, mode=0o700)
            os.chmod(fixture_dir, 0o700)
            source_docs_dir = (settings.state_dir / str(snap.row["documents_dir"])).resolve()
            source_dump = _safe_source_file(settings, str(snap.row["dump_path"]), settings.fixtures_dir / "clean")
            source_manifest = _safe_source_file(
                settings, str(snap.row["manifest_path"]), settings.manifests_dir / "clean"
            )
            (fixture_dir / "dump.pgcustom").write_bytes(source_dump.read_bytes())
            os.chmod(fixture_dir / "dump.pgcustom", 0o600)
            for doc in snap.documents:
                source_doc = (source_docs_dir / doc.filename).resolve()
                if (
                    not source_doc.is_relative_to(source_docs_dir)
                    or source_doc.is_symlink()
                    or not source_doc.is_file()
                ):
                    raise ApiError(409, "clean_fixtures_invalid", "Pristine clean document became unsafe.")
                data = source_doc.read_bytes()
                if sha256_bytes(data) != doc.sha256 or len(data) != doc.size:
                    raise ApiError(409, "clean_fixtures_invalid", "Pristine clean document changed during copy.")
                (docs_dir / doc.filename).write_bytes(data)
                os.chmod(docs_dir / doc.filename, 0o600)
            manifest_dest = manifest_dir / f"{snap.snapshot_id}.json"
            manifest_dest.write_bytes(source_manifest.read_bytes())
            os.chmod(manifest_dest, 0o600)

            for fault in faults_by_day.get(day, []):
                fault_type = str(fault.get("fault_type"))
                if fault_type == "damaged_dump":
                    dump_copy = fixture_dir / "dump.pgcustom"
                    dump_copy.write_bytes(_alter_dump_bytes(dump_copy.read_bytes()))
                    os.chmod(dump_copy, 0o600)
                elif fault_type in ("missing_document", "altered_document"):
                    filename = str(fault.get("filename"))
                    if not SAFE_FILENAME.match(filename):
                        raise ApiError(409, "challenge_invalid", "Sealed fault references an unsafe filename.")
                    target = docs_dir / filename
                    if not target.is_file() or target.is_symlink():
                        raise ApiError(409, "challenge_generation_failed", "Fault target is absent from pristine copy.")
                    if fault_type == "missing_document":
                        target.unlink()
                    else:
                        target.write_bytes(_alter_document_bytes(target.read_bytes()))
                        os.chmod(target, 0o600)
                else:
                    raise ApiError(409, "challenge_invalid", "Sealed fault type is not supported.")

            final_fixture_rel = Path("challenges") / str(run_id) / "fixtures" / day_slug
            final_manifest_rel = Path("challenges") / str(run_id) / "manifests" / day_slug / f"{snap.snapshot_id}.json"
            rows.append(
                {
                    "run_id": run_id,
                    "snapshot_id": snap.snapshot_id,
                    "scenario": "clean",
                    "day_index": day,
                    "label": str(snap.row["label"]),
                    "capture_time": snap.row["capture_time"],
                    "manifest_path": final_manifest_rel.as_posix(),
                    "manifest_digest": str(snap.row["manifest_digest"]),
                    "dump_path": (final_fixture_rel / "dump.pgcustom").as_posix(),
                    "dump_bytes": int(snap.row["dump_bytes"]),
                    "dump_sha256": str(snap.row["dump_sha256"]),
                    "documents_dir": (final_fixture_rel / "documents").as_posix(),
                    "invoice_count": int(snap.row["invoice_count"]),
                    "total_cents": int(snap.row["total_cents"]),
                    "receipt_job_id": str(snap.row["receipt_job_id"]),
                    "receipt_status": str(snap.row["receipt_status"]),
                    "receipt_recorded_at": snap.row["receipt_recorded_at"],
                    "pg_dump_version": str(snap.row["pg_dump_version"]),
                }
            )
        os.chmod(tmp_root / "fixtures", 0o700)
        os.chmod(tmp_root / "manifests", 0o700)
        os.replace(tmp_root, run_root)
        os.chmod(run_root, 0o700)
        return rows
    except Exception:
        shutil.rmtree(tmp_root, ignore_errors=True)
        if run_root.exists():
            remove_challenge_copy(settings, run_id)
        raise


# ---------------------------------------------------------------- public views and reveal


def public_challenge(row: JsonDict, *, run_id: str | None = None) -> JsonDict:
    revealed_at = to_iso(row.get("revealed_at"))
    return {
        "schema_version": CHALLENGE_SCHEMA_VERSION,
        "id": str(row["id"]),
        "mode": str(row["mode"]),
        "commitment": str(row["commitment"]),
        "algorithm": "sha256(canonical_json({salt,payload}))",
        "source_scenario": str(row.get("source_scenario", "clean")),
        "synthetic": True,
        "status": "revealed" if revealed_at else "sealed",
        "created_at": to_iso(row["created_at"]),
        "revealed_at": revealed_at,
        "run_id": run_id,
    }


def public_challenge_inventory(payload: JsonDict) -> list[JsonDict]:
    inventory = payload.get("inventory", [])
    result: list[JsonDict] = []
    for raw in inventory if isinstance(inventory, list) else []:
        if not isinstance(raw, dict):
            continue
        docs = raw.get("documents", [])
        public_docs = [
            {
                "invoice_id": str(doc.get("invoice_id")),
                "invoice_number": str(doc.get("invoice_number")),
                "filename": str(doc.get("filename")),
            }
            for doc in docs
            if isinstance(doc, dict)
        ]
        result.append(
            {
                "snapshot_id": str(raw.get("snapshot_id")),
                "day_index": int(raw.get("day_index", 0)),
                "label": str(raw.get("label")),
                "capture_time": str(raw.get("capture_time")),
                "documents": public_docs,
            }
        )
    return result


def reveal_challenge(
    row: JsonDict,
    *,
    comparison: list[JsonDict] | None = None,
) -> JsonDict:
    if row.get("revealed_at") is None:
        raise ApiError(409, "challenge_not_revealed", "Sealed faults are revealed only after a terminal verdict.")
    payload = row.get("sealed_plan")
    if not isinstance(payload, dict):
        raise ApiError(409, "challenge_invalid", "Sealed challenge plan is malformed.")
    salt = str(row["salt"])
    commitment = str(row["commitment"])
    verified = verify_commitment(salt, payload, commitment)
    labels_by_snapshot = {
        str(item.get("snapshot_id")): str(item.get("label"))
        for item in payload.get("inventory", [])
        if isinstance(item, dict)
    }
    faults = []
    for raw in payload.get("faults", []):
        if not isinstance(raw, dict):
            continue
        fault = dict(raw)
        fault["snapshot_label"] = labels_by_snapshot.get(str(fault.get("snapshot_id")), "snapshot")
        faults.append(fault)
    return {
        "schema_version": CHALLENGE_SCHEMA_VERSION,
        "challenge_id": str(row["id"]),
        "mode": str(row["mode"]),
        "seed": row.get("seed"),
        "salt": salt,
        "commitment": commitment,
        "algorithm": "sha256(canonical_json({salt,payload}))",
        "commitment_verified": verified,
        "faults": faults,
        "inventory": payload.get("inventory", []),
        "comparison": comparison or [],
        "revealed_at": to_iso(row.get("revealed_at")),
        "synthetic": True,
        "note": (
            "Injected faults are sealed challenge inputs. Observed outcomes in comparison and attempts are actual "
            "restore results."
        ),
    }


def challenge_reveal_row(row: JsonDict | None) -> JsonDict | None:
    if row is None or row.get("revealed_at") is None:
        return None
    return row


def seal_created_at(row: JsonDict) -> datetime:
    value = row.get("created_at")
    return value if isinstance(value, datetime) else utcnow()
