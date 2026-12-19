"""Disposable read-only invoice API and in-network HTTP probe.

Runs inside the recovery network as the non-superuser, SELECT-only role.
This file is copied alone into the disposable app image, so it has no imports
from the rest of the clawback package.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID

import psycopg

SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.pdf$")
MAX_PROOF_BYTES = 512 * 1024


def _connect() -> psycopg.Connection[tuple[object, ...]]:
    return psycopg.connect(
        options="-c default_transaction_read_only=on",
        connect_timeout=3,
    )


class InvoiceHandler(BaseHTTPRequestHandler):
    server_version = "ClawBackInvoice/1.0"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:
        # Suppress request logging so no connection details or data reach logs.
        return

    def _send_json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_pdf(self, body: bytes) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            try:
                with _connect() as conn:
                    conn.execute("SELECT 1").fetchone()
                self._send_json(HTTPStatus.OK, {"status": "ok"})
            except Exception:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"status": "unavailable"})
            return
        if path == "/invoices":
            try:
                with _connect() as conn:
                    rows = conn.execute(
                        "SELECT id::text, number, customer_id::text, total_cents, currency, issued_date::text "
                        "FROM invoices ORDER BY id"
                    ).fetchall()
                invoices = [
                    {
                        "id": str(row[0]),
                        "number": str(row[1]),
                        "customer_id": str(row[2]),
                        "total_cents": int(str(row[3])),
                        "currency": str(row[4]).strip(),
                        "issued_date": str(row[5]),
                    }
                    for row in rows
                ]
                self._send_json(HTTPStatus.OK, {"invoices": invoices})
            except Exception:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "query_failed"})
            return
        if path.startswith("/invoices/") and path.endswith("/document"):
            invoice_part = path[len("/invoices/") : -len("/document")]
            try:
                invoice_id = str(UUID(invoice_part))
            except ValueError:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            try:
                with _connect() as conn:
                    row = conn.execute(
                        "SELECT filename FROM documents WHERE invoice_id = %s ORDER BY filename LIMIT 1",
                        (invoice_id,),
                    ).fetchone()
            except Exception:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "query_failed"})
                return
            if not row:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            filename = str(row[0])
            if not SAFE_FILENAME.match(filename):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            documents_dir = Path(os.environ.get("CLAWBACK_DOCUMENTS_DIR", "/staging/documents"))
            path_to_file = (documents_dir / filename).resolve()
            if not path_to_file.is_relative_to(documents_dir.resolve()) or not path_to_file.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "document_missing"})
                return
            try:
                body = path_to_file.read_bytes()
            except OSError:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "read_failed"})
                return
            self._send_pdf(body)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def _method_not_allowed(self) -> None:
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed"})

    do_POST = _method_not_allowed  # noqa: N815
    do_PUT = _method_not_allowed  # noqa: N815
    do_PATCH = _method_not_allowed  # noqa: N815
    do_DELETE = _method_not_allowed  # noqa: N815


def serve() -> None:
    host = os.environ.get("CLAWBACK_APP_HOST", "0.0.0.0")
    port = int(os.environ.get("CLAWBACK_APP_PORT", "8000"))
    server = ThreadingHTTPServer((host, port), InvoiceHandler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    finally:
        server.server_close()


def _fetch(url: str, timeout: float = 3.0) -> tuple[int, bytes] | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        return int(exc.code), body
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def probe(invoice_id: str) -> int:
    base = os.environ.get("CLAWBACK_APP_URL", "http://app:8000").rstrip("/")
    deadline = time.monotonic() + 20.0
    health_status: int | None = None
    while time.monotonic() < deadline:
        fetched = _fetch(f"{base}/healthz", timeout=2.0)
        if fetched is not None:
            health_status = fetched[0]
            break
        time.sleep(0.3)
    if health_status is None:
        print(json.dumps({"transport_error": "app_unreachable"}, separators=(",", ":")))
        return 0

    list_status = 0
    list_ids: list[str] = []
    listed = _fetch(f"{base}/invoices")
    if listed is None:
        print(json.dumps({"transport_error": "invoice_listing_unreachable"}, separators=(",", ":")))
        return 0
    list_status, list_body = listed
    try:
        parsed = json.loads(list_body.decode("utf-8"))
        if isinstance(parsed, dict) and isinstance(parsed.get("invoices"), list):
            list_ids = [str(item["id"]) for item in parsed["invoices"] if isinstance(item, dict) and "id" in item]
    except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError):
        list_ids = []

    download_status = 0
    download_body = b""
    fetched_download = _fetch(f"{base}/invoices/{invoice_id}/document", timeout=5.0)
    if fetched_download is None:
        print(json.dumps({"transport_error": "invoice_download_unreachable"}, separators=(",", ":")))
        return 0
    download_status, download_body = fetched_download
    payload: dict[str, object] = {
        "health_status": health_status,
        "list_status": list_status,
        "list_invoice_ids": list_ids,
        "download_status": download_status,
        "download_invoice_id": invoice_id,
        "download_size": len(download_body),
        "download_sha256": hashlib.sha256(download_body).hexdigest(),
        "download_bytes_b64": (
            base64.b64encode(download_body).decode("ascii") if len(download_body) <= MAX_PROOF_BYTES else ""
        ),
    }
    print(json.dumps(payload, separators=(",", ":")))
    return 0


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "probe":
        if len(sys.argv) != 3:
            print(json.dumps({"transport_error": "probe_requires_invoice_id"}, separators=(",", ":")))
            return 0
        return probe(sys.argv[2])
    serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
