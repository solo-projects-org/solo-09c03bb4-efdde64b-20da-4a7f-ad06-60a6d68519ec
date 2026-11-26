"""省站换报：跨站引用、SHA-256 归并、整批拒收、持久化与并发测试。"""

from __future__ import annotations

import copy
import json
import os
import threading

import pytest

from app import create_app
from app.aggregation import BatchError, build_master, parse_batch

SAMPLES = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "app",
    "samples",
)


def load_sample(name):
    with open(os.path.join(SAMPLES, name), encoding="utf-8") as fh:
        return json.load(fh)


def initial_stations():
    return dict(parse_batch(load_sample("handover_initial.json")))


def sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture()
def store_path(tmp_path):
    return str(tmp_path / "master.json")


@pytest.fixture()
def client(store_path):
    app = create_app({"MASTER_STORE_PATH": store_path})
    app.testing = True
    return app.test_client()


# ---------------------------------------------------------------- 跨站引用解析
def test_external_reference_resolves_to_master_id():
    stations = initial_stations()
    master, meta = build_master(stations)
    rain = next(n for n in master["items"] if n["id"] == "QSH:T_MONTH_RAIN")
    assert rain["options"][0]["requires"] == ["XJK:A_RAIN", "LXS:A_INFLOW"]
    assert meta["archive_count"] == 7


def test_missing_external_station_rejected():
    stations = initial_stations()
    stations["QSH"]["items"].append(
        {
            "id": "T_BAD_STATION",
            "type": "table",
            "name": "t",
            "options": [
                {
                    "name": "o",
                    "requires": [
                        {"station": "NOPE", "id": "A_X", "sha256": sha("x")}
                    ],
                }
            ],
        }
    )
    with pytest.raises(BatchError) as exc:
        build_master(stations)
    assert any("不存在的分站：NOPE" in e for e in exc.value.errors)


def test_missing_external_material_rejected():
    stations = initial_stations()
    stations["QSH"]["items"].append(
        {
            "id": "T_BAD_MAT",
            "type": "table",
            "name": "t",
            "options": [
                {
                    "name": "o",
                    "requires": [
                        {"station": "XJK", "id": "A_NOPE", "sha256": sha("x")}
                    ],
                }
            ],
        }
    )
    with pytest.raises(BatchError) as exc:
        build_master(stations)
    assert any("引用的材料不存在：XJK:A_NOPE" in e for e in exc.value.errors)


def test_external_archive_requires_expected_sha():
    stations = initial_stations()
    stations["QSH"]["items"].append(
        {
            "id": "T_NO_SHA",
            "type": "table",
            "name": "t",
            "options": [
                {
                    "name": "o",
                    "requires": [{"station": "XJK", "id": "A_RAIN"}],
                }
            ],
        }
    )
    with pytest.raises(BatchError) as exc:
        build_master(stations)
    assert any("必须填写预期 SHA-256" in e for e in exc.value.errors)


def test_external_archive_digest_mismatch_rejected():
    stations = initial_stations()
    stations["QSH"]["items"].append(
        {
            "id": "T_BAD_SHA",
            "type": "table",
            "name": "t",
            "options": [
                {
                    "name": "o",
                    "requires": [
                        {"station": "XJK", "id": "A_RAIN", "sha256": sha("wrong")}
                    ],
                }
            ],
        }
    )
    with pytest.raises(BatchError) as exc:
        build_master(stations)
    assert any("摘要对不上" in e for e in exc.value.errors)


def test_expected_sha_must_be_64_hex():
    with pytest.raises(BatchError) as exc:
        parse_batch(
            {
                "stations": [
                    {
                        "station": "QSH",
                        "items": [
                            {
                                "id": "T_BAD_SHA",
                                "type": "table",
                                "name": "t",
                                "options": [
                                    {
                                        "name": "o",
                                        "requires": [
                                            {
                                                "station": "LXS",
                                                "id": "A_INFLOW",
                                                "sha256": "abcd",
                                            }
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ]
            }
        )
    assert any("64 位十六进制" in e for e in exc.value.errors)


# ---------------------------------------------------------------- SHA-256 归并
def test_archives_merged_only_by_same_sha():
    stations = initial_stations()
    master, meta = build_master(stations)
    merged = meta["merged_archives"]
    assert len(merged) == 1
    assert merged[0]["master_id"] == "LXS:A_INFLOW"
    assert {s["station"] for s in merged[0]["sources"]} == {"QSH", "LXS"}
    # 两份同源原档在总清单里只留一个节点
    archive_ids = {n["id"] for n in master["items"] if n["type"] == "archive"}
    assert "QSH:A_INFLOW" not in archive_ids
    assert "LXS:A_INFLOW" in archive_ids


def test_archives_without_sha_are_never_merged():
    stations = {
        "A": {
            "name": "A",
            "items": [
                {"id": "X", "type": "archive", "name": "x"},
                {"id": "T", "type": "table", "name": "t", "options": [
                    {"name": "o", "requires": ["X"]}
                ]},
            ],
        },
        "B": {
            "name": "B",
            "items": [
                {"id": "X", "type": "archive", "name": "x"},
            ],
        },
    }
    master, meta = build_master(dict(parse_batch({"stations": [
        {"station": code, **state} for code, state in stations.items()
    ]})))
    assert meta["merged_archives"] == []
    assert meta["archive_count"] == 2


def test_all_options_rewritten_to_master_ids():
    stations = {
        "A": {
            "name": "A",
            "items": [
                {"id": "RAW", "type": "archive", "name": "raw", "sha256": sha("raw")},
                {"id": "T1", "type": "table", "name": "t1", "options": [
                    {"name": "o", "requires": ["RAW"]}
                ]},
            ],
        },
        "B": {
            "name": "B",
            "items": [
                {"id": "SRC", "type": "archive", "name": "src", "sha256": sha("raw")},
                {"id": "T2", "type": "table", "name": "t2", "options": [
                    {"name": "o", "requires": [
                        {"station": "A", "id": "T1"},
                        {"station": "A", "id": "RAW", "sha256": sha("raw")},
                    ]}
                ]},
            ],
        },
    }
    normalized = dict(parse_batch({"stations": [
        {"station": code, **state} for code, state in stations.items()
    ]}))
    master, _meta = build_master(normalized)
    t2 = next(n for n in master["items"] if n["id"] == "B:T2")
    assert t2["options"][0]["requires"] == ["A:T1", "A:RAW"]
    archive_ids = {n["id"] for n in master["items"] if n["type"] == "archive"}
    assert archive_ids == {"A:RAW"}


# ---------------------------------------------------------------- 分站清单校验
def test_station_local_dangling_ref_rejected():
    payload = {
        "stations": [
            {
                "station": "S1",
                "items": [
                    {"id": "T", "type": "table", "name": "t", "options": [
                        {"name": "o", "requires": ["MISSING"]}
                    ]},
                ],
            }
        ]
    }
    with pytest.raises(BatchError) as exc:
        parse_batch(payload)
    assert any("本站不存在的材料" in e for e in exc.value.errors)


def test_station_ids_with_colon_rejected():
    payload = {
        "stations": [
            {
                "station": "S1",
                "items": [{"id": "A:X", "type": "archive", "name": "a"}],
            }
        ]
    }
    with pytest.raises(BatchError) as exc:
        parse_batch(payload)
    assert any("不能含冒号" in e for e in exc.value.errors)


def test_duplicate_station_in_batch_rejected():
    payload = {
        "stations": [
            {"station": "S1", "items": [{"id": "A", "type": "archive", "name": "a"}]},
            {"station": "S1", "items": [{"id": "A", "type": "archive", "name": "a"}]},
        ]
    }
    with pytest.raises(BatchError) as exc:
        parse_batch(payload)
    assert any("分站号重复" in e for e in exc.value.errors)


def test_master_archive_limit_enforced():
    stations = {
        f"S{i}": {
            "name": f"S{i}",
            "items": [
                {
                    "id": "A",
                    "type": "archive",
                    "name": "a",
                    "sha256": sha(f"a{i}"),
                }
            ],
        }
        for i in range(15)
    }
    with pytest.raises(BatchError) as exc:
        build_master(stations)
    assert any("超过上限" in e for e in exc.value.errors)


def test_renumber_and_referrer_in_same_batch():
    stations = initial_stations()
    stations.update(dict(parse_batch(load_sample("handover_renumber.json"))))
    master, meta = build_master(stations)
    rain = next(n for n in master["items"] if n["id"] == "QSH:T_MONTH_RAIN")
    assert "LXS:INFLOW_RAW" in rain["options"][0]["requires"]
    assert "LXS:A_INFLOW" not in {
        n["id"] for n in master["items"] if n["type"] == "archive"
    }


def test_renumber_without_referrer_batch_rejected():
    # 基线：青山站外站引用柳溪站原档 A_INFLOW。
    stations = initial_stations()
    stations["QSH"]["items"].append(
        {
            "id": "T_EXT_REF",
            "type": "table",
            "name": "经柳溪入库流量复算",
            "options": [
                {
                    "name": "柳溪原档",
                    "requires": [
                        {
                            "station": "LXS",
                            "id": "A_INFLOW",
                            "sha256": sha("inflow"),
                        }
                    ],
                }
            ],
        }
    )
    stations["LXS"]["items"][0]["sha256"] = sha("inflow")
    base, _ = build_master(stations)

    # 只换报柳溪站并把原档改名，青山站仍在引用旧编号 → 整批拒收。
    only_lxs = dict(
        parse_batch(
            {"stations": [{
                "station": "LXS",
                "name": "柳溪",
                "items": [
                    {"id": "INFLOW_RAW", "type": "archive", "name": "inflow",
                     "sha256": sha("inflow")},
                ],
            }]}
        )
    )
    stations.update(only_lxs)
    with pytest.raises(BatchError) as exc:
        build_master(stations)
    assert any("LXS:A_INFLOW" in e for e in exc.value.errors)


# ---------------------------------------------------------------- 持久化与整批拒收
def test_handover_commit_and_load(client):
    resp = client.post("/api/handover", json=load_sample("handover_initial.json"))
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "accepted"
    assert data["version"] == 1
    assert data["meta"]["archive_count"] == 7

    master = client.get("/api/master").get_json()
    assert master["version"] == 1
    assert master["has_master"] is True
    assert {n["id"] for n in master["master"]["items"]} >= {"LXS:A_INFLOW"}


def test_handover_rejection_keeps_previous_master(client):
    client.post("/api/handover", json=load_sample("handover_initial.json"))
    before = client.get("/api/master").get_json()
    resp = client.post(
        "/api/handover", json=load_sample("handover_digest_mismatch.json")
    )
    assert resp.status_code == 400
    data = resp.get_json()
    assert data["status"] == "rejected"
    assert data["version"] == 1
    after = client.get("/api/master").get_json()
    assert after["version"] == 1
    assert after["master"] == before["master"]


def test_handover_partial_station_not_disturbed(client):
    client.post("/api/handover", json=load_sample("handover_initial.json"))
    # 只换报青山水站：柳溪、西江口保持原样
    payload = {
        "stations": [
            {
                "station": "QSH",
                "name": "青山水文站（修订）",
                "items": [
                    {"id": "A_WL", "type": "archive", "name": "水位", "sha256": sha("wl")},
                    {"id": "T", "type": "table", "name": "t", "options": [
                        {"name": "o", "requires": ["A_WL"]}
                    ]},
                ],
            }
        ]
    }
    resp = client.post("/api/handover", json=payload)
    assert resp.status_code == 200
    meta = resp.get_json()["meta"]
    assert {s["station"] for s in meta["stations"]} == {"QSH", "LXS", "XJK"}
    # 柳溪站引用关系仍在，且青山水站旧材料已被整份替换
    master = resp.get_json()["master"]
    ids = {n["id"] for n in master["items"]}
    assert "LXS:T_BALANCE" in ids
    assert "QSH:A_DAILY" not in ids


def test_rejected_batch_does_not_touch_store(client):
    resp = client.post(
        "/api/handover", json=load_sample("handover_missing_material.json")
    )
    assert resp.status_code == 400
    master = client.get("/api/master").get_json()
    assert master["version"] == 0
    assert master["has_master"] is False


def test_master_reload_after_restart(store_path):
    app1 = create_app({"MASTER_STORE_PATH": store_path})
    app1.testing = True
    c1 = app1.test_client()
    c1.post("/api/handover", json=load_sample("handover_initial.json"))

    # 新进程/新实例：只读 URL 即可重新载入当前总清单
    app2 = create_app({"MASTER_STORE_PATH": store_path})
    app2.testing = True
    c2 = app2.test_client()
    data = c2.get("/api/master").get_json()
    assert data["version"] == 1
    assert data["master"]["items"]

    # 载入原复算区后可照常计算
    resp = c2.post(
        "/api/compute",
        json={
            "manifest": data["master"],
            "selected_table_ids": ["QSH:T_MONTH_RAIN"],
        },
    )
    assert resp.status_code == 200
    r = resp.get_json()
    assert [t["id"] for t in r["recomputable"]] == ["QSH:T_MONTH_RAIN"]
    assert r["minimum_archive_count"] == 2


def test_compute_single_manifest_still_works(client):
    sample = client.get("/api/sample").get_json()
    resp = client.post("/api/compute", json={"manifest": sample})
    assert resp.status_code == 200


def test_concurrent_batches_do_not_overwrite_unreported_stations(store_path):
    """两个线程并发换报不同分站，两批都必须保留对方分站。"""
    # 先建立三站基线
    setup = create_app({"MASTER_STORE_PATH": store_path})
    setup.testing = True
    setup.test_client().post(
        "/api/handover", json=load_sample("handover_initial.json")
    )

    barrier = threading.Barrier(2)
    results = {}

    def submit(code, name_tag):
        app = create_app({"MASTER_STORE_PATH": store_path})
        app.testing = True
        c = app.test_client()
        payload = {
            "stations": [
                {
                    "station": code,
                    "name": f"{code}-{name_tag}",
                    "items": [
                        # 本批只动这两个材料，且不引用任何外站
                        {
                            "id": "A_LOCAL",
                            "type": "archive",
                            "name": f"{code} local",
                            "sha256": sha(f"{code}-{name_tag}"),
                        },
                        {
                            "id": "T_LOCAL",
                            "type": "table",
                            "name": "local table",
                            "options": [
                                {"name": "o", "requires": ["A_LOCAL"]}
                            ],
                        },
                    ],
                }
            ]
        }
        try:
            barrier.wait(timeout=5)
            results[code] = c.post("/api/handover", json=payload)
        except Exception as exc:  # pragma: no cover
            results[code] = exc

    threads = [
        threading.Thread(target=submit, args=("AAA", "one")),
        threading.Thread(target=submit, args=("ZZZ", "two")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    for code, resp in results.items():
        assert hasattr(resp, "status_code"), results
        assert resp.status_code == 200, (code, resp.get_json())

    final = create_app({"MASTER_STORE_PATH": store_path}).test_client()
    data = final.get("/api/master").get_json()
    stations = {s["station"] for s in data["meta"]["stations"]}
    # 基线三站 + 两批各换报一站，四站都在（AAA/ZZZ 原本不存在）
    assert stations == {"QSH", "LXS", "XJK", "AAA", "ZZZ"}
    # 青山水站未被两批覆盖，旧材料仍在
    ids = {n["id"] for n in data["master"]["items"]}
    assert "QSH:A_DAILY" in ids
    assert "AAA:T_LOCAL" in ids
    assert "ZZZ:T_LOCAL" in ids
    assert data["version"] == 3


def test_invalid_batch_while_concurrent_keeps_master_valid(store_path):
    """并发中一批失败，另一批成功，最终总清单不含失效引用。"""
    setup = create_app({"MASTER_STORE_PATH": store_path})
    setup.testing = True
    setup.test_client().post(
        "/api/handover", json=load_sample("handover_initial.json")
    )

    barrier = threading.Barrier(2)
    responses = {}

    def good():
        c = create_app({"MASTER_STORE_PATH": store_path}).test_client()
        payload = {
            "stations": [
                {
                    "station": "XJK",
                    "name": "西江口（成功）",
                    "items": [
                        {"id": "A_RAIN", "type": "archive",
                         "name": "雨量（摘要保持不变）",
                         "sha256": "41f3b8aab08b7a2255a467bc716afe743b98af1a5f75606d431886e32933a33e"},
                        {"id": "T", "type": "table", "name": "t", "options": [
                            {"name": "o", "requires": ["A_RAIN"]}
                        ]},
                    ],
                }
            ]
        }
        barrier.wait(timeout=5)
        responses["good"] = c.post("/api/handover", json=payload)

    def bad():
        c = create_app({"MASTER_STORE_PATH": store_path}).test_client()
        barrier.wait(timeout=5)
        responses["bad"] = c.post(
            "/api/handover", json=load_sample("handover_digest_mismatch.json")
        )

    threads = [threading.Thread(target=good), threading.Thread(target=bad)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert responses["good"].status_code == 200
    assert responses["bad"].status_code == 400
    data = create_app({"MASTER_STORE_PATH": store_path}).test_client().get(
        "/api/master"
    ).get_json()
    # 总清单仍然可被原校验接受
    from app.solver import solve

    result = solve(data["master"])
    assert result["manifest_name"]
    # 且不含被拒批的材料
    ids = {n["id"] for n in data["master"]["items"]}
    assert "XJK:A_RAIN" in ids


def test_samples_endpoint(client):
    data = client.get("/api/handover/samples").get_json()
    assert set(data) == {"initial", "renumber", "digest_mismatch", "missing_material"}
    for item in data.values():
        assert item["payload"]["stations"]
