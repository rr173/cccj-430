#!/usr/bin/env python3
"""Reproducible concurrency and late-inspection-correction sample.

The script starts the real HTTP backend on an ephemeral port with a fresh
SQLite database, exercises:

  1. two contractors sharing meters 0..3;
  2. a barrier-released burst of duplicate/overlapping segment acceptances;
  3. a concurrent late inspection correction finding unresolved settlement;
  4. invalidation of affected acceptances/plans while old passage records
     remain;
  5. a review declaring the inspection a false alarm, followed by a fresh
     inspection and re-acceptance before reopening;
  6. the team-meter additional-guarantee de-duplication and review/refund
     rules.

Run:
    python3 sample_concurrency.py

It exits non-zero if any reproducible invariant fails.  The temporary database
path is printed so the same state can be inspected with the API or sqlite3.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

WORKSPACE = Path(__file__).resolve().parent


def http_request(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 15.0,
    idempotency_key: str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except json.JSONDecodeError:
            body = {"ok": False, "error": {"code": "NON_JSON_ERROR", "message": str(exc)}}
        return exc.code, body


class Sample:
    def __init__(self, base_url: str):
        self.base_url = base_url
        self.failures: list[str] = []
        self.checks = 0

    def check(self, condition: bool, label: str, details: Any = None) -> None:
        self.checks += 1
        if condition:
            print(f"  PASS  {label}")
        else:
            self.failures.append(label)
            print(f"  FAIL  {label}\n        details={details}")

    def req(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        key: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return http_request(method, self.base_url + path, payload, idempotency_key=key)

    def post(self, path: str, payload: dict[str, Any], *, key: str | None = None) -> dict[str, Any]:
        status, body = self.req("POST", path, payload, key=key)
        if status != 200 or not body.get("ok"):
            raise AssertionError(f"POST {path} failed: HTTP {status} {json.dumps(body, ensure_ascii=False)}")
        return body["data"]

    def get(self, path: str) -> dict[str, Any]:
        status, body = self.req("GET", path)
        if status != 200 or not body.get("ok"):
            raise AssertionError(f"GET {path} failed: HTTP {status} {json.dumps(body, ensure_ascii=False)}")
        return body["data"]

    def burst(self, calls: list[tuple[str, str, dict[str, Any] | None, str | None]]) -> list[tuple[str, int, dict[str, Any]]]:
        """Run calls after a common barrier to maximize write contention."""
        barrier = threading.Barrier(len(calls))
        results: list[tuple[str, int, dict[str, Any]] | None] = [None] * len(calls)
        errors: list[BaseException] = []

        def worker(index: int, label: str, method: str, path: str, payload: dict[str, Any] | None, key: str | None):
            try:
                barrier.wait(timeout=10)
                status, body = self.req(method, path, payload, key=key)
                results[index] = (label, status, body)
            except BaseException as exc:  # report in main thread
                errors.append(exc)

        threads = [
            threading.Thread(
                target=worker,
                args=(i, label, method, path, payload, key),
                name=f"burst-{i}",
                daemon=True,
            )
            for i, (label, method, path, payload, key) in enumerate(calls)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        if errors:
            raise errors[0]
        return [result for result in results if result is not None]  # type: ignore[return-value]


def wait_for_ready(process: subprocess.Popen, timeout: float = 20.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = process.stdout.readline()  # type: ignore[union-attr]
        if line:
            text = line.strip()
            print(f"[server] {text}")
            if text.startswith("READY "):
                return int(text.split()[1])
        if process.poll() is not None:
            stderr = process.stderr.read().decode("utf-8", errors="replace") if process.stderr else ""
            raise RuntimeError(f"server exited early:\n{stderr}")
        time.sleep(0.02)
    raise TimeoutError("timed out waiting for server READY")


def start_server(db_path: Path) -> tuple[subprocess.Popen, str]:
    command = [
        sys.executable,
        "-m",
        "road_trench.server",
        "--db",
        str(db_path),
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--rate",
        "100",
    ]
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    process = subprocess.Popen(
        command,
        cwd=str(WORKSPACE),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    port = wait_for_ready(process)
    return process, f"http://127.0.0.1:{port}"


def stop_server(process: subprocess.Popen) -> str:
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    if process.stderr is not None:
        return process.stderr.read()
    return ""


def run_scenario(base_url: str) -> Sample:
    sample = Sample(base_url)
    print("\n== 1. 登记承包队、占用、完工复测和初次清检 ==")
    sample.post("/api/contractors", {"id": "C_A", "name": "甲市政承包队"})
    sample.post("/api/contractors", {"id": "C_B", "name": "乙市政承包队"})

    sample.post(
        "/api/occupancies",
        {"id": "OCC_A_0_4", "contractor_id": "C_A", "start_m": 0, "end_m": 4},
    )
    sample.post(
        "/api/occupancies",
        {"id": "OCC_B_0_4", "contractor_id": "C_B", "start_m": 0, "end_m": 4},
    )
    sample.post(
        "/api/completions",
        {
            "id": "CMP_A_0_4",
            "contractor_id": "C_A",
            "start_m": 0,
            "end_m": 4,
            "retest_value": 1.6,
            "note": "甲队完工复测",
        },
    )
    sample.post(
        "/api/completions",
        {
            "id": "CMP_B_0_4",
            "contractor_id": "C_B",
            "start_m": 0,
            "end_m": 4,
            "retest_value": 1.9,
            "note": "乙队完工复测",
        },
    )
    sample.post(
        "/api/inspections",
        {
            "id": "INS_CLEAR_0_4",
            "start_m": 0,
            "end_m": 4,
            "result": "CLEAR",
            "inspector": "独立巡检-周岚",
            "note": "初次独立巡检：无未解决沉降",
        },
    )
    sample.check(True, "两个承包队共享 0..3 米，且完工/清检已提交")

    print("\n== 2. 屏障并发提交重复、相邻和重叠分段验收 ==")
    phase_a_calls = [
        ("ACC [0,2) #1", "POST", "/api/acceptances", {"id": "ACC_0_2", "start_m": 0, "end_m": 2, "approver": "道路管理方"}, "KEY-ACC-0-2"),
        ("ACC [0,2) #2 duplicate", "POST", "/api/acceptances", {"id": "ACC_0_2", "start_m": 0, "end_m": 2, "approver": "道路管理方"}, "KEY-ACC-0-2"),
        ("ACC [2,4)", "POST", "/api/acceptances", {"id": "ACC_2_4", "start_m": 2, "end_m": 4}, None),
        ("ACC [1,3) overlap", "POST", "/api/acceptances", {"id": "ACC_1_3", "start_m": 1, "end_m": 3}, None),
        ("ACC [0,4) full", "POST", "/api/acceptances", {"id": "ACC_0_4", "start_m": 0, "end_m": 4}, None),
        ("ACC [0,1)", "POST", "/api/acceptances", {"id": "ACC_0_1", "start_m": 0, "end_m": 1}, None),
        ("ACC [3,4)", "POST", "/api/acceptances", {"id": "ACC_3_4", "start_m": 3, "end_m": 4}, None),
        ("ACC [1,2)", "POST", "/api/acceptances", {"id": "ACC_1_2", "start_m": 1, "end_m": 2}, None),
    ]
    phase_a = sample.burst(phase_a_calls)
    for label, status, body in phase_a:
        data = body.get("data") or {}
        acceptance = data.get("acceptance") or {}
        error = (body.get("error") or {}).get("code", "")
        print(
            f"  {label:26s} HTTP {status} "
            f"acceptance={acceptance.get('id', '-')} releases={data.get('release_count', '-')} {error}"
        )
    sample.check(all(status == 200 for _, status, _ in phase_a), "8 个并发验收请求均被处理（重复键重放）")

    segment = sample.get("/api/segments/0/4")
    release_rows = [row for meter in segment["meters"] for row in meter["release_allocations"]]
    expected_releases = {(contractor, meter, 100) for contractor in ("C_A", "C_B") for meter in range(4)}
    actual_releases = {(r["contractor_id"], r["meter"], r["amount"]) for r in release_rows}
    sample.check(len(release_rows) == 8, "每队每米只有一条释放记录（共 8 条）", len(release_rows))
    sample.check(actual_releases == expected_releases, "重复/重叠验收没有重复释放担保", sorted(actual_releases))
    sample.check(segment["summary"]["released_amount_total"] == 800, "原始担保释放总额=2队×4米×100", segment["summary"])

    accounts = sample.get("/api/guarantee-accounts")
    sample.check(
        all(a["held_amount"] == 0 and a["released_amount"] == 100 and a["frozen_amount"] == 0 for a in accounts),
        "8 个队米账户均为已退 100、未退 0",
        accounts,
    )

    print("\n== 3. 维护者确认米0实际开放（迟到巡检前已有通行记录）==")
    opened = sample.post(
        "/api/road-receipts",
        {"acceptance_id": "ACC_0_1", "action": "OPEN", "confirmed_by": "维护者-吴师傅", "note": "米0实际开放"},
    )
    meter0_before = sample.get("/api/meters/0")
    sample.check(opened["road_event"]["action"] == "OPEN", "OPEN 回执已持久化")
    sample.check(meter0_before["access"]["state"] == "OPEN", "验收有效且无重开时米0状态为 OPEN", meter0_before["access"])

    print("\n== 4. 并发：迟到巡检更正发现 0..2m 未解决沉降，同时提交重叠验收 ==")
    phase_b_calls = [
        (
            "late inspection correction",
            "POST",
            "/api/inspections/INS_CLEAR_0_4/correct",
            {
                "id": "INS_CORR_0_2",
                "start_m": 0,
                "end_m": 2,
                "result": "SETTLEMENT_UNRESOLVED",
                "settlement_mm": 12.5,
                "inspector": "独立巡检-周岚",
                "note": "迟到巡检更正：0..2m 存在未解决沉降",
            },
            None,
        ),
        ("race ACC [0,2)", "POST", "/api/acceptances", {"id": "ACC_RACE_0_2", "start_m": 0, "end_m": 2}, None),
        ("race ACC [1,2)", "POST", "/api/acceptances", {"id": "ACC_RACE_1_2", "start_m": 1, "end_m": 2}, None),
    ]
    phase_b = sample.burst(phase_b_calls)
    correction_data = None
    for label, status, body in phase_b:
        data = body.get("data") or {}
        if label == "late inspection correction":
            correction_data = data
        error = (body.get("error") or {}).get("code", "")
        print(f"  {label:26s} HTTP {status} invalidated={data.get('invalidated_acceptance_ids', '-')} {error}")

    sample.check(correction_data is not None and correction_data["inspection"]["id"] == "INS_CORR_0_2", "巡检更正已提交")
    expected_invalidated = {"ACC_0_1", "ACC_0_2", "ACC_1_2", "ACC_1_3", "ACC_0_4"}
    actual_invalidated = set(correction_data["invalidated_acceptance_ids"]) if correction_data else set()
    sample.check(expected_invalidated.issubset(actual_invalidated), "既有重叠有效验收全部立即失效", sorted(actual_invalidated))

    acceptances = {a["id"]: a for a in sample.get("/api/acceptances")}
    for label, status, body in phase_b:
        if label.startswith("race ACC") and status == 200:
            aid = body["data"]["acceptance"]["id"]
            sample.check(
                acceptances[aid]["status"] == "INVALID",
                f"并发验收 {aid} 若在更正前提交，也被更正事务失效",
                acceptances[aid],
            )
        elif label.startswith("race ACC"):
            code = (body.get("error") or {}).get("code")
            sample.check(code == "ACCEPTANCE_NOT_READY", f"并发验收 {label} 若更正先提交则被拒绝", code)

    meter0 = sample.get("/api/meters/0")
    meter1 = sample.get("/api/meters/1")
    sample.check(meter0["access"]["state"] == "BLOCKED_SETTLEMENT", "米0因有效沉降巡检被阻止开放", meter0["access"])
    sample.check(meter1["access"]["state"] == "BLOCKED_SETTLEMENT", "米1因有效沉降巡检被阻止开放", meter1["access"])
    sample.check("INS_CORR_0_2" in meter0["access"]["blocking_inspection_ids"], "米0查询返回阻断巡检")
    old_open_events = [e for e in meter0["road_events"] if e["id"] == opened["road_event"]["id"] and e["action"] == "OPEN"]
    sample.check(len(old_open_events) == 1, "失效不删除/撤销已经发生的 OPEN 通行记录", meter0["road_events"])
    sample.check(meter0["access"]["historical_open_events_preserved"] is True, "查询明确保留历史通行事实")

    status, body = sample.req("POST", "/api/road-receipts", {"acceptance_id": "ACC_0_1", "action": "OPEN", "confirmed_by": "维护者-吴师傅"})
    sample.check(status == 409 and body["error"]["code"] == "ACCEPTANCE_INVALID", "失效验收不能再次确认开放", (status, body))

    # [2,4) does not intersect the half-open correction interval [0,2).
    open_2_4 = sample.post(
        "/api/road-receipts",
        {"acceptance_id": "ACC_2_4", "action": "OPEN", "confirmed_by": "维护者-吴师傅", "note": "米2-3独立分段开放"},
    )
    meter2 = sample.get("/api/meters/2")
    meter3 = sample.get("/api/meters/3")
    sample.check(open_2_4["road_event"]["action"] == "OPEN", "不重叠的 [2,4) 分段回执正常")
    sample.check(meter2["access"]["state"] == "OPEN" and meter3["access"]["state"] == "OPEN", "米2/3仍可按有效分段开放", (meter2["access"], meter3["access"]))

    print("\n== 5. 复核为误报：不自动复活，必须重验并重新验收 ==")
    review = sample.post(
        "/api/reviews",
        {
            "target_type": "INSPECTION",
            "target_id": "INS_CORR_0_2",
            "decision": "OVERTURN_FALSE_ALARM",
            "reviewer": "复核员-陈慎",
            "reason": "巡检设备未校准；复核确认为误报",
        },
    )
    sample.check(review["revalidation_required"] is True, "复核误报返回必须重验标志")
    meter0_after_review = sample.get("/api/meters/0")
    sample.check(meter0_after_review["access"]["state"] == "CLOSED_NO_VALID_ACCEPTANCE", "误报复核后旧验收仍失效，不能直接开放", meter0_after_review["access"])
    status, body = sample.req("POST", "/api/road-receipts", {"acceptance_id": "ACC_0_2", "action": "OPEN", "confirmed_by": "维护者-吴师傅"})
    sample.check(status == 409 and body["error"]["code"] == "ACCEPTANCE_INVALID", "旧计划即使巡检被推翻也不能开放", (status, body))

    sample.post(
        "/api/inspections/INS_CLEAR_0_4/correct",
        {
            "id": "INS_RECHECK_0_2",
            "start_m": 0,
            "end_m": 2,
            "result": "CLEAR",
            "inspector": "独立巡检-周岚",
            "note": "复核误报后重新巡检，无未解决沉降",
        },
    )
    reaccepted = sample.post(
        "/api/acceptances",
        {"id": "ACC_RECHECK_0_2", "start_m": 0, "end_m": 2, "approver": "道路管理方"},
    )
    sample.check(reaccepted["acceptance"]["status"] == "VALID", "重验后新分段验收有效")
    sample.check(reaccepted["release_count"] == 0, "重新验收不重复释放最初担保", reaccepted["releases"])
    total_release_after = sum(r["amount"] for m in sample.get("/api/segments/0/4")["meters"] for r in m["release_allocations"])
    sample.check(total_release_after == 800, "历史释放总额仍为 800，未重发担保", total_release_after)

    reopen = sample.post(
        "/api/road-receipts",
        {"acceptance_id": "ACC_RECHECK_0_2", "action": "OPEN", "confirmed_by": "维护者-吴师傅", "note": "重验后重新开放米0-1"},
    )
    meter0_final = sample.get("/api/meters/0")
    meter1_final = sample.get("/api/meters/1")
    sample.check(reopen["road_event"]["action"] == "OPEN", "重验+新验收后维护者可确认开放")
    sample.check(meter0_final["access"]["state"] == "OPEN" and meter1_final["access"]["state"] == "OPEN", "米0/1恢复 OPEN", (meter0_final["access"], meter1_final["access"]))
    sample.check(
        any(e["id"] == opened["road_event"]["id"] for e in meter0_final["road_events"]),
        "早先通行记录在重新开放后仍保留",
    )

    print("\n== 6. 队米缺陷追加担保去重、支付与复核解除 ==")
    defect1 = sample.post(
        "/api/defects",
        {
            "id": "DEF_A_M3_1",
            "start_m": 3,
            "end_m": 4,
            "responsibility": "CONTRACTOR",
            "contractor_id": "C_A",
            "confirmed_by": "道路管理方",
            "title": "米3面层下沉降缺陷①",
        },
    )
    charge1 = defect1["additional_charges"][0]
    sample.check(charge1["amount"] == 100 and charge1["status"] == "ACTIVE", "首个有效队责缺陷追加该米原担保额 100", charge1)

    defect2 = sample.post(
        "/api/defects",
        {
            "id": "DEF_A_M3_2",
            "start_m": 3,
            "end_m": 4,
            "responsibility": "CONTRACTOR",
            "contractor_id": "C_A",
            "confirmed_by": "道路管理方",
            "title": "米3同队同米第二项有效缺陷",
        },
    )
    charge2 = defect2["additional_charges"][0]
    sample.check(charge2["id"] == charge1["id"], "同队同米多项有效缺陷只挂同一追加账项", (charge1, charge2))
    meter3_defect = sample.get("/api/meters/3")
    active_charges = [c for c in meter3_defect["additional_charges"] if c["status"] == "ACTIVE"]
    sample.check(len(active_charges) == 1 and active_charges[0]["amount"] == 100, "查询米3只有一笔有效追加", active_charges)
    sample.check(meter3_defect["access"]["state"] == "BLOCKED_REOPEN", "已确认重开阻止米3通行", meter3_defect["access"])

    payment = sample.post(
        "/api/guarantee-payments",
        {"charge_id": charge1["id"], "amount": 100, "paid_by": "C_A 财务"},
    )
    sample.check(payment["additional_charge"]["paid_amount"] == 100 and payment["additional_charge"]["outstanding_amount"] == 0, "追加担保已交", payment)

    review_one = sample.post(
        "/api/reviews",
        {
            "target_type": "DEFECT",
            "target_id": "DEF_A_M3_2",
            "decision": "OVERTURN_TO_PUBLIC",
            "reviewer": "复核员-陈慎",
            "reason": "第二项缺陷改判公共地基",
        },
    )
    meter3_mid = sample.get("/api/meters/3")
    sample.check(
        any(c["id"] == charge1["id"] and c["status"] == "ACTIVE" for c in meter3_mid["additional_charges"]),
        "尚有最后一项属该队的有效缺陷时追加不解除",
        review_one.get("resolved_additional_charges"),
    )

    review_last = sample.post(
        "/api/reviews",
        {
            "target_type": "DEFECT",
            "target_id": "DEF_A_M3_1",
            "decision": "OVERTURN_TO_PUBLIC",
            "reviewer": "复核员-陈慎",
            "reason": "最后一项队责缺陷也改判公共地基",
        },
    )
    resolved = review_last["resolved_additional_charges"][0]
    sample.check(resolved["charge"]["status"] == "REFUNDABLE", "最后队责缺陷改判后已交追加转为可退状态", resolved)
    claim = resolved["refund_claim"]
    sample.check(claim is not None and claim["amount"] == 100 and claim["status"] == "REFUNDABLE", "已交追加形成 100 可退债权", claim)

    meter3_final = sample.get("/api/meters/3")
    final_charge = next(c for c in meter3_final["additional_charges"] if c["id"] == charge1["id"])
    sample.check(final_charge["refundable_amount"] == 100 and final_charge["status"] == "REFUNDABLE", "米3查询显示可退追加", final_charge)
    sample.check(
        all(r["reason"] == "PUBLIC_FOUNDATION" and r["status"] == "OPEN" for r in meter3_final["reopenings"]),
        "公共原因保留重开阻断，但不向任何队记追加",
        meter3_final["reopenings"],
    )
    sample.check(
        all(c["contractor_id"] != "C_A" or c["status"] != "ACTIVE" for c in meter3_final["additional_charges"]),
        "公共改判后不存在对 C_A 的未清追加",
        meter3_final["additional_charges"],
    )

    refunded = sample.post(f"/api/refund-claims/{claim['id']}/settle", {"paid_by": "道路管理方财务"})
    sample.check(refunded["refund_claim"]["status"] == "PAID", "可退债权可登记退款")

    print(f"\n== 完成：{sample.checks} 项检查，失败 {len(sample.failures)} 项 ==")
    return sample


def main() -> int:
    db_dir = Path(tempfile.mkdtemp(prefix="road-trench-sample-"))
    db_path = db_dir / "concurrency.db"
    print(f"[sample] fresh durable database: {db_path}")
    process, base_url = start_server(db_path)
    stderr_tail = ""
    try:
        sample = run_scenario(base_url)
        if sample.failures:
            print("\nFAILED INVARIANTS:")
            for failure in sample.failures:
                print(f" - {failure}")
            return 1
        print("\nSAMPLE OK: concurrency, correction invalidation, revalidation, and guarantee rules verified.")
        print(f"[sample] server database remains at {db_path} (server will be stopped)")
        return 0
    except Exception as exc:
        print(f"\nSAMPLE ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        stderr_tail = stop_server(process)
        if stderr_tail and ("Traceback" in stderr_tail or "ERROR" in stderr_tail):
            print("\n[server stderr tail]\n" + stderr_tail[-4000:], file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
