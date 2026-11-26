# 月度库容表交接 · 复算可行性分析 + 省站总清单换报（Flask）

水文数仓月度库容表交接辅助工具。分两部分能力：

1. **复算可行性分析**（原有）：上传单份 JSON 清单（原档 + 复算表/中间表 +
   各表备选复算方案），勾选待交接表与暂不可调阅原档，系统判定每张表能否复算、
   给出最少原档清单、采用方案、各层材料树和受阻原因。
2. **省站总清单换报**（新增）：省站把各分站月度复算清单汇成一份总清单。网页
   可上传一份换报 JSON，**整份替换**一个或多个分站的清单，本批未报的分站照旧；
   跨站引用按站号 + 编号解析、原档按 SHA-256 归并；任何问题整批拒收、继续使用
   原总清单；总清单落盘持久化，重启后仍可载入复算区。

## 运行方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:5000
```

总清单保存在 Compose 命名卷 `handover-data`（容器内 `/data/master.json`），
容器重启后仍可载入。

### 本地直接运行

```bash
python -m venv .venv
. . .venv/bin/activate
pip install -r requirements.txt
python wsgi.py            # 开发服务器，:5000
# 或
gunicorn --bind 0.0.0.0:5000 wsgi:app
```

本机运行时总清单默认写入项目下的 `data/master.json`（可用环境变量
`MASTER_STORE_PATH` 指定）。

打开页面后：

- 「首批换报样例」先建三站总清单（青山水站 QSH、柳溪站 LXS、西江口站 XJK）；
- 「改编号同批换报样例」把柳溪站原档 A_INFLOW 改名为 INFLOW_RAW，同时把
  青山水站改为引用新编号（同批换报一起生效）；
- 「错误样例：摘要不符」「错误样例：材料缺失」演示整批拒收，原总清单版本不变；
- 「载入当前总清单到复算区」把总清单放进下方原有复算区，照常勾选、复算。

「载入可试示例清单」仍是原来的单站点示例，单份清单上传流程不受换报影响。

## 换报 JSON 格式

```json
{
  "stations": [
    {
      "station": "QSH",
      "name": "青山水文站",
      "items": [
        {"id": "A_WL", "type": "archive", "name": "逐日水位记录",
         "sha256": "<64 位十六进制>"},
        {"id": "A_INFLOW", "type": "archive", "name": "入库流量",
         "sha256": "<与柳溪站同源原档相同的摘要>"},
        {"id": "T_MONTH_RAIN", "type": "table", "name": "月度降雨径流对照表",
         "options": [
           {"name": "西江口雨量 + 柳溪入库流量", "requires": [
             {"station": "XJK", "id": "A_RAIN", "sha256": "<XJK:A_RAIN 的预期摘要>"},
             {"station": "LXS", "id": "INFLOW_RAW", "sha256": "<LXS:INFLOW_RAW 的预期摘要>"}
           ]}
         ]}
      ]
    }
  ]
}
```

规则：

- `stations` 非空，每项一个分站；同一批次内分站号不可重复。也接受单站清单
  直接作为一份换报（顶层 `station` + `items`）。
- 分站内材料编号只在本站有效，不能含冒号；方案引用本站材料直接写编号字符串。
- 引用外站材料写成 `{"station": ..., "id": ...}`；引用外站**原档**还必须带
  `sha256`（预期摘要，64 位十六进制）。外站表材料不允许带 `sha256`。
- 目标原档没登记 `sha256` 时，跨站引用无法核对，同样拒收。
- 原档**只按相同的 SHA-256 归并**；没登记 SHA-256 的原档各自独立，不臆测相同。
- 总清单材料编号统一为 `分站号:站内编号`；归并组取编号字典序最小的成员作代表。
  所有方案 `requires` 都改写为总清单编号。
- 换报会整份替换本批分站；改编号的站与引用它的站放在同一批里即可一起生效，
  分开报会因引用失效而整批拒收。

拒收条件（均整批拒收并返回全部原因，原总清单继续可用）：

- 引用的站或材料不存在；
- 引用外站原档未填预期 SHA-256，或与目标登记摘要不一致；
- 分站内本站引用悬空、编号重复/含冒号、分站号重复；
- 合并后的总清单未通过原有校验（重复编号、悬空引用、原档超过 14 份等）。

## 并发与持久化

- 换报事务在一个锁内完成「读当前状态 → 替换本批分站 → 合并 → 整体校验 → 原子
  写入」，未报分站来自锁内刚读到的最新状态，因此并发换报不会覆盖对方；
- 进程内用 `threading.RLock`，跨进程（多 gunicorn worker / 多容器共享卷）用
  `fcntl.flock` 锁文件；
- 写入是临时文件 + `fsync` + `os.replace`（并 fsync 目录），读到的是完整旧版或
  完整新版；
- 校验失败在写入前抛出，含失效引用的总清单不会落盘生效；拒收响应同时回报当前
  版本号，页面据此提示「继续使用原总清单」。

## JSON 清单格式（单份清单复算）

```json
{
  "name": "清单名称",
  "items": [
    {"id": "A_WL", "type": "archive", "name": "逐日水位记录", "note": "可选备注"},
    {
      "id": "T_MONTH_V",
      "type": "table",
      "name": "月度库容表",
      "options": [
        {"name": "逐日明细汇总", "requires": ["A_DAILY"]},
        {"name": "水位×库容曲线重算", "requires": ["A_WL", "A_CURVE"]}
      ]
    }
  ]
}
```

- `archive`：原档节点，是否可复算只取决于它是否被勾选为“暂不可调阅”；
- `table`：复算表或中间表；`options` 为备选复算方案，每个方案的 `requires`
  是**必须同时具备**的材料（AND 语义），可引用原档或其他表的 `id`；
- 任一方案的全部材料可满足，该表即可复算；
- 原档数量上限 **14 份**（超出会报校验错误）；`id` 不可重复，引用必须存在。
- 总清单额外允许 `sha256` 字段，但原有校验不依赖它；单清单可照常不带摘要。

## 计算方法（app/solver.py）

1. **校验清单**：结构、重复 id、悬空引用、原档数量上限；
2. **布尔固定点传播**：从可调阅原档集合出发，反复把“存在全满足方案”的表
   加入可复算集合，直到不再变化。纯循环引用永远不会被纳入；
3. **最小原档集合**：原档 ≤ 14，故在可调阅原档上按基数递增枚举子集
   （`itertools.combinations`，同基数取字典序第一个可行解，结果确定），
   找到使全部可复算交接表同时成立的最小子集——多表共用原档天然只算一份；
4. **方案优选与材料树**：在最小子集上为每表选方案，优先级为
   “不绕循环 → 中间表依赖更少 → 清单顺序”，再递归展开分层材料树并收集叶子原档；
5. **受阻原因**：对无法复算的表逐方案给出缺失原档 / 中间表无法复算 / 循环引用说明。

## 接口

- `GET /`：网页；
- `GET /api/sample`：内置单站点示例清单；
- `POST /api/compute`：请求体
  `{"manifest": <清单>, "selected_table_ids": [...], "inaccessible_archive_ids": [...]}`，
  返回可复算/不可复算明细、最小原档清单与用量、各表材料树；清单非法返回 400 及全部错误；
- `GET /api/master`：当前总清单快照（`version`、`has_master`、`master`、`meta`），
  重启后同样可用；
- `POST /api/handover`：换报；请求体见上文。成功 200
  `{"status": "accepted", "version": ..., "master": ..., "meta": ...}`，
  失败 400 `{"status": "rejected", "errors": [...], "version": ..., "message": ...}`；
- `GET /api/handover/samples`：网页试用样例（首批 / 改编号同批 / 摘要不符 / 材料缺失）。

## 自测

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

- `tests/test_solver.py`：清单校验（非对象、重复 id、悬空引用、空方案、14 份上限）、
  纯循环引用不可复算、循环中存在原档落点时可复算、方案回退、共用原档只算一份、
  最小集合全局枚举、范围变化后独立重算不沿用旧结果、材料树分层追溯、接口 200/400。
- `tests/test_handover.py`：跨站引用解析、外站缺失、摘要缺失/不符/格式、按 SHA-256
  归并（无摘要不归并）、全部方案改写为总清单编号、改编号与引用方同批生效/分开拒收、
  总清单原校验不过整批拒收、拒收后总清单版本不变、部分分站换报不扰动未报站、
  重启后载入总清单并复算、并发不同分站不互相覆盖、并发中失败批次不污染总清单。
  共 **45** 个用例。

## 目录结构

```
app/
  __init__.py          # Flask 应用、单清单复算接口、总清单换报接口
  solver.py            # 无状态求解器（校验/固定点/最小集合/材料树）
  aggregation.py       # 分站清单校验、跨站引用解析、SHA-256 归并、总清单校验
  store.py             # 总清单持久化（原子写 + 线程锁 + flock）
  samples/
    sample_manifest.json       # 单站点复算示例
    handover_initial.json      # 换报样例：三站首批
    handover_renumber.json     # 换报样例：改编号并同批换引用
    handover_digest_mismatch.json  # 应整批拒收：摘要不符
    handover_missing_material.json # 应整批拒收：材料缺失
  static/app.js, style.css
  templates/index.html
tests/test_solver.py, tests/test_handover.py
wsgi.py                # gunicorn 入口
Dockerfile, docker-compose.yml
```
