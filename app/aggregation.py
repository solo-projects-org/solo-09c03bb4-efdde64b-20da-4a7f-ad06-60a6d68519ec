"""省站总清单换报：分站清单校验、跨站引用解析与按 SHA-256 归并原档。

换报语义
--------
- 一次换报（batch）携带一个或多个分站的完整清单，**整份替换**这些分站；
  batch 里没有出现的分站保持原样。
- 分站内部材料编号（id）只在本站有效；方案引用本站材料直接写编号字符串，
  引用外站材料写成对象 ``{"station": "LXS", "id": "A_DAILY", "sha256": "..."}``。
  引用外站**原档**必须填写预期 SHA-256，用于核对目标原档。
- 合并时原档**只按相同的 SHA-256** 归并；没有登记 SHA-256 的原档不参与归并。
  归并后的总清单材料编号统一为 ``分站号:站内编号``，同组原档取编号字典序
  最小者作为归并后的编号，所有方案的 requires 都改写成总清单编号。
- 换报先在内存里合并并跑一遍原有清单校验，任何材料找不到、摘要不符或总清单
  校验失败都会抛 :class:`BatchError`，调用方据此整批拒收、保留原总清单。
"""

from __future__ import annotations

import re
from typing import Any

from .solver import MAX_ARCHIVES, ManifestError, validate_manifest

_STATION_RE = re.compile(r"^[^\s:]+$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class BatchError(ValueError):
    """整批换报被拒收，errors 为全部原因；version 为拒收时总清单版本。"""

    def __init__(self, errors: list[str], version: int | None = None):
        super().__init__("; ".join(errors))
        self.errors = errors
        self.version = version


# --------------------------------------------------------------------------- #
# 单个分站清单的校验与规范化
# --------------------------------------------------------------------------- #
def _check_station_code(code: Any) -> str | None:
    if not isinstance(code, str) or not code:
        return None
    if not _STATION_RE.match(code):
        return None
    return code


def _normalize_sha(value: Any, where: str, errors: list[str]) -> str | None:
    """校验并小写化 SHA-256；未填写返回 None。"""
    if value is None:
        return None
    if not isinstance(value, str) or not _SHA256_RE.match(value):
        errors.append(f"{where} 必须是 64 位十六进制字符串")
        return None
    return value.lower()


def _normalize_ref(
    raw: Any, station: str, where: str, errors: list[str]
) -> dict | None:
    if isinstance(raw, str):
        if not raw:
            errors.append(f"{where} 的引用不能为空字符串")
            return None
        if ":" in raw:
            errors.append(
                f"{where} 的引用「{raw}」含站号分隔符；引用外站材料请使用"
                '对象写法 {"station": "...", "id": "...", "sha256": "..."}'
            )
            return None
        return {"station": station, "id": raw}
    if not isinstance(raw, dict):
        errors.append(f"{where} 的引用必须是本站编号字符串或跨站引用对象")
        return None

    ref_station = raw.get("station")
    ref_id = raw.get("id")
    if not isinstance(ref_station, str) or not _STATION_RE.match(ref_station):
        errors.append(f"{where} 的引用对象 station 必须是合法分站号")
        return None
    if not isinstance(ref_id, str) or not ref_id:
        errors.append(f"{where} 的引用对象 id 必须是非空字符串")
        return None
    ref: dict[str, Any] = {"station": ref_station, "id": ref_id}
    sha = _normalize_sha(raw.get("sha256"), f"{where} 的引用对象 sha256", errors)
    if sha is not None:
        ref["sha256"] = sha
    return ref


def _normalize_station(
    raw: Any, where: str, errors: list[str]
) -> tuple[str, dict] | None:
    if not isinstance(raw, dict):
        errors.append(f"{where} 必须是对象")
        return None

    code = _check_station_code(raw.get("station"))
    if code is None:
        errors.append(f"{where}.station 必须是非空且不含空白/冒号的分站号")
        return None

    name = raw.get("name")
    if name is not None and not isinstance(name, str):
        errors.append(f"{where}.name 必须是字符串")
        return None
    station_name = name or code

    items = raw.get("items")
    if not isinstance(items, list) or not items:
        errors.append(f"分站 {code} 的 items 必须是非空数组")
        return None

    normalized: list[dict] = []
    seen_ids: set[str] = set()
    for i, item in enumerate(items):
        prefix = f"分站 {code} items[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} 必须是对象")
            continue

        iid = item.get("id")
        if not isinstance(iid, str) or not iid:
            errors.append(f"{prefix}.id 必须是非空字符串")
            continue
        if ":" in iid:
            errors.append(f"分站 {code} 的材料编号「{iid}」不能含冒号")
            continue
        if iid in seen_ids:
            errors.append(f"分站 {code} 的 id 重复：{iid}")
            continue
        seen_ids.add(iid)

        itype = item.get("type")
        if itype not in ("archive", "table"):
            errors.append(f"分站 {code} 的材料 {iid} type 必须是 archive 或 table")
            continue

        node: dict[str, Any] = {
            "id": iid,
            "name": str(item.get("name") or iid),
            "type": itype,
            "note": str(item.get("note") or ""),
        }

        if itype == "archive":
            sha = _normalize_sha(
                item.get("sha256"), f"分站 {code} 原档 {iid} 的 sha256", errors
            )
            if sha is not None:
                node["sha256"] = sha
            normalized.append(node)
            continue

        opts = item.get("options")
        if not isinstance(opts, list) or not opts:
            errors.append(f"分站 {code} 的表 {iid} 的 options 必须是非空数组")
            continue

        norm_opts: list[dict] = []
        for j, opt in enumerate(opts):
            opt_prefix = f"分站 {code} 表 {iid} options[{j}]"
            if not isinstance(opt, dict):
                errors.append(f"{opt_prefix} 必须是对象")
                continue
            requires = opt.get("requires")
            if not isinstance(requires, list) or not requires:
                errors.append(f"{opt_prefix}.requires 必须是非空数组")
                continue
            norm_requires: list[dict] = []
            for k, raw_ref in enumerate(requires):
                ref = _normalize_ref(
                    raw_ref, code, f"{opt_prefix}.requires[{k}]", errors
                )
                if ref is not None:
                    norm_requires.append(ref)
            norm_opts.append(
                {
                    "name": str(opt.get("name") or f"方案{j + 1}"),
                    "requires": norm_requires,
                }
            )
        if norm_opts:
            node["options"] = norm_opts
            normalized.append(node)

    # 本站引用必须落在本站材料上；外站引用留到合并时按当前总清单解析。
    local_ids = {node["id"] for node in normalized}
    for node in normalized:
        if node["type"] != "table":
            continue
        for opt in node["options"]:
            for ref in opt["requires"]:
                if ref["station"] == code and ref["id"] not in local_ids:
                    errors.append(
                        f"分站 {code} 的表 {node['id']} 方案「{opt['name']}」"
                        f"引用了本站不存在的材料：{ref['id']}"
                    )

    return code, {"name": station_name, "items": normalized}


def parse_batch(payload: Any) -> list[tuple[str, dict]]:
    """校验一次换报，返回 ``[(分站号, 规范化分站清单), ...]``。"""
    if not isinstance(payload, dict):
        raise BatchError(["换报内容必须是 JSON 对象"])

    if isinstance(payload.get("stations"), list):
        stations = payload["stations"]
    elif isinstance(payload.get("station"), str) and "items" in payload:
        # 也接受单站清单直接作为一份换报：{"station": "...", "items": [...]}
        stations = [payload]
    else:
        raise BatchError(
            [
                '换报内容需含 stations 数组；也可直接给单站清单 '
                '{"station": "...", "items": [...]}'
            ]
        )

    if not stations:
        raise BatchError(["stations 必须是非空数组（一次至少换报一个分站）"])

    errors: list[str] = []
    submissions: list[tuple[str, dict]] = []
    seen_codes: set[str] = set()

    for i, raw in enumerate(stations):
        parsed = _normalize_station(raw, f"stations[{i}]", errors)
        if parsed is None:
            continue
        code, state = parsed
        if code in seen_codes:
            errors.append(f"同一批次里分站号重复：{code}")
            continue
        seen_codes.add(code)
        submissions.append((code, state))

    if errors:
        raise BatchError(errors)
    return submissions


# --------------------------------------------------------------------------- #
# 合并总清单
# --------------------------------------------------------------------------- #
def _digest_error_message(
    station: str,
    table: str,
    option: str,
    target: str,
    expected: str | None,
    actual: str | None,
) -> str:
    where = f"分站 {station} 表 {table} 方案「{option}」引用 {target}"
    if expected is None:
        return f"{where}：引用外站原档必须填写预期 SHA-256"
    if actual is None:
        return f"{where}：目标原档未登记 SHA-256，无法核对预期摘要"
    return (
        f"{where}：摘要对不上（填写 {expected}，实际 {actual}），"
        "可能引用了错误的材料"
    )


def build_master(
    stations: dict[str, dict],
) -> tuple[dict, dict]:
    """把全部分站清单合并成总清单，并返回 (总清单, 统计信息)。

    所有跨站引用都按 *合并后的* 分站清单解析，因此改编号的分站和引用方
    放在同一批换报里可以一起生效。任何问题抛 :class:`BatchError`。
    """
    errors: list[str] = []
    ordered_codes = sorted(stations)

    # 材料主编号 分站号:站内编号
    material_ids: dict[tuple[str, str], str] = {}
    for code in ordered_codes:
        for item in stations[code]["items"]:
            material_ids[(code, item["id"])] = f"{code}:{item['id']}"

    # 原档归并：有摘要的按摘要分组；无摘要的各自独立（不臆测相同）。
    archive_groups: dict[tuple, list[tuple[str, str, dict]]] = {}
    for code in ordered_codes:
        for item in stations[code]["items"]:
            if item["type"] != "archive":
                continue
            mid = material_ids[(code, item["id"])]
            sha = item.get("sha256")
            key = ("sha256", sha) if sha is not None else ("single", mid)
            archive_groups.setdefault(key, []).append((mid, code, item))

    # 同组取编号字典序最小者作为归并后的总清单编号。
    archive_master_id: dict[tuple[str, str], str] = {}
    for members in archive_groups.values():
        canonical = min(member[0] for member in members)
        for mid, code, item in members:
            archive_master_id[(code, item["id"])] = canonical

    # 解析每张表每个方案的全部引用，改写为总清单编号。
    master_tables: list[dict] = []
    for code in ordered_codes:
        station = stations[code]
        for item in station["items"]:
            if item["type"] != "table":
                continue
            table_id = material_ids[(code, item["id"])]
            master_options: list[dict] = []
            for opt in item["options"]:
                requires: list[str] = []
                for ref in opt["requires"]:
                    ref_station = ref["station"]
                    ref_id = ref["id"]
                    target_mid = f"{ref_station}:{ref_id}"
                    if ref_station not in stations:
                        errors.append(
                            f"分站 {code} 表 {item['id']} 方案「{opt['name']}」"
                            f"引用了不存在的分站：{ref_station}"
                        )
                        continue
                    target = next(
                        (
                            node
                            for node in stations[ref_station]["items"]
                            if node["id"] == ref_id
                        ),
                        None,
                    )
                    if target is None:
                        errors.append(
                            f"分站 {code} 表 {item['id']} 方案「{opt['name']}」"
                            f"引用的材料不存在：{target_mid}"
                        )
                        continue

                    expected = ref.get("sha256")
                    if target["type"] == "archive":
                        actual = target.get("sha256")
                        external = ref_station != code
                        if external or expected is not None:
                            if expected is None or expected != actual:
                                errors.append(
                                    _digest_error_message(
                                        code,
                                        item["id"],
                                        opt["name"],
                                        target_mid,
                                        expected,
                                        actual,
                                    )
                                )
                                continue
                        requires.append(archive_master_id[(ref_station, ref_id)])
                    else:
                        if expected is not None:
                            errors.append(
                                f"分站 {code} 表 {item['id']} 方案「{opt['name']}」"
                                f"引用表材料 {target_mid} 时不应填写 SHA-256"
                            )
                            continue
                        requires.append(target_mid)
                # 两份同源原档归并后，同一方案里可能出现重复编号；AND 语义下
                # 重复没有意义，按出现顺序去重，材料树也更干净。
                requires = list(dict.fromkeys(requires))
                master_options.append(
                    {"name": opt["name"], "requires": requires}
                )
            master_tables.append(
                {
                    "id": table_id,
                    "type": "table",
                    "name": item["name"],
                    "note": item.get("note", ""),
                    "options": master_options,
                }
            )

    # 归一后的原档节点：每个归并组一个。
    master_archives: list[dict] = []
    merged_archives: list[dict] = []
    for key, members in archive_groups.items():
        members_sorted = sorted(members, key=lambda member: member[0])
        canonical_mid, canonical_code, canonical_item = members_sorted[0]
        node = {
            "id": canonical_mid,
            "type": "archive",
            "name": canonical_item["name"],
            "note": canonical_item.get("note", ""),
        }
        sha = canonical_item.get("sha256")
        if sha is not None:
            node["sha256"] = sha
        master_archives.append(node)
        if len(members_sorted) > 1:
            merged_archives.append(
                {
                    "master_id": canonical_mid,
                    "sha256": sha,
                    "sources": [
                        {
                            "station": code,
                            "id": item["id"],
                            "name": item["name"],
                        }
                        for _mid, code, item in members_sorted
                    ],
                }
            )

    master_archives.sort(key=lambda node: node["id"])
    master_tables.sort(key=lambda node: node["id"])
    master: dict[str, Any] = {
        "name": f"省站月度复算总清单（{len(stations)} 个分站）",
        "items": master_archives + master_tables,
    }

    # 引用问题先报，避免再叠加由它派生的悬空引用/空方案噪音。
    if errors:
        raise BatchError(errors)

    # 最终以原有单清单校验为准：重复编号、悬空引用、原档上限等任一项不过都拒收。
    try:
        validate_manifest(master)
    except ManifestError as exc:
        raise BatchError(
            [f"总清单未通过原校验：{message}" for message in exc.errors]
        ) from None

    station_summaries = []
    for code in ordered_codes:
        items = stations[code]["items"]
        station_summaries.append(
            {
                "station": code,
                "name": stations[code]["name"],
                "material_count": len(items),
                "archive_count": sum(1 for n in items if n["type"] == "archive"),
                "table_count": sum(1 for n in items if n["type"] == "table"),
            }
        )

    archive_count = sum(1 for n in master["items"] if n["type"] == "archive")
    table_count = len(master_tables)
    meta = {
        "station_count": len(stations),
        "stations": station_summaries,
        "material_count": archive_count + table_count,
        "archive_count": archive_count,
        "table_count": table_count,
        "archive_limit": MAX_ARCHIVES,
        "merged_archives": merged_archives,
    }
    return master, meta
