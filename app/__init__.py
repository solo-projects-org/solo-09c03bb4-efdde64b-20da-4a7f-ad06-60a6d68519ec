"""Flask 入口：页面、示例清单、单清单复算接口与省站总清单换报接口。

服务端不保存勾选状态——每次 /api/compute 都由请求体完整携带清单、勾选表
和不可调阅原档，调用无状态求解器即时重算。

唯一持久化的是省站总清单（见 app/store.py）：换报事务整份替换本批分站、
重新合并并整体校验，失败整批拒收，磁盘上的旧总清单保持可用。网页重启后
通过 /api/master 把当前总清单载入原复算区。
"""

from __future__ import annotations

import json
import os

from flask import Flask, jsonify, render_template, request

from .aggregation import BatchError, parse_batch
from .solver import ManifestError, solve
from .store import MasterStore, StoreError

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_PATH = os.path.join(BASE_DIR, "samples", "sample_manifest.json")
HANDOVER_SAMPLE_DIR = os.path.join(BASE_DIR, "samples")


def _load_sample(name: str):
    with open(os.path.join(HANDOVER_SAMPLE_DIR, name), encoding="utf-8") as fh:
        return json.load(fh)


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    config = config or {}
    app.config.update(config)

    data_path = app.config.get("MASTER_STORE_PATH") or os.environ.get(
        "MASTER_STORE_PATH",
        os.path.join(os.path.dirname(BASE_DIR), "data", "master.json"),
    )
    store = MasterStore(data_path)
    app.extensions["master_store"] = store

    @app.get("/")
    def index():
        return render_template("index.html")

    # ------------------------------------------------------------ 单清单复算
    @app.get("/api/sample")
    def sample_manifest():
        with open(SAMPLE_PATH, encoding="utf-8") as fh:
            return jsonify(json.load(fh))

    @app.post("/api/compute")
    def compute():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or "manifest" not in payload:
            return jsonify({"errors": ["请求体需包含 manifest 字段"]}), 400
        try:
            result = solve(
                payload["manifest"],
                selected_table_ids=payload.get("selected_table_ids") or [],
                inaccessible_archive_ids=payload.get(
                    "inaccessible_archive_ids"
                )
                or [],
            )
        except ManifestError as exc:
            return jsonify({"errors": exc.errors}), 400
        return jsonify(result)

    # ------------------------------------------------------------ 省站总清单
    @app.get("/api/master")
    def get_master():
        try:
            snapshot = store.get()
        except StoreError as exc:
            return jsonify({"errors": [str(exc)]}), 500
        return jsonify(snapshot.to_public())

    @app.post("/api/handover")
    def handover():
        payload = request.get_json(silent=True)
        try:
            submissions = parse_batch(payload)
        except BatchError as exc:
            try:
                version = store.get().version
            except StoreError:
                version = None
            return (
                jsonify(
                    {
                        "status": "rejected",
                        "errors": exc.errors,
                        "version": version,
                        "message": "整批拒收，继续使用原总清单",
                    }
                ),
                400,
            )

        try:
            snapshot = store.apply_batch(submissions)
        except BatchError as exc:
            return (
                jsonify(
                    {
                        "status": "rejected",
                        "errors": exc.errors,
                        "version": exc.version,
                        "message": "整批拒收，继续使用原总清单",
                    }
                ),
                400,
            )
        except StoreError as exc:
            return (
                jsonify(
                    {
                        "status": "rejected",
                        "errors": [str(exc)],
                        "message": "整批拒收，继续使用原总清单",
                    }
                ),
                503,
            )

        return jsonify(
            {
                "status": "accepted",
                "version": snapshot.version,
                "message": f"已换报 {len(submissions)} 个分站并生成新总清单",
                "meta": snapshot.meta,
                "master": snapshot.master,
            }
        )

    @app.get("/api/handover/samples")
    def handover_samples():
        """网页试用样例：首批换报 / 改编号后同批换报 / 会被整批拒收的错误样例。"""
        return jsonify(
            {
                "initial": {
                    "name": "首批换报：青山水站 + 柳溪站",
                    "payload": _load_sample("handover_initial.json"),
                },
                "renumber": {
                    "name": "改编号换报：柳溪站改编号，青山水站同批换引用",
                    "payload": _load_sample("handover_renumber.json"),
                },
                "digest_mismatch": {
                    "name": "错误样例：跨站引用摘要对不上（应整批拒收）",
                    "payload": _load_sample("handover_digest_mismatch.json"),
                },
                "missing_material": {
                    "name": "错误样例：引用了不存在的材料（应整批拒收）",
                    "payload": _load_sample("handover_missing_material.json"),
                },
            }
        )

    return app
