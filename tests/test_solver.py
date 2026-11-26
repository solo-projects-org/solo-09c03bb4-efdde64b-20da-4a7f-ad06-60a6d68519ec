"""求解器单元测试与 Flask 接口测试。

运行：
    /workspace/.venv/bin/python -m pytest -q
"""

from __future__ import annotations

import json
import os

import pytest

from app import create_app
from app.solver import MAX_ARCHIVES, ManifestError, solve

SAMPLE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "app",
    "samples",
    "sample_manifest.json",
)


@pytest.fixture()
def manifest():
    with open(SAMPLE, encoding="utf-8") as fh:
        return json.load(fh)


def by_id(result, items, target_id):
    return next(x for x in items if x["id"] == target_id)


# ---------------------------------------------------------------- 清单校验
def test_validate_rejects_non_object():
    with pytest.raises(ManifestError) as exc:
        solve([])
    assert any("JSON 对象" in e for e in exc.value.errors)


def test_validate_rejects_duplicate_and_unknown_ref():
    bad = {
        "items": [
            {"id": "A1", "type": "archive", "name": "a"},
            {"id": "A1", "type": "archive", "name": "b"},
            {
                "id": "T1",
                "type": "table",
                "name": "t",
                "options": [{"name": "o", "requires": ["MISSING"]}],
            },
        ]
    }
    with pytest.raises(ManifestError) as exc:
        solve(bad)
    msg = " ".join(exc.value.errors)
    assert "id 重复" in msg
    assert "不存在的 id" in msg


def test_validate_archive_limit():
    items = [
        {"id": f"A{i}", "type": "archive", "name": f"a{i}"}
        for i in range(MAX_ARCHIVES + 1)
    ]
    with pytest.raises(ManifestError) as exc:
        solve({"items": items})
    assert any(f"超过上限 {MAX_ARCHIVES}" in e for e in exc.value.errors)


def test_validate_empty_requires_and_options():
    bad = {
        "items": [
            {"id": "A1", "type": "archive", "name": "a"},
            {"id": "T1", "type": "table", "name": "t", "options": []},
            {
                "id": "T2",
                "type": "table",
                "name": "t2",
                "options": [{"name": "o", "requires": []}],
            },
        ]
    }
    with pytest.raises(ManifestError) as exc:
        solve(bad)
    assert len(exc.value.errors) >= 2


# ---------------------------------------------------------------- 固定点传播
def test_circular_reference_alone_is_not_recomputable(manifest):
    # T_CYC_B 只有一个依赖 T_CYC_A 的方案；T_CYC_A 另有可落地原档的方案，
    # 因此 A 可复算，而 B 仅靠互相引用——在旧曲线不可调阅不影响 B 的前提下，
    # B 应能通过 A 的可落地方案成立；这里构造纯环验证“纯互相引用”失败。
    pure_cycle = {
        "items": [
            {"id": "A1", "type": "archive", "name": "a"},
            {
                "id": "X",
                "type": "table",
                "name": "x",
                "options": [{"name": "o", "requires": ["Y"]}],
            },
            {
                "id": "Y",
                "type": "table",
                "name": "y",
                "options": [{"name": "o", "requires": ["X"]}],
            },
        ]
    }
    r = solve(pure_cycle, selected_table_ids=["X", "Y"])
    assert {t["id"] for t in r["not_recomputable"]} == {"X", "Y"}
    assert r["recomputable"] == []
    assert r["minimum_archives"] == []
    # 受阻原因应点明循环引用
    x = by_id(None, r["not_recomputable"], "X")
    assert any("循环引用" in reason for o in x["blocked_options"] for reason in o["reasons"])


def test_cycle_breaks_when_one_node_has_archive_option(manifest):
    # 示例清单里 T_CYC_A 有原档方案，A 成立后 B 通过引用 A 也成立
    r = solve(manifest, selected_table_ids=["T_CYC_A", "T_CYC_B"])
    ids = {t["id"] for t in r["recomputable"]}
    assert {"T_CYC_A", "T_CYC_B"} <= ids
    a = by_id(None, r["recomputable"], "T_CYC_A")
    assert a["option"] == "改用水位记录与现行曲线"
    assert {x["id"] for x in r["minimum_archives"]} == {"A_WL", "A_CURVE"}


# ---------------------------------------------------------------- 最小原档集合
def test_minimum_archives_prefers_cheapest_option(manifest):
    # T_MONTH_V 三个方案：A_DAILY（1 份）/ T_DAILY_CALC（2 份）/ 平衡（4 份）
    r = solve(manifest, selected_table_ids=["T_MONTH_V"])
    t = by_id(None, r["recomputable"], "T_MONTH_V")
    assert t["option"] == "逐日库容明细原档汇总"
    assert {a["id"] for a in r["minimum_archives"]} == {"A_DAILY"}
    assert r["minimum_archive_count"] == 1


def test_shared_archives_counted_once(manifest):
    # 同时交接两张表：A_DAILY 被两表共用，最少集合应只出现一次
    r = solve(
        manifest,
        selected_table_ids=["T_MONTH_V", "T_MONTH_MAXMIN"],
    )
    ids = [a["id"] for a in r["minimum_archives"]]
    assert sorted(ids) == ["A_DAILY"]
    assert r["minimum_archive_count"] == 1
    # 用量表说明该原档支撑了两张表
    usage = by_id(None, r["archive_usage"], "A_DAILY")
    assert sorted(usage["used_by"]) == ["T_MONTH_MAXMIN", "T_MONTH_V"]


def test_minimum_set_union_when_no_sharing(manifest):
    # T_MONTH_RAIN 走 A_RAIN + T_BALANCE(A_INFLOW,A_OUTFLOW,A_GATE)；
    # T_MONTH_V 可选 A_DAILY（+1 份，共 5）或水量平衡路径（与 T_BALANCE
    # 共用三流量档，仅多 A_WL，共 5）。全局枚举应选出 5 份的最小集合，
    # 且更倾向共用中间表材料的平衡路径。
    r = solve(
        manifest,
        selected_table_ids=["T_MONTH_V", "T_MONTH_RAIN"],
    )
    ids = {a["id"] for a in r["minimum_archives"]}
    assert r["minimum_archive_count"] == 5
    assert ids == {"A_WL", "A_RAIN", "A_INFLOW", "A_OUTFLOW", "A_GATE"}
    t = by_id(None, r["recomputable"], "T_MONTH_V")
    assert t["option"] == "水量平衡核算后反推"


def test_fallback_option_when_archive_inaccessible(manifest):
    # A_DAILY 不可调阅后，T_MONTH_V 应回退到重算方案（A_WL + A_CURVE）
    r = solve(
        manifest,
        selected_table_ids=["T_MONTH_V"],
        inaccessible_archive_ids=["A_DAILY"],
    )
    t = by_id(None, r["recomputable"], "T_MONTH_V")
    assert t["option"] == "重算逐日库容后汇总"
    assert {a["id"] for a in r["minimum_archives"]} == {"A_WL", "A_CURVE"}


def test_not_recomputable_when_all_options_blocked(manifest):
    # T_OLD 仅依赖旧曲线 A_CURVE_OLD；该原档不可调阅 → 无法复算
    r = solve(
        manifest,
        selected_table_ids=["T_OLD"],
        inaccessible_archive_ids=["A_CURVE_OLD"],
    )
    assert r["recomputable"] == []
    bad = by_id(None, r["not_recomputable"], "T_OLD")
    assert any("A_CURVE_OLD" in reason for o in bad["blocked_options"] for reason in o["reasons"])
    assert r["minimum_archives"] == []


# ---------------------------------------------------------------- 范围变化重算
def test_recompute_on_scope_change_keeps_no_stale_result(manifest):
    # 第一次：全部可调阅，最小集合 1 份
    r1 = solve(manifest, selected_table_ids=["T_MONTH_V"])
    assert r1["minimum_archive_count"] == 1
    # 第二次：新范围（A_DAILY、A_WL 均不可调阅），独立重算，不沿用第一次
    r2 = solve(
        manifest,
        selected_table_ids=["T_MONTH_V"],
        inaccessible_archive_ids=["A_DAILY", "A_WL"],
    )
    # 三方案：A_DAILY 不可调阅；重算方案缺 A_WL；平衡方案也缺 A_WL
    assert r2["recomputable"] == []
    assert by_id(None, r2["not_recomputable"], "T_MONTH_V")
    assert r2["minimum_archives"] == []
    # 恢复 A_WL 但 A_DAILY 仍不可调阅 → 平衡方案（A_WL+三流量档）可行
    r3 = solve(
        manifest,
        selected_table_ids=["T_MONTH_V"],
        inaccessible_archive_ids=["A_DAILY"],
    )
    assert r3["minimum_archive_count"] >= 2


def test_layered_tree_traces_to_archives(manifest):
    r = solve(
        manifest,
        selected_table_ids=["T_MONTH_RAIN"],
    )
    t = by_id(None, r["recomputable"], "T_MONTH_RAIN")
    # 树顶层是表，下一层应含中间表 T_BALANCE 与原档 A_RAIN
    top_ids = {c["id"] for c in t["tree"]["requires"]}
    assert top_ids == {"A_RAIN", "T_BALANCE"}
    balance = next(c for c in t["tree"]["requires"] if c["id"] == "T_BALANCE")
    leaf_ids = {c["id"] for c in balance["requires"]}
    assert leaf_ids == {"A_INFLOW", "A_OUTFLOW", "A_GATE"}
    # 追溯到的支撑原档与树叶子一致
    assert {a["id"] for a in t["supporting_archives"]} == {
        "A_RAIN",
        "A_INFLOW",
        "A_OUTFLOW",
        "A_GATE",
    }


def test_default_selection_is_all_tables(manifest):
    r = solve(manifest)
    table_count = sum(1 for n in manifest["items"] if n["type"] == "table")
    assert len(r["selected_table_ids"]) == table_count
    assert len(r["recomputable"]) + len(r["not_recomputable"]) == table_count


def test_invalid_selected_ids_rejected(manifest):
    with pytest.raises(ManifestError):
        solve(manifest, selected_table_ids=["NOPE"])
    with pytest.raises(ManifestError):
        solve(manifest, inaccessible_archive_ids=["T_MONTH_V"])


def test_deterministic_minimum_subset_order(manifest):
    r1 = solve(manifest, selected_table_ids=["T_MONTH_V", "T_MONTH_RAIN"])
    r2 = solve(manifest, selected_table_ids=["T_MONTH_V", "T_MONTH_RAIN"])
    assert [a["id"] for a in r1["minimum_archives"]] == [
        a["id"] for a in r2["minimum_archives"]
    ]


# ---------------------------------------------------------------- Flask 接口
@pytest.fixture()
def client():
    app = create_app()
    app.testing = True
    return app.test_client()


def test_index_and_sample(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "月度库容表".encode() in page.data
    sample = client.get("/api/sample")
    assert sample.status_code == 200
    assert sample.get_json()["items"]


def test_compute_api_ok(client, manifest):
    resp = client.post(
        "/api/compute",
        json={
            "manifest": manifest,
            "selected_table_ids": ["T_MONTH_V"],
            "inaccessible_archive_ids": [],
        },
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["minimum_archive_count"] == 1
    assert data["minimum_archives"][0]["id"] == "A_DAILY"


def test_compute_api_bad_manifest(client):
    resp = client.post("/api/compute", json={"manifest": {"items": []}})
    assert resp.status_code == 400
    assert "errors" in resp.get_json()


def test_compute_api_scope_change_roundtrip(client, manifest):
    resp1 = client.post(
        "/api/compute",
        json={"manifest": manifest, "selected_table_ids": ["T_OLD"]},
    )
    # 示例默认 A_CURVE_OLD 仍在“可调阅”范围内（只是 note 提示封存），
    # 显式将其设为不可调阅后应立即变为无法复算
    resp2 = client.post(
        "/api/compute",
        json={
            "manifest": manifest,
            "selected_table_ids": ["T_OLD"],
            "inaccessible_archive_ids": ["A_CURVE_OLD"],
        },
    )
    d1, d2 = resp1.get_json(), resp2.get_json()
    assert {t["id"] for t in d1["recomputable"]} == {"T_OLD"}
    assert d2["recomputable"] == []
    assert d2["not_recomputable"][0]["id"] == "T_OLD"


def test_compute_api_missing_manifest(client):
    resp = client.post("/api/compute", json={})
    assert resp.status_code == 400
