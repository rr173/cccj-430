"""Python standard-library HTTP server for the road-trench backend.

Run:
    python -m road_trench.server --db ./data/road.db --port 8080

No third-party packages are required.  All state lives in the SQLite file,
so stopping and restarting the process preserves every submitted record and
ledger balance.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

if __package__ in (None, ""):
    # Allow both ``python -m road_trench.server`` and direct execution of
    # ``python /path/to/road_trench/server.py``.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from road_trench.errors import ApiError
    from road_trench.guidance import GuidanceService
    from road_trench.paving import PavingService
    from road_trench.permit import PermitService
    from road_trench.service import DEFAULT_GUARANTEE_PER_METER, RoadService
else:
    from .errors import ApiError
    from .guidance import GuidanceService
    from .paving import PavingService
    from .permit import PermitService
    from .service import DEFAULT_GUARANTEE_PER_METER, RoadService

MAX_BODY_BYTES = 2 * 1024 * 1024

_KEY_LOCKS_GUARD = threading.Lock()
_KEY_LOCKS: dict[str, threading.Lock] = {}


def key_lock(key: str) -> threading.Lock:
    with _KEY_LOCKS_GUARD:
        lock = _KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[key] = lock
        return lock


class RoadHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        handler_class,
        service: RoadService,
        guidance: GuidanceService | None = None,
        paving: PavingService | None = None,
        permits: PermitService | None = None,
    ):
        super().__init__(address, handler_class)
        self.service = service
        self.guidance = guidance
        self.paving = paving
        self.permits = permits


class RoadHandler(BaseHTTPRequestHandler):
    server: RoadHTTPServer

    @property
    def service(self) -> RoadService:
        return self.server.service

    @property
    def guidance(self) -> GuidanceService:
        if self.server.guidance is None:  # pragma: no cover - always wired in main
            raise ApiError(500, "GUIDANCE_UNAVAILABLE", "guidance service is not configured")
        return self.server.guidance

    @property
    def paving(self) -> PavingService:
        if self.server.paving is None:  # pragma: no cover - always wired in main
            raise ApiError(500, "PAVING_UNAVAILABLE", "paving service is not configured")
        return self.server.paving

    @property
    def permits(self) -> PermitService:
        if self.server.permits is None:  # pragma: no cover - always wired in main
            raise ApiError(500, "PERMIT_UNAVAILABLE", "permit service is not configured")
        return self.server.permits

    # ------------------------------------------------------------- transport

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[{self.log_date_time_string()}] {fmt % args}\n")
        sys.stderr.flush()

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def send_api_error(self, error: ApiError) -> None:
        self.send_json(error.status, error.to_dict())

    def read_json_body(self) -> tuple[dict, bytes]:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raw = b""
        else:
            try:
                length = int(length_header)
            except ValueError:
                raise ApiError(400, "BAD_REQUEST", "invalid Content-Length")
            if length < 0 or length > MAX_BODY_BYTES:
                raise ApiError(413, "BODY_TOO_LARGE", f"request body exceeds {MAX_BODY_BYTES} bytes")
            raw = self.rfile.read(length)
        if not raw:
            return {}, raw
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "INVALID_JSON", f"request body must be JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ApiError(400, "INVALID_JSON", "JSON request body must be an object")
        return parsed, raw

    def query(self, name: str, default: str | None = None) -> str | None:
        parsed = urlparse(self.path)
        values = parse_qs(parsed.query).get(name)
        return values[0] if values else default

    def query_int(self, name: str) -> int | None:
        value = self.query(name)
        if value is None:
            return None
        try:
            return int(value)
        except ValueError as exc:
            raise ApiError(400, "VALIDATION_ERROR", f"query parameter '{name}' must be an integer") from exc

    # ------------------------------------------------------------------ GET

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        try:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            data = self.dispatch_get(path)
            self.send_json(200, {"ok": True, "data": data})
        except ApiError as exc:
            self.send_api_error(exc)
        except Exception as exc:  # pragma: no cover - defensive boundary
            self.log_error("GET %s failed: %s", self.path, exc)
            self.send_json(
                500,
                {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": str(exc), "details": {}}},
            )

    def dispatch_get(self, path: str) -> object:
        s = self.service

        if path == "/api/health":
            conn = s.db.connect()
            try:
                conn.execute("SELECT 1").fetchone()
            finally:
                conn.close()
            return {
                "status": "ok",
                "service": "road-trench-guarantee",
                "rate_per_meter": s.rate,
                "db_path": s.db.path,
            }

        if path == "/":
            return {
                "service": "road-trench-guarantee",
                "endpoints": [
                    "GET /api/health",
                    "POST /api/contractors",
                    "POST /api/occupancies",
                    "POST /api/completions",
                    "POST /api/inspections",
                    "POST /api/acceptances",
                    "POST /api/defects",
                    "POST /api/reviews",
                    "POST /api/road-receipts",
                    "GET /api/meters/{meter}",
                    "GET /api/segments/{start_m}/{end_m}",
                    "POST /api/guidance/venues",
                    "GET /api/guidance/venues",
                    "GET /api/guidance/venues/{venue_id}",
                    "POST /api/guidance/venues/{venue_id}/groups",
                    "POST /api/guidance/venues/{venue_id}/commands",
                    "POST /api/guidance/commands/{command_id}/receipts",
                    "POST /api/paving/work-orders",
                    "GET /api/paving/work-orders",
                    "GET /api/paving/work-orders/{work_order_id}",
                    "POST /api/paving/work-orders/{work_order_id}/movements",
                    "POST /api/paving/work-orders/{work_order_id}/evidence",
                    "POST /api/paving/work-orders/{work_order_id}/batches/{batch_id}/status",
                    "POST /api/permits/zone",
                    "GET /api/permits/zone",
                    "POST /api/permits/applications",
                    "GET /api/permits/applications",
                    "GET /api/permits/applications/{application_id}",
                    "POST /api/permits/grants",
                    "GET /api/permits",
                    "GET /api/permits/{permit_id}",
                    "POST /api/permits/{permit_id}/cancel",
                    "POST /api/permits/{permit_id}/start",
                    "POST /api/permits/{permit_id}/complete",
                    "POST /api/permits/site/shift",
                    "GET /api/permits/site",
                    "GET /api/permits/shifts/{shift}",
                ],
            }

        if path == "/api/contractors":
            return s.list_contractors()
        if path == "/api/occupancies":
            return s.list_occupancies(self.query("contractor_id"))
        if path == "/api/completions":
            return s.list_completions(self.query("contractor_id"))
        if path == "/api/inspections":
            return s.list_inspections()
        if path == "/api/acceptances":
            return s.list_acceptances()
        if path == "/api/defects":
            return s.list_defects()
        if path == "/api/reopenings":
            return s.list_reopenings()
        if path == "/api/reviews":
            return s.list_reviews()
        if path == "/api/refund-claims":
            return s.list_refund_claims()
        if path == "/api/guarantee-accounts":
            return s.list_guarantee_accounts(self.query("contractor_id"))
        if path == "/api/ledger":
            return s.list_ledger(
                contractor_id=self.query("contractor_id"),
                meter=self.query_int("meter"),
                limit=self.query_int("limit") or 200,
            )

        # ------------------------------------------------------- guidance GET
        if path == "/api/guidance/venues":
            return self.guidance.list_venues()

        # --------------------------------------------------------- paving GET
        if path == "/api/paving/work-orders":
            return {"work_orders": self.paving.list_work_orders()}

        # --------------------------------------------------------- permit GET
        if path == "/api/permits/zone":
            return self.permits.zone_snapshot()
        if path == "/api/permits/site":
            return self.permits.site_snapshot()
        if path == "/api/permits/applications":
            return {"applications": self.permits.list_applications(self.query("status"))}
        if path == "/api/permits":
            return {
                "permits": self.permits.list_permits(
                    status=self.query("status"),
                    contractor_id=self.query("contractor_id"),
                )
            }

        parts = path.split("/")
        # /api/permits/applications/{application_id}
        if (
            len(parts) == 5
            and parts[1] == "api"
            and parts[2] == "permits"
            and parts[3] == "applications"
        ):
            return self.permits.get_application(parts[4])
        # /api/permits/shifts/{shift}
        if (
            len(parts) == 5
            and parts[1] == "api"
            and parts[2] == "permits"
            and parts[3] == "shifts"
        ):
            try:
                shift = int(parts[4])
            except ValueError as exc:
                raise ApiError(400, "VALIDATION_ERROR", "shift path must be an integer") from exc
            return self.permits.shift_plan(shift)
        # /api/permits/{permit_id}
        if len(parts) == 4 and parts[1] == "api" and parts[2] == "permits":
            return self.permits.get_permit(parts[3])

        parts = path.split("/")
        # /api/paving/work-orders/{work_order_id}
        if (
            len(parts) == 5
            and parts[1] == "api"
            and parts[2] == "paving"
            and parts[3] == "work-orders"
        ):
            return self.paving.get_work_order(parts[4])

        parts = path.split("/")
        # /api/guidance/venues/{venue_id}
        if len(parts) == 5 and parts[1] == "api" and parts[2] == "guidance" and parts[3] == "venues":
            return self.guidance.venue_state(parts[4])

        parts = path.split("/")
        # /api/meters/{meter}
        if len(parts) == 4 and parts[1] == "api" and parts[2] == "meters":
            try:
                meter = int(parts[3])
            except ValueError as exc:
                raise ApiError(400, "VALIDATION_ERROR", "meter path must be an integer") from exc
            return s.meter_snapshot(meter)

        # /api/segments/{start}/{end}
        if len(parts) == 5 and parts[1] == "api" and parts[2] == "segments":
            try:
                start = int(parts[3])
                end = int(parts[4])
            except ValueError as exc:
                raise ApiError(400, "VALIDATION_ERROR", "segment bounds must be integers") from exc
            return s.segment_snapshot(start, end)

        # /api/segments?start_m=0&end_m=4
        if path == "/api/segments":
            start = self.query_int("start_m")
            end = self.query_int("end_m")
            if start is None or end is None:
                raise ApiError(400, "VALIDATION_ERROR", "start_m and end_m query parameters are required")
            return s.segment_snapshot(start, end)

        raise ApiError(404, "NOT_FOUND", f"no route for {path}")

    # ----------------------------------------------------------------- POST

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        try:
            payload, raw = self.read_json_body()
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            request_hash = hashlib.sha256(raw).hexdigest()
            key = self.headers.get("Idempotency-Key")
            if not key and isinstance(payload.get("idempotency_key"), str):
                key = payload["idempotency_key"]

            if key:
                lock = key_lock(key)
                with lock:
                    replay = self.service.idempotency_replay(key, request_hash)
                    if replay is not None:
                        self.send_json(replay["status"], replay["body"])
                        return
                    try:
                        data = self.dispatch_post(path, payload)
                        body = {"ok": True, "data": data}
                        self.service.store_idempotency(key, request_hash, 200, body)
                        self.send_json(200, body)
                    except ApiError as exc:
                        body = exc.to_dict()
                        self.service.store_idempotency(key, request_hash, exc.status, body)
                        self.send_api_error(exc)
            else:
                data = self.dispatch_post(path, payload)
                self.send_json(200, {"ok": True, "data": data})
        except ApiError as exc:
            self.send_api_error(exc)
        except Exception as exc:  # pragma: no cover - defensive boundary
            self.log_error("POST %s failed: %s", self.path, exc)
            self.send_json(
                500,
                {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": str(exc), "details": {}}},
            )

    def dispatch_post(self, path: str, payload: dict) -> object:
        s = self.service

        if path == "/api/contractors":
            return s.create_contractor(payload)
        if path == "/api/occupancies":
            return s.create_occupancy(payload)
        if path == "/api/completions":
            return s.create_completion(payload)
        if path == "/api/inspections":
            return s.create_inspection(payload)
        if path == "/api/acceptances":
            return s.create_acceptance(payload)
        if path == "/api/defects":
            return s.create_defect(payload)
        if path == "/api/reviews":
            return s.create_review(payload)
        if path == "/api/road-receipts":
            return s.create_road_receipt(payload)
        if path == "/api/guarantee-payments":
            return s.record_guarantee_payment(payload)

        # -------------------------------------------------------- permit POST
        if path in {
            "/api/permits/zone",
            "/api/permits/applications",
            "/api/permits/grants",
            "/api/permits/site/shift",
        } or (
            len(path.split("/")) == 5
            and path.split("/")[1:3] == ["api", "permits"]
            and path.split("/")[4] in {"cancel", "start", "complete"}
        ):
            pm = self.permits
        else:
            pm = None
        if pm is not None:
            if path == "/api/permits/zone":
                return pm.register_zone(payload)
            if path == "/api/permits/applications":
                return pm.submit_application(payload)
            if path == "/api/permits/grants":
                return pm.grant_batch(payload)
            if path == "/api/permits/site/shift":
                return pm.advance_shift(payload)

            parts = path.split("/")
            # /api/permits/{permit_id}/cancel | /start | /complete
            if (
                len(parts) == 5
                and parts[1] == "api"
                and parts[2] == "permits"
                and parts[4] in {"cancel", "start", "complete"}
            ):
                permit_id = parts[3]
                action = parts[4]
                if action == "cancel":
                    return pm.cancel_permit(permit_id, payload)
                if action == "start":
                    return pm.start_permit(permit_id, payload)
                return pm.complete_permit(permit_id, payload)

        # -------------------------------------------------------- paving POST
        p = self.paving
        if path == "/api/paving/work-orders":
            return p.create_work_order(payload)

        parts = path.split("/")
        # /api/paving/work-orders/{work_order_id}/movements
        if (
            len(parts) == 6
            and parts[1] == "api"
            and parts[2] == "paving"
            and parts[3] == "work-orders"
            and parts[5] == "movements"
        ):
            return p.register_movement(parts[4], payload)
        # /api/paving/work-orders/{work_order_id}/evidence
        if (
            len(parts) == 6
            and parts[1] == "api"
            and parts[2] == "paving"
            and parts[3] == "work-orders"
            and parts[5] == "evidence"
        ):
            return p.add_evidence(parts[4], payload)
        # /api/paving/evidence/{evidence_id}/revoke
        if (
            len(parts) == 6
            and parts[1] == "api"
            and parts[2] == "paving"
            and parts[3] == "evidence"
            and parts[5] == "revoke"
        ):
            # Work order id is carried in the body for operation scoping.
            work_order_id = payload.get("work_order_id")
            if not isinstance(work_order_id, str) or not work_order_id.strip():
                raise ApiError(400, "VALIDATION_ERROR", "revoke payload requires a work_order_id string")
            return p.revoke_evidence(work_order_id.strip(), parts[4], payload)

        # /api/paving/work-orders/{work_order_id}/batches/{batch_id}/status
        if (
            len(parts) == 8
            and parts[1] == "api"
            and parts[2] == "paving"
            and parts[3] == "work-orders"
            and parts[5] == "batches"
            and parts[7] == "status"
        ):
            return p.set_batch_status(parts[4], parts[6], payload)

        # ------------------------------------------------------ guidance POST
        g = self.guidance
        if path == "/api/guidance/venues":
            # A full layout payload registers and enables the venue atomically;
            # a bare {id,name} creates a DRAFT for incremental registration.
            if any(key in payload for key in ("waiting_points", "wait_nodes", "exits", "exit_nodes", "channels")):
                return g.register_venue(payload)
            return g.create_venue_draft(payload)

        parts = path.split("/")
        # /api/guidance/venues/{venue_id}/nodes
        if (
            len(parts) == 6
            and parts[1] == "api"
            and parts[2] == "guidance"
            and parts[3] == "venues"
            and parts[5] == "nodes"
        ):
            return g.add_node(parts[4], payload)
        # /api/guidance/venues/{venue_id}/channels
        if (
            len(parts) == 6
            and parts[1] == "api"
            and parts[2] == "guidance"
            and parts[3] == "venues"
            and parts[5] == "channels"
        ):
            return g.add_channel(parts[4], payload)
        # /api/guidance/venues/{venue_id}/enable
        if (
            len(parts) == 6
            and parts[1] == "api"
            and parts[2] == "guidance"
            and parts[3] == "venues"
            and parts[5] == "enable"
        ):
            return g.enable_venue(parts[4])
        # /api/guidance/venues/{venue_id}/groups  (admit a group)
        if (
            len(parts) == 6
            and parts[1] == "api"
            and parts[2] == "guidance"
            and parts[3] == "venues"
            and parts[5] == "groups"
        ):
            return g.admit_group(parts[4], payload)
        # /api/guidance/venues/{venue_id}/commands  (dispatch one command)
        if (
            len(parts) == 6
            and parts[1] == "api"
            and parts[2] == "guidance"
            and parts[3] == "venues"
            and parts[5] == "commands"
        ):
            return g.dispatch_command(parts[4], payload)
        # /api/guidance/commands/{command_id}/receipts
        if (
            len(parts) == 6
            and parts[1] == "api"
            and parts[2] == "guidance"
            and parts[3] == "commands"
            and parts[5] == "receipts"
        ):
            return g.apply_receipt(parts[4], payload)

        parts = path.split("/")
        # /api/inspections/{id}/correct
        if (
            len(parts) == 5
            and parts[1] == "api"
            and parts[2] == "inspections"
            and parts[4] == "correct"
        ):
            return s.correct_inspection(parts[3], payload)

        # /api/defects/{id}/confirm
        if (
            len(parts) == 5
            and parts[1] == "api"
            and parts[2] == "defects"
            and parts[4] == "confirm"
        ):
            return s.confirm_defect(parts[3], payload)

        # /api/reopenings/{id}/close
        if (
            len(parts) == 5
            and parts[1] == "api"
            and parts[2] == "reopenings"
            and parts[4] == "close"
        ):
            return s.close_reopening(parts[3], payload)

        # /api/refund-claims/{id}/settle
        if (
            len(parts) == 5
            and parts[1] == "api"
            and parts[2] == "refund-claims"
            and parts[4] == "settle"
        ):
            return s.settle_refund_claim(parts[3], payload)

        raise ApiError(404, "NOT_FOUND", f"no POST route for {path}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Road trench guarantee HTTP backend")
    parser.add_argument(
        "--db",
        default=os.environ.get("ROAD_TRENCH_DB", "data/road_trench.db"),
        help="SQLite database path (default: $ROAD_TRENCH_DB or data/road_trench.db)",
    )
    parser.add_argument("--host", default=os.environ.get("ROAD_TRENCH_HOST", "127.0.0.1"))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("ROAD_TRENCH_PORT", "8080")),
        help="TCP port; use 0 for an ephemeral port",
    )
    parser.add_argument(
        "--rate",
        type=int,
        default=int(os.environ.get("GUARANTEE_PER_METER", str(DEFAULT_GUARANTEE_PER_METER))),
        help="Fixed guarantee amount per integer meter",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    service = RoadService(args.db, rate_per_meter=args.rate)
    guidance = GuidanceService(service.db, service)
    paving = PavingService(service.db, service)
    permits = PermitService(service.db, service)
    service.set_paving_service(paving)
    service.set_permit_service(permits)
    server = RoadHTTPServer((args.host, args.port), RoadHandler, service, guidance, paving, permits)

    def stop_handler(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, stop_handler)
    signal.signal(signal.SIGTERM, stop_handler)

    actual_port = server.server_address[1]
    print(f"READY {actual_port}", flush=True)
    print(
        f"Road trench API listening on http://{args.host}:{actual_port} "
        f"(db={args.db}, rate={args.rate}/m)",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
