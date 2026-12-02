"""End-to-end verification for the tour multi-batch merge / archive / calibration flow.

Drives the real HTTP API and one direct PostgreSQL connection for retention and
ledger assertions.  Defaults match the documented compose ports (backend 19276,
PostgreSQL 17776 with the compose password); override for a local unpacked
stack:

    E2E_BASE_URL=http://127.0.0.1:19080 \
    E2E_PG_DSN='postgresql://lab@127.0.0.1:15432/lab' \
    /opt/solo2611/python/bin/python scripts/verify_merge_flow.py

The script is a host-side verifier (httpx + psycopg + the backend domain
package for the independent one-fit reference).
"""
import concurrent.futures as cf
import json
import os
import random
import sys
import time
from pathlib import Path

import httpx
import psycopg

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from src.domain.contract import Parameters  # noqa: E402
from src.domain import algorithm  # noqa: E402
from src.domain.fixture import sample_rows  # noqa: E402

BASE = os.getenv("E2E_BASE_URL", "http://127.0.0.1:19276")
PW = os.getenv("DEMO_PASSWORD", "Local-theater-2026!")
PG_DSN = os.getenv("E2E_PG_DSN", "postgresql://lab:local-lab-only@127.0.0.1:17776/lab")
OUT_DIR = Path(os.getenv("E2E_RESULTS_DIR", "/tmp/merge-verify"))
OUT_DIR.mkdir(parents=True, exist_ok=True)

STAMP = time.strftime("%m%d%H%M%S") + "-" + format(random.Random().randrange(16**4), "04x")
results = {"stamp": STAMP, "base": BASE, "checks": []}
_failures = []


def check(name, ok, **detail):
    results["checks"].append({"name": name, "ok": bool(ok), **detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail and not ok else ""))
    if not ok:
        _failures.append(name)


def wait_health(client):
    for _ in range(120):
        try:
            if client.get(f"{BASE}/healthz", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise RuntimeError("API never became healthy")


def login(client, username):
    r = client.post(f"{BASE}/api/auth/login", json={"username": username, "password": PW}, timeout=10)
    assert r.status_code == 200, (username, r.status_code, r.text)
    return r.json()["access_token"]


def make_batch(prefix, seed, counts=None, instrument=None):
    rng = random.Random(seed)
    zone_index = {"front": 0, "center": 1, "rear": 2, "balcony": 3}
    counts = counts or {"front": 24, "center": 22, "rear": 20, "balcony": 18}
    rows = []
    i = 0
    for zone in ("front", "center", "rear", "balcony"):
        for _ in range(counts.get(zone, 0)):
            i += 1
            z = zone_index[zone]
            decay = round(rng.uniform(0.7, 2.25), 3)
            clarity = 13.1 - z * 2.7 - (1.8 + 0.35 * z) * decay + rng.gauss(0.0, 0.58)
            row = {
                "id": f"{prefix}-{i:04d}",
                "seat_zone": zone,
                "decay_s": decay,
                "clarity_db": round(clarity, 3),
            }
            if instrument:
                row["instrument_id"] = instrument
            rows.append(row)
    return rows


def import_dataset(client, headers, name, rows):
    r = client.post(f"{BASE}/api/seat-speech-probes", headers=headers, json={"name": name, "rows": rows}, timeout=60)
    assert r.status_code in (200, 201), (r.status_code, r.text)
    return r.json()["id"]


def submit_run(client, headers, body, key):
    h = {**headers, "Idempotency-Key": key}
    r = client.post(f"{BASE}/api/runs", headers=h, json=body, timeout=30)
    assert r.status_code == 202, (r.status_code, r.text)
    return r.json()


def wait_run(client, headers, run_id, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        d = client.get(f"{BASE}/api/runs/{run_id}", headers=headers, timeout=10).json()
        if d.get("state") in ("succeeded", "failed"):
            return d
        time.sleep(0.4)
    raise RuntimeError(f"run {run_id} did not finish")


def approve(client, headers, run_id, note):
    r = client.put(f"{BASE}/api/runs/{run_id}/review", headers=headers,
                   json={"verdict": "approve", "note": note}, timeout=15)
    assert r.status_code == 200, (r.status_code, r.text)
    return r.json()


def corrected_reference(rows, biases):
    out = []
    for row in rows:
        row = dict(row)
        key = row.get("instrument_id")
        if key in biases:
            row["clarity_db"] = round(float(row["clarity_db"]) + float(biases[key]), 6)
        out.append(row)
    return out


def assert_fit_matches(check_prefix, detail, expected_rows, min_zone=8):
    expected = algorithm.evaluate(expected_rows, Parameters(minimum_zone_size=min_zone))
    rep = detail["report"]
    check(check_prefix + " observation count", rep["observations"] == len(expected_rows),
          got=rep["observations"], expected=len(expected_rows))
    got_base = rep["diagnostics"]["baseline_decay_seconds"]
    exp_base = expected["diagnostics"]["baseline_decay_seconds"]
    check(check_prefix + " pooled median baseline", abs(got_base - exp_base) < 1e-9,
          got=got_base, expected=exp_base)
    for group in ("contrast_coefficients", "interaction_coefficients"):
        for key, value in expected["diagnostics"][group].items():
            got = rep["diagnostics"][group].get(key)
            check(f"{check_prefix} {group}.{key}", got is not None and abs(got - value) < 1e-6,
                  got=got, expected=value)
    exp_by_id = {r["id"]: r for r in expected["records"]}
    got_records = rep["artifact"]["records"]
    check(check_prefix + " artifact row count/order ids",
          len(got_records) == len(expected["records"])
          and [r["id"] for r in got_records] == [r["id"] for r in expected["records"]])
    fields = ("zone_mean_gap_db", "center_vs_front", "rear_vs_front_center", "balcony_vs_floor",
              "center_vs_front_decay", "rear_vs_front_center_decay", "balcony_vs_floor_decay",
              "clarity_residual_db")
    max_diff = 0.0
    review_mismatch = 0
    for gr in got_records:
        er = exp_by_id[gr["id"]]
        for field in fields:
            max_diff = max(max_diff, abs(float(gr[field]) - float(er[field])))
        if bool(gr["review"]) != bool(er["review"]):
            review_mismatch += 1
    check(check_prefix + " zone gaps + interaction columns equal corrected one-fit",
          max_diff < 1e-6, max_diff=max_diff)
    check(check_prefix + " review flags equal reference", review_mismatch == 0, mismatches=review_mismatch)


# ---------------------------------------------------------------------------
wait_health(httpx.Client(timeout=30))
c = httpx.Client(timeout=60)
analyst = login(c, "analyst")
reviewer = login(c, "reviewer")
reader = login(c, "reader")
A = {"Authorization": f"Bearer {analyst}"}
R = {"Authorization": f"Bearer {reviewer}"}
Rd = {"Authorization": f"Bearer {reader}"}

wf = c.get(f"{BASE}/api/workflow", timeout=10).json()
for section in ("merge", "archive", "calibration", "handoff_lifecycle"):
    check(f"workflow advertises {section} contract", section in wf)
openapi = c.get(f"{BASE}/openapi.json", timeout=10).json()
for path in ("/api/calibrations", "/api/runs/{run_id}/recalculate",
             "/api/seat-speech-probes/{dataset_id}/archive"):
    check(f"openapi declares {path}", path in openapi["paths"])
check("unauthenticated calibration read rejected",
      httpx.get(f"{BASE}/api/calibrations", timeout=10).status_code == 401)
check("reader cannot post calibration",
      c.post(f"{BASE}/api/calibrations", headers=Rd,
            json={"instrument_id": "X", "bias_db": 0.1}, timeout=10).status_code == 403)

# ---- Baseline documented flow: seeded demo batch via legacy dataset_id ------
batches = c.get(f"{BASE}/api/seat-speech-probes", headers=A, params={"limit": 100}, timeout=10).json()
demo_ds = next((b for b in batches if b["name"] == "tour-venue-speech-v25.csv"), None)
check("seeded demo batch present", demo_ds is not None, batches=[b["name"] for b in batches])
demo_run = submit_run(c, A, {"dataset_id": demo_ds["id"], "parameters": {"minimum_zone_size": 8}},
                     f"run-{STAMP}-demo-legacy")
demo_run_id = demo_run["id"]
check("legacy run item echoes single dataset_ids", demo_run.get("dataset_ids") == [demo_ds["id"]],
      dataset_ids=demo_run.get("dataset_ids"))
demo_detail = wait_run(c, A, demo_run_id)
check("seeded demo run succeeds on the unchanged Helmert pipeline",
      demo_detail["state"] == "succeeded"
      and demo_detail["report"]["metrics"]["supported_zone_share"] == 1.0,
      state=demo_detail.get("state"), failure=demo_detail.get("failure"),
      share=demo_detail.get("report", {}).get("metrics", {}).get("supported_zone_share"))
demo_ref = algorithm.evaluate(sample_rows(), Parameters(minimum_zone_size=8))
check("demo numerics match the fixed fixture reference",
      abs(demo_detail["report"]["diagnostics"]["baseline_decay_seconds"]
          - demo_ref["diagnostics"]["baseline_decay_seconds"]) < 1e-9
      and abs(demo_detail["report"]["metrics"]["clarity_fit_mae_db"]
              - demo_ref["metrics"]["clarity_fit_mae_db"]) < 1e-6)
approve(c, R, demo_run_id, "E2E 基线回归：种子演示批次走原有 dataset_id 交接流程，结果不变，同意发布。")
demo_rel = c.get(f"{BASE}/api/runs/{demo_run_id}/release/seating-contrasts", headers=Rd,
                 params={"limit": 100}, timeout=20)
check("legacy demo release approved and viewable", demo_rel.status_code == 200
      and demo_rel.json()["total"] == 180, status=demo_rel.status_code, body=demo_rel.text[:200])

db = psycopg.connect(PG_DSN)

# ---- Flagship: archive A, late calibration, mixed archived+active merge ----
rows_a = make_batch(f"tourA-{STAMP}", seed=101, instrument="INST-ARCH")
rows_b = make_batch(f"tourB-{STAMP}", seed=202, instrument="INST-LIVE")
id_a = import_dataset(c, A, f"tour-venue-archived-{STAMP}", rows_a)
id_b = import_dataset(c, A, f"tour-venue-active-{STAMP}", rows_b)
check("two tour batches imported", bool(id_a) and bool(id_b))

ra = c.post(f"{BASE}/api/seat-speech-probes/{id_a}/archive", headers=A, timeout=20)
check("archive archived venue batch", ra.status_code == 200 and ra.json()["state"] == "archived"
      and ra.json()["archived_at"] is not None and ra.json()["preview"] == [],
      status=ra.status_code, body=ra.text[:200])
# Idempotent archive replay.
ra2 = c.post(f"{BASE}/api/seat-speech-probes/{id_a}/archive", headers=A, timeout=20)
check("archive replay stays archived", ra2.status_code == 200 and ra2.json()["state"] == "archived")

cur = db.execute("SELECT state, rows IS NULL AS rows_null, archive_rows IS NOT NULL AS sealed "
                 "FROM datasets WHERE id=%s", (id_a,)).fetchone()
check("SQL: live per-point table purged, sealed basis retained",
      cur is not None and cur[0] == "archived" and cur[1] is True and cur[2] is True, row=cur)
sealed_len = db.execute("SELECT jsonb_array_length(archive_rows) FROM datasets WHERE id=%s", (id_a,)).fetchone()[0]
check("SQL: sealed basis holds every point exactly once", sealed_len == len(rows_a), sealed=sealed_len, n=len(rows_a))

# Late calibration arrives AFTER archive; fixed bias still corrects the venue.
cr = c.post(f"{BASE}/api/calibrations", headers={**A, "Idempotency-Key": f"cal-{STAMP}-arch"},
            json={"instrument_id": "INST-ARCH", "bias_db": 1.35,
                  "record_no": f"CAL-E2E-A-{STAMP}", "note": "晚到的该台固定偏差校准"}, timeout=15)
check("late calibration recorded", cr.status_code == 201 and cr.json()["bias_db"] == 1.35
      and cr.json()["record_no"] == f"CAL-E2E-A-{STAMP}", status=cr.status_code, body=cr.text[:200])
# Alias resource + alias field names.
cr_alias = c.post(f"{BASE}/api/instrument-calibrations", headers=A,
                  json={"device_id": "INST-ALIAS", "clarity_bias_db": 0.25,
                        "calibration_no": f"CAL-E2E-AL-{STAMP}"}, timeout=15)
check("calibration alias path/fields accepted", cr_alias.status_code == 201
      and cr_alias.json()["instrument_id"] == "INST-ALIAS", status=cr_alias.status_code, body=cr_alias.text[:200])
lst = c.get(f"{BASE}/api/calibrations", headers=A, params={"limit": 100}, timeout=10).json()
check("calibration list contains records", lst["total"] >= 2 and any(i["instrument_id"] == "INST-ARCH" for i in lst["items"]))

merge_body = {"dataset_ids": [id_a, id_b], "parameters": {"minimum_zone_size": 8}}
m1 = submit_run(c, A, merge_body, f"run-{STAMP}-merge1")
m1_id = m1["id"]
m1_replay = submit_run(c, A, merge_body, f"run-{STAMP}-merge1")
check("idempotent run key reuses the same run", m1_replay["id"] == m1_id, first=m1_id, replay=m1_replay["id"])
check("run item carries ordered dataset_ids", m1.get("dataset_ids") == [id_a, id_b], dataset_ids=m1.get("dataset_ids"))
m1_detail = wait_run(c, A, m1_id)
check("mixed archived+active merge succeeded", m1_detail["state"] == "succeeded", failure=m1_detail.get("failure"))
m1_report = m1_detail["report"]
check("merge lineage lists both batches once",
      len(m1_report["lineage"]) == 2
      and {b["dataset_id"] for b in m1_report["lineage"]} == {id_a, id_b}
      and [b["row_count"] for b in m1_report["lineage"]] == [len(rows_a), len(rows_b)],
      lineage=m1_report.get("lineage"))
check("archived batch was served from sealed archive basis",
      m1_report["lineage"][0]["source"] == "archive_basis" and m1_report["lineage"][1]["source"] == "live",
      sources=[b["source"] for b in m1_report["lineage"]])
check("basis records the late calibration",
      any(x["instrument_id"] == "INST-ARCH" and abs(x["bias_db"] - 1.35) < 1e-9
          for x in m1_report["basis"]["calibrations_applied"]), basis=m1_report.get("basis"))
expected_m1_rows = corrected_reference(rows_a + rows_b, {"INST-ARCH": 1.35})
assert_fit_matches("M1", m1_detail, expected_m1_rows)

# Approve and read the published handoff.
approve(c, R, m1_id, "E2E 复核：归档与在测批次合批，混响中位数基准与更正原表一次拟合一致，同意交接。")
rel = c.get(f"{BASE}/api/runs/{m1_id}/release/seating-contrasts", headers=Rd,
            params={"mode": "all", "limit": 100}, timeout=20)
check("approved merge release view 200", rel.status_code == 200, status=rel.status_code, body=rel.text[:300])
rel_json = rel.json()
check("release metadata totals every merged point", rel_json["total"] == len(rows_a) + len(rows_b), total=rel_json.get("total"))
check("first page respects limit and pages correctly",
      len(rel_json["items"]) == 100
      and c.get(f"{BASE}/api/runs/{m1_id}/release/seating-contrasts", headers=Rd,
                params={"mode": "all", "limit": 100, "offset": 100}, timeout=20).json()["items"]
      and len(c.get(f"{BASE}/api/runs/{m1_id}/release/seating-contrasts", headers=Rd,
                    params={"mode": "all", "limit": 100, "offset": 100}, timeout=20).json()["items"])
      == len(rows_a) + len(rows_b) - 100)
check("release group totals cover four zones",
      set(rel_json["group_totals"].keys()) == {"front", "center", "rear", "balcony"},
      groups=rel_json["group_totals"])
man = c.get(f"{BASE}/api/runs/{m1_id}/release", headers=Rd, timeout=15)
check("release manifest carries composite input sha and lineage",
      man.status_code == 200 and len(man.json()["dataset_sha256"]) == 64 and len(man.json()["lineage"]) == 2,
      status=man.status_code)
csv_r = c.get(f"{BASE}/api/runs/{m1_id}/release.csv", headers=Rd, timeout=20)
check("release.csv downloads merged artifact", csv_r.status_code == 200 and b"zone_mean_gap_db" in csv_r.content)

# ---- Stale handoff: old approved fit, then a late correction supersedes it ---
rows_c = make_batch(f"tourC-{STAMP}", seed=303, instrument="INST-OLD")
rows_d = make_batch(f"tourD-{STAMP}", seed=404, instrument="INST-LIVE2")
id_c = import_dataset(c, A, f"tour-old-corrected-{STAMP}", rows_c)
id_d = import_dataset(c, A, f"tour-active-d-{STAMP}", rows_d)
rold = submit_run(c, A, {"dataset_ids": [id_c, id_d], "parameters": {"minimum_zone_size": 8}},
                 f"run-{STAMP}-old")
rold_id = rold["id"]
rold_detail = wait_run(c, A, rold_id)
check("old fit succeeded before correction", rold_detail["state"] == "succeeded", failure=rold_detail.get("failure"))
approve(c, R, rold_id, "E2E 复核：补正前的旧合批拟合先完成审核并交接。")
check("old release available before correction",
      c.get(f"{BASE}/api/runs/{rold_id}/release", headers=Rd, timeout=15).status_code == 200)

cc = c.post(f"{BASE}/api/calibrations", headers={**A, "Idempotency-Key": f"cal-{STAMP}-old"},
            json={"instrument_id": "INST-OLD", "bias_db": -2.0,
                  "record_no": f"CAL-E2E-OLD-{STAMP}", "note": "晚到校准：旧台固定偏差 -2.0 dB"}, timeout=15)
check("correction for old-run instrument recorded", cc.status_code == 201, status=cc.status_code, body=cc.text[:200])

old_after = c.get(f"{BASE}/api/runs/{rold_id}", headers=Rd, timeout=15).json()
check("old run still readable by original id with frozen basis",
      old_after["state"] == "succeeded" and old_after["report"]["artifact"]["records"]
      and old_after.get("superseded_at") is not None,
      superseded=old_after.get("superseded_at"))
for path, label in (
    (f"/api/runs/{rold_id}/release", "release manifest"),
    (f"/api/runs/{rold_id}/release.csv", "release.csv"),
    (f"/api/runs/{rold_id}/release/seating-contrasts", "seating contrasts"),
):
    r = c.get(f"{BASE}{path}", headers=Rd, timeout=15)
    check(f"old fit stops new handoffs: {label} -> 409 handoff_superseded",
          r.status_code == 409 and r.json().get("code") == "handoff_superseded",
          status=r.status_code, code=r.text[:160])
# The old run already carries a final approval; a conflicting review is rejected.
rr = c.put(f"{BASE}/api/runs/{rold_id}/review", headers=R,
           json={"verdict": "reject", "note": "补正生效后旧拟合停止新交接，需重算后再审核。"}, timeout=15)
check("conflicting review on finalized old run rejected",
      rr.status_code == 409 and rr.json().get("code") == "review_finalized",
      status=rr.status_code, body=rr.text[:160])

# Recalculation via the dedicated endpoint, then approval restores handoff.
rc = c.post(f"{BASE}/api/runs/{rold_id}/recalculate", headers={**A, "Idempotency-Key": f"recalc-{STAMP}"},
            json={}, timeout=20)
check("recalculate queues a new run", rc.status_code == 202 and rc.json()["id"] != rold_id
      and rc.json().get("dataset_ids") == [id_c, id_d], status=rc.status_code, body=rc.text[:200])
rnew_id = rc.json()["id"]
rnew_detail = wait_run(c, A, rnew_id)
check("recalculated run succeeded", rnew_detail["state"] == "succeeded", failure=rnew_detail.get("failure"))
check("recalculated basis applies the late bias",
      any(x["instrument_id"] == "INST-OLD" and abs(x["bias_db"] - (-2.0)) < 1e-9
          for x in rnew_detail["report"]["basis"]["calibrations_applied"]),
      basis=rnew_detail["report"].get("basis"))
expected_new_rows = corrected_reference(rows_c + rows_d, {"INST-OLD": -2.0})
assert_fit_matches("RNEW", rnew_detail, expected_new_rows)
approve(c, R, rnew_id, "E2E 复核：按晚到校准补正后重算的合批拟合一致，批准恢复交接。")
rn_rel = c.get(f"{BASE}/api/runs/{rnew_id}/release/seating-contrasts", headers=Rd,
               params={"limit": 100}, timeout=20)
check("recalculated approved release restored (200)", rn_rel.status_code == 200,
      status=rn_rel.status_code, body=rn_rel.text[:200])
check("recalculated release numbers follow corrected fit",
      rn_rel.json()["total"] == len(rows_c) + len(rows_d))
old_rel_still = c.get(f"{BASE}/api/runs/{rold_id}/release", headers=Rd, timeout=15)
check("original old run release remains closed after recalculation approval",
      old_rel_still.status_code == 409 and old_rel_still.json()["code"] == "handoff_superseded",
      status=old_rel_still.status_code)

# An un-reviewed successful fit whose instrument gets a late correction cannot
# be approved into a new handoff; it must be recalculated first.
rows_e = make_batch(f"tourE-{STAMP}", seed=606, instrument="INST-SUP")
id_e = import_dataset(c, A, f"tour-superseded-unreviewed-{STAMP}", rows_e)
rsup = submit_run(c, A, {"dataset_ids": [id_e], "parameters": {"minimum_zone_size": 8}},
                 f"run-{STAMP}-sup")
rsup_id = rsup["id"]
rsup_detail = wait_run(c, A, rsup_id)
check("unreviewed fit succeeded", rsup_detail["state"] == "succeeded", failure=rsup_detail.get("failure"))
csp = c.post(f"{BASE}/api/calibrations", headers={**A, "Idempotency-Key": f"cal-{STAMP}-sup"},
             json={"instrument_id": "INST-SUP", "bias_db": 0.75,
                   "record_no": f"CAL-E2E-SUP-{STAMP}"}, timeout=15)
check("correction superseding unreviewed run recorded", csp.status_code == 201, status=csp.status_code)
rapp = c.put(f"{BASE}/api/runs/{rsup_id}/review", headers=R,
             json={"verdict": "approve", "note": "尝试审核已被补正取代但尚未重算的旧拟合。"}, timeout=15)
check("approving a superseded un-reviewed run blocked with run_superseded",
      rapp.status_code == 409 and rapp.json().get("code") == "run_superseded",
      status=rapp.status_code, body=rapp.text[:200])
rsup_release = c.get(f"{BASE}/api/runs/{rsup_id}/release", headers=Rd, timeout=15)
check("superseded un-reviewed run has no release", rsup_release.status_code == 409,
      status=rsup_release.status_code)

# ---- Concurrency: archive and merge retrieval race; each batch counted once --
conc_rows = [make_batch(f"P{k}-{STAMP}", seed=500 + k,
                        counts={"front": 12, "center": 12, "rear": 12},
                        instrument=f"INST-P{k}") for k in range(6)]
conc_ids = [import_dataset(c, A, f"tour-conc-{k}-{STAMP}", conc_rows[k]) for k in range(6)]


def archive_one(did):
    with httpx.Client(timeout=30) as cc:
        r = cc.post(f"{BASE}/api/seat-speech-probes/{did}/archive", headers=A, timeout=30)
        return r.status_code


def merge_one(k):
    with httpx.Client(timeout=60) as cc:
        body = {"dataset_ids": conc_ids, "parameters": {"minimum_zone_size": 8}}
        r = cc.post(f"{BASE}/api/runs", headers={**A, "Idempotency-Key": f"run-{STAMP}-conc-{k}"},
                    json=body, timeout=30)
        assert r.status_code == 202, (r.status_code, r.text)
        rid = r.json()["id"]
        detail = wait_run(cc, A, rid)
        return rid, detail


with cf.ThreadPoolExecutor(max_workers=12) as ex:
    archive_futures = [ex.submit(archive_one, did) for did in conc_ids]
    merge_futures = [ex.submit(merge_one, k) for k in range(6)]
    archive_statuses = [f.result() for f in archive_futures]
    merge_results = [f.result() for f in merge_futures]

check("all six concurrent archives succeeded", all(s == 200 for s in archive_statuses), statuses=archive_statuses)
conc_run_ids = []
for k, (rid, detail) in enumerate(merge_results):
    conc_run_ids.append(rid)
    ok = (detail["state"] == "succeeded"
          and detail["report"]["observations"] == 6 * 36
          and len(detail["report"]["lineage"]) == 6
          and sorted(b["dataset_id"] for b in detail["report"]["lineage"]) == sorted(conc_ids)
          and all(b["row_count"] == 36 for b in detail["report"]["lineage"]))
    check(f"concurrent merge {k} counts every batch fully once", ok,
          state=detail["state"], obs=detail.get("report", {}).get("observations"),
          lineage=len(detail.get("report", {}).get("lineage", [])) if detail.get("report") else None,
          failure=detail.get("failure"))

ledger_count = db.execute(
    "SELECT count(*) FROM run_batches WHERE run_id = ANY(%s)", (conc_run_ids,),
).fetchone()[0]
check("SQL: 6 concurrent merges x 6 batches = 36 unique ledger rows", ledger_count == 36, count=ledger_count)
archived_flags = db.execute(
    "SELECT count(*) FROM datasets WHERE id = ANY(%s) AND state='archived' AND rows IS NULL", (conc_ids,),
).fetchone()[0]
check("SQL: all raced batches ended archived with live rows purged", archived_flags == 6, count=archived_flags)
dup_ledger = db.execute(
    "SELECT run_id, dataset_id, count(*) FROM run_batches WHERE run_id = ANY(%s) "
    "GROUP BY run_id, dataset_id HAVING count(*) > 1", (conc_run_ids,),
).fetchall()
check("SQL: no duplicate (run, batch) inclusion", dup_ledger == [], duplicates=dup_ledger)

# ---- Final audit trail -------------------------------------------------------
audit_rows = db.execute(
    "SELECT action, count(*) FROM audit_events WHERE action IN "
    "('dataset.archived','calibration.recorded','run.recalculation_queued','run.succeeded') "
    "GROUP BY action ORDER BY action",
).fetchall()
results["audit"] = {action: count for action, count in audit_rows}
check("audit trail records archive/calibration/recalculation/success",
      results["audit"].get("dataset.archived", 0) >= 7
      and results["audit"].get("calibration.recorded", 0) >= 3
      and results["audit"].get("run.recalculation_queued", 0) >= 1,
      audit=results["audit"])

demo_final = c.get(f"{BASE}/api/runs/{demo_run_id}/release", headers=Rd, timeout=15)
check("seeded demo handoff unaffected by later instrument corrections",
      demo_final.status_code == 200, status=demo_final.status_code)

db.close()

passed = sum(1 for c_ in results["checks"] if c_["ok"])
results["passed"] = passed
results["total"] = len(results["checks"])
results["failed_checks"] = _failures
(OUT_DIR / "merge_flow_results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"\n{passed}/{len(results['checks'])} checks passed; results -> {OUT_DIR/'merge_flow_results.json'}")
if _failures:
    print("FAILED:", _failures)
    sys.exit(1)
print("ALL MERGE/FLOW CHECKS PASSED")
