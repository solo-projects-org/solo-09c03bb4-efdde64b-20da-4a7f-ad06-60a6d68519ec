"""月度库容表交接：复算可行性与最小原档集合求解。

本模块是无状态纯函数模块：
- 不缓存任何一次计算的结果，可调阅范围变化后调用方重新传入新范围，
  得到的就是按新范围重算的结果，不会沿用旧清单；
- 复算依据必须能追溯到 *可调阅原档*（archive 节点）。
  表与表之间互相引用形成闭环、却没有任何一条链路落到原档的，
  固定点传播时永远不会被标记为可复算。

清单节点两类：
- archive：原档，是否可复算只取决于它是否在可调阅范围内；
- table：复算表/中间表，含若干备选方案（options），每个方案的
  requires 是“必须同时具备”的材料清单（AND 语义），材料可以是
  原档或其他中间表。任一方案全部材料可满足，该表即可复算。
"""

from __future__ import annotations

from itertools import combinations
from typing import Any

MAX_ARCHIVES = 14


class ManifestError(ValueError):
    """清单校验失败，errors 为全部问题的列表。"""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


# --------------------------------------------------------------------------- #
# 清单校验
# --------------------------------------------------------------------------- #
def validate_manifest(manifest: Any) -> list[dict]:
    """校验并规范化清单。失败时抛出 ManifestError（含全部错误）。"""
    errors: list[str] = []
    if not isinstance(manifest, dict):
        raise ManifestError(["清单必须是 JSON 对象"])

    items = manifest.get("items")
    if not isinstance(items, list) or not items:
        raise ManifestError(["items 必须是非空数组"])

    normalized: list[dict] = []
    seen_ids: set[str] = set()
    archive_count = 0

    for i, item in enumerate(items):
        prefix = f"items[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} 必须是对象")
            continue

        iid = item.get("id")
        if not isinstance(iid, str) or not iid.strip():
            errors.append(f"{prefix}.id 必须是非空字符串")
            continue
        if iid in seen_ids:
            errors.append(f"id 重复：{iid}")
            continue
        seen_ids.add(iid)

        itype = item.get("type")
        if itype not in ("archive", "table"):
            errors.append(f"节点 {iid} 的 type 必须是 archive 或 table")
            continue

        node: dict[str, Any] = {
            "id": iid,
            "name": str(item.get("name") or iid),
            "type": itype,
            "note": str(item.get("note") or ""),
        }

        if itype == "archive":
            archive_count += 1
            normalized.append(node)
            continue

        opts = item.get("options")
        if not isinstance(opts, list) or not opts:
            errors.append(f"表 {iid} 的 options 必须是非空数组")
            continue

        norm_opts: list[dict] = []
        for j, opt in enumerate(opts):
            if not isinstance(opt, dict):
                errors.append(f"表 {iid} options[{j}] 必须是对象")
                continue
            requires = opt.get("requires")
            if (
                not isinstance(requires, list)
                or not requires
                or not all(isinstance(r, str) and r.strip() for r in requires)
            ):
                errors.append(
                    f"表 {iid} options[{j}].requires 必须是非空字符串数组"
                )
                continue
            norm_opts.append(
                {
                    "name": str(opt.get("name") or f"方案{j + 1}"),
                    "requires": list(requires),
                }
            )
        if norm_opts:
            node["options"] = norm_opts
            normalized.append(node)

    if archive_count > MAX_ARCHIVES:
        errors.append(f"原档数量为 {archive_count}，超过上限 {MAX_ARCHIVES} 份")

    ids = {n["id"] for n in normalized}
    for n in normalized:
        if n["type"] != "table":
            continue
        for opt in n["options"]:
            for ref in opt["requires"]:
                if ref not in ids:
                    errors.append(
                        f"表 {n['id']} 的方案「{opt['name']}」引用了不存在的 id：{ref}"
                    )

    if errors:
        raise ManifestError(errors)
    return normalized


# --------------------------------------------------------------------------- #
# 固定点传播：在给定可调阅原档集合下，求所有可复算节点
# --------------------------------------------------------------------------- #
def _coverable_set(
    nodes: list[dict], available_archives: set[str]
) -> set[str]:
    """布尔固定点传播。

    - 原档可满足 等价于 它在可调阅集合内；
    - 表可满足 等价于 存在一个方案，其全部 requires 都已可满足；
    - 反复传播直到不再变化。纯循环引用（无任何原档落点）的表
      永远不会被标记，符合“只靠互相引用不算能复算”的要求。
    """
    cover = set(available_archives)
    changed = True
    while changed:
        changed = False
        for n in nodes:
            if n["type"] != "table" or n["id"] in cover:
                continue
            for opt in n["options"]:
                if all(r in cover for r in opt["requires"]):
                    cover.add(n["id"])
                    changed = True
                    break
    return cover


def _feasible_options(node: dict, cover: set[str]) -> list[dict]:
    return [
        opt for opt in node["options"] if all(r in cover for r in opt["requires"])
    ]


def _reaches(
    node_id: str,
    targets: set[str],
    by_id: dict[str, dict],
    cover: set[str],
    seen: frozenset,
) -> bool:
    """node_id 的某条可行材料链是否会经过 targets 中的节点（用于识别绕环）。"""
    if node_id in seen:
        return False
    node = by_id.get(node_id)
    if node is None or node["type"] != "table":
        return False
    seen = seen | {node_id}
    for opt in _feasible_options(node, cover):
        for ref in opt["requires"]:
            if ref in targets or _reaches(ref, targets, by_id, cover, seen):
                return True
    return False


def _pick_option(
    node: dict,
    cover: set[str],
    by_id: dict[str, dict],
    on_path: set[str],
) -> dict | None:
    """在可行方案中选最优，保证展示的材料链尽量直接落地：
    1) 不绕回当前展开路径上的节点（无环优先）；
    2) 依赖的中间表数量更少（更贴近原档）；
    3) 保持清单中的方案顺序，结果确定可复现。
    """
    feasible = _feasible_options(node, cover)
    if not feasible:
        return None

    def rank(opt: dict) -> tuple:
        circular = _reaches(node["id"], on_path, by_id, cover, frozenset()) or any(
            r in on_path for r in opt["requires"]
        )
        table_refs = sum(
            1 for r in opt["requires"] if by_id.get(r, {}).get("type") == "table"
        )
        return (1 if circular else 0, table_refs, node["options"].index(opt))

    return min(feasible, key=rank)


# --------------------------------------------------------------------------- #
# 材料树重建（分层材料）
# --------------------------------------------------------------------------- #
def _build_tree(
    node_id: str,
    by_id: dict[str, dict],
    cover: set[str],
    on_path: set[str],
) -> dict:
    node = by_id[node_id]
    if node["type"] == "archive":
        return {"kind": "archive", "id": node["id"], "name": node["name"]}

    if node_id in on_path:
        # 可复算节点之间若走到环上，用引用节点截断，避免无限递归。
        return {"kind": "ref", "id": node["id"], "name": node["name"]}

    opt = _pick_option(node, cover, by_id, on_path)
    assert opt is not None, f"可复算表 {node_id} 理应存在可行方案"
    children = [
        _build_tree(r, by_id, cover, on_path | {node_id})
        for r in opt["requires"]
    ]
    return {
        "kind": "table",
        "id": node["id"],
        "name": node["name"],
        "option": opt["name"],
        "requires": children,
    }


def _collect_archives(tree: dict, sink: list[str]) -> None:
    if tree["kind"] == "archive":
        if tree["id"] not in sink:
            sink.append(tree["id"])
        return
    if tree["kind"] == "ref":
        return
    for child in tree["requires"]:
        _collect_archives(child, sink)


# --------------------------------------------------------------------------- #
# 受阻原因
# --------------------------------------------------------------------------- #
def _blocking_reasons(
    node: dict,
    by_id: dict[str, dict],
    accessible: set[str],
    cover: set[str],
    on_path: set[str],
) -> list[dict]:
    blocked = []
    for opt in node["options"]:
        reasons: list[str] = []
        for ref in opt["requires"]:
            ref_node = by_id[ref]
            if ref_node["type"] == "archive":
                if ref not in accessible:
                    reasons.append(
                        f"原档「{ref_node['name']}」（{ref}）暂不可调阅"
                    )
                continue
            if ref in cover:
                continue
            if ref in on_path:
                reasons.append(
                    f"中间表「{ref_node['name']}」（{ref}）与当前表循环引用，"
                    "互相引用不能作为复算依据"
                )
                continue
            sub = _blocking_reasons(
                ref_node, by_id, accessible, cover, on_path | {node["id"]}
            )
            first = (
                sub[0]["reasons"][0]
                if sub and sub[0]["reasons"]
                else "缺少可调阅原档支撑"
            )
            reasons.append(
                f"中间表「{ref_node['name']}」（{ref}）本身无法复算：{first}"
            )
        if reasons:
            blocked.append({"option": opt["name"], "reasons": reasons})
    return blocked


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #
def solve(
    manifest: dict,
    selected_table_ids: list[str] | None = None,
    inaccessible_archive_ids: list[str] | None = None,
) -> dict:
    """按当前勾选范围计算交接复算方案。

    每次调用独立计算，不保留任何历史范围或历史结果。
    """
    nodes = validate_manifest(manifest)
    by_id = {n["id"]: n for n in nodes}
    archives = [n for n in nodes if n["type"] == "archive"]
    tables = [n for n in nodes if n["type"] == "table"]

    errors: list[str] = []
    selected = list(selected_table_ids or [])
    inaccessible = list(inaccessible_archive_ids or [])

    for sid in selected:
        if sid not in by_id or by_id[sid]["type"] != "table":
            errors.append(f"勾选交接的表不存在：{sid}")
    for aid in inaccessible:
        if aid not in by_id or by_id[aid]["type"] != "archive":
            errors.append(f"标记不可调阅的原档不存在：{aid}")
    if errors:
        raise ManifestError(errors)

    targets = [by_id[sid] for sid in selected] if selected else tables
    accessible_ids = [
        a["id"] for a in archives if a["id"] not in set(inaccessible)
    ]
    accessible_set = set(accessible_ids)

    # 1) 在“全部可调阅原档”下先区分可复算 / 不可复算
    full_cover = _coverable_set(nodes, accessible_set)
    ok_targets = [t for t in targets if t["id"] in full_cover]
    bad_targets = [t for t in targets if t["id"] not in full_cover]

    # 2) 在可调阅原档中枚举基数最小的子集，使全部可复算目标同时成立。
    #    原档上限 14，最多 2^14=16384 个子集；combinations 按清单顺序
    #    以字典序产出，同基数下取第一个可行子集，结果确定可复现。
    min_subset: set[str] = set()
    for k in range(len(accessible_ids) + 1):
        hit = False
        for combo in combinations(range(len(accessible_ids)), k):
            trial = {accessible_ids[i] for i in combo}
            cover = _coverable_set(nodes, trial)
            if all(t["id"] in cover for t in ok_targets):
                min_subset = trial
                hit = True
                break
        if hit:
            break

    # 3) 用最小子集重算固定点，重建每表方案与分层材料树
    cover = _coverable_set(nodes, min_subset)
    recomputable = []
    usage: dict[str, list[str]] = {aid: [] for aid in min_subset}
    for t in ok_targets:
        tree = _build_tree(t["id"], by_id, cover, set())
        supporting: list[str] = []
        _collect_archives(tree, supporting)
        for aid in supporting:
            usage.setdefault(aid, []).append(t["id"])
        recomputable.append(
            {
                "id": t["id"],
                "name": t["name"],
                "option": tree["option"],
                "tree": tree,
                "supporting_archives": [
                    {"id": aid, "name": by_id[aid]["name"]} for aid in supporting
                ],
            }
        )

    not_recomputable = []
    for t in bad_targets:
        not_recomputable.append(
            {
                "id": t["id"],
                "name": t["name"],
                "blocked_options": _blocking_reasons(
                    t, by_id, accessible_set, full_cover, set()
                ),
            }
        )

    return {
        "manifest_name": str(manifest.get("name") or "未命名清单"),
        "archive_total": len(archives),
        "archive_limit": MAX_ARCHIVES,
        "accessible_archives": [
            {"id": a["id"], "name": a["name"], "note": a["note"]}
            for a in archives
            if a["id"] in accessible_set
        ],
        "inaccessible_archives": [
            {"id": a["id"], "name": a["name"], "note": a["note"]}
            for a in archives
            if a["id"] not in accessible_set
        ],
        "selected_table_ids": [t["id"] for t in targets],
        "recomputable": recomputable,
        "not_recomputable": not_recomputable,
        "minimum_archives": [
            {"id": aid, "name": by_id[aid]["name"], "note": by_id[aid]["note"]}
            for aid in accessible_ids
            if aid in min_subset
        ],
        "minimum_archive_count": len(min_subset),
        "archive_usage": [
            {
                "id": aid,
                "name": by_id[aid]["name"],
                "used_by": usage.get(aid, []),
            }
            for aid in sorted(min_subset, key=accessible_ids.index)
        ],
    }
