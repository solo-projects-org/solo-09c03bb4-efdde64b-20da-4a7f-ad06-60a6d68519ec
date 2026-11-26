"""Flask 入口：页面、示例清单与 /api/compute 计算接口。

服务端不保存任何清单或勾选状态——每次 /api/compute 都由请求体完整
携带清单、勾选表和不可调阅原档，调用无状态求解器即时重算。
前端任意勾选变化都会重新发起请求，因此不会沿用旧清单的结果。
"""

from __future__ import annotations

import json
import os

from flask import Flask, jsonify, render_template, request

from .solver import ManifestError, solve

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_PATH = os.path.join(BASE_DIR, "samples", "sample_manifest.json")


def create_app() -> Flask:
    app = Flask(__name__)

    @app.get("/")
    def index():
        return render_template("index.html")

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

    return app
