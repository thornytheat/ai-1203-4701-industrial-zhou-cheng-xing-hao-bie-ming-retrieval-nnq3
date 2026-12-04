> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 工业轴承型号别名检索（bearing_alias_search）

面向设备备品库采购专员的工业滚子与球轴承非标型号查询改写、多国标准词典版本管理与禁用代用拦截后端系统。仅使用 Python 3.11 标准库运行，零第三方依赖。

## 核心能力

- **型号词法切分与偏移对齐**：处理 ISO/DIN/JIS/GB 复合型号、全半角数字、组合变音符与 Emoji 混排，保留每个词元在原始查询串中的 `[start, end)` 字符区间。
- **多国标准词典版本管理**：基于 SQLite WAL 持久化词典版本，校验半开生效区间 `[effective_from, effective_to)` 重叠并通过乐观锁 `revision_lock` 拒绝陈旧提交覆盖。
- **后缀改写与缓存失效**：改写密封/游隙/保持架后缀前执行有向环检测；缓存指纹绑定代码版本、配置哈希与词典内容哈希，上游变动自动失效重算。
- **多路倒排与批一致检索**：融合 BM25 词项、掩码批不变向量余弦与几何尺寸匹配；空命中与全负样本返回约定状态码 `EMPTY_MATCH_SET` 且无除零崩溃。
- **异构分数校准与位置纠偏**：通过分位数映射与 RRF 秩融合消除跨通道量纲差异，结合 IPS 逆倾向权重纠偏历史首屏点击偏置。
- **禁用代用拦截与冲突归因**：针对高温窑炉、主轴精密加工与锥孔误代场景执行阻断；重复业务键规则取值冲突写入冲突表并可导出。
- **整询单配货与库存占用（M8）**：仅用通过禁代检查且尺寸可互换的推荐结果为整张询单配货；`BEGIN IMMEDIATE` 串行化并发重试杜绝重复占库存；供应商晚到撤回只失效相关待确认行并支持最小改动重算，必要时通过跨行调换把另一行占用的轴承换出补缺，给出可确认整单结果与缺件行。
- **检索追溯账本**：每次检索记录生效词典版本、配置指纹、改写步骤与阻断原因，并支持原子临时文件替换导出 JSON 快照。

## 快速开始

```bash
# 1. 初始化目录、首版词典与禁代规则
PYTHONPATH=src python3 -m bearing_alias_search init

# 2. 执行采购型号检索
PYTHONPATH=src python3 -m bearing_alias_search search \
  --query "NU208E-TVP2-C3 高温窑炉" \
  --scene high_temp_kiln \
  --bore-mm 40.0 \
  --dynamic-kn 54.0

# 3. 运行脏数据退化演示（生效窗重叠、改写环、重复键冲突、空命中与全角偏移）
PYTHONPATH=src python3 -m bearing_alias_search demo-dirty

# 4. 发布下一期词典版本并校验状态回读与原子快照导出
PYTHONPATH=src python3 -m bearing_alias_search publish-lexicon \
  --file sample_data/standard_aliases_v2_dirty.json \
  --section valid_next_version
PYTHONPATH=src python3 -m bearing_alias_search audit-status --export-snapshot

# 5. 启动纯标准库 HTTP API 服务（默认监听 8000，compose 映射至 18320）
PYTHONPATH=src python3 -m bearing_alias_search serve --host 127.0.0.1 --port 8000
```

## 整询单配货（M8）

配货只接受通过禁代门禁的推荐 SKU；被阻断的轴承即使有库存也不能凑单。当询单指定内径时，内径超出配置公差（默认 0.05mm）的推荐会以 `DIMENSION_FIT_REJECTED` 剔除，避免把不同轴径的轴承自动当作可互换件。

```bash
# 1. 录入各 SKU 现货库存（已占用量由系统维护，upsert 只改在库数）
PYTHONPATH=src python3 -m bearing_alias_search inventory-sync --file sample_data/inventory_stock.json

# 2. 对整张询单计算可确认配货（含每行被禁代/尺寸剔除的归因）
PYTHONPATH=src python3 -m bearing_alias_search allocate \
  --sheet-id INQ-2026-1201 --file sample_data/inquiry_sheet_example.json

# 3. 供应商晚到撤回：失效对应待确认行并最小改动重算，其他待确认行保留
PYTHONPATH=src python3 -m bearing_alias_search withdrawal \
  --withdrawal-id WD-1 --sku-id BRG-NU208-EM-C3 --qty 1 \
  --reason "late supplier recall" --sheet-id INQ-2026-1201

# 4. 确认整单：扣减在库与占用；缺件行保留为 SHORTAGE，整单状态标注 SHORTAGE/PARTIAL
PYTHONPATH=src python3 -m bearing_alias_search confirm-allocation --sheet-id INQ-2026-1201
```

关键语义：

- **并发安全**：同一询单的并发/重试请求由 `BEGIN IMMEDIATE` 单写事务串行化，相同请求第二次起幂等回放，同一件库存不会被重复占用。
- **最小改动重算**：请求变更或撤回只重算受影响行，其他待确认/已确认行保留占用；当且仅当全局重排能减少缺件时，才把另一待确认行占用的轴承换出（标记 `CROSS_LINE_SWAP` 与 `displaced=true`），已确认行永不参与调换。
- **缺件归因**：`NO_GATE_APPROVED_SKU_WITH_FREE_STOCK`（仅有被禁代/尺寸不符件）、`INSUFFICIENT_FREE_STOCK_ACROSS_APPROVED_SKUS`（有合格件但现货不足）、`EMPTY_MATCH_SET`（无任何命中）。
- **撤回幂等**：相同 `withdrawal_id` 重复到达只回放不重复扣库存。

## 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

## HTTP 接口

- `GET /healthz`：存活探针与 SQLite WAL 模式检查
- `GET /routes`：列出全部注册路由
- `GET /api/v1/status`：读取目录规模、当前生效词典版本、缓存诊断与冲突计数
- `GET /api/v1/lexicon/versions`：查询词典版本历史与冲突记录
- `POST /api/v1/lexicon/publish`：发布新词典版本（冲突返回 HTTP 409）
- `POST /api/v1/query`：执行型号改写、检索、校准打分与禁代拦截
- `GET /api/v1/audit/traces`：按版本查询检索追溯账本
- `POST /api/v1/audit/export`：原子导出带 SHA-256 校验和的审计快照
- `POST /api/v1/inventory/sync`：录入/修正 SKU 现货库存（占用量由系统保留）
- `POST /api/v1/inquiry/allocate`：基于禁代通过的推荐计算整询单可确认配货
- `GET /api/v1/inquiry/plan`：读取最新配货计划、重算行与缺件行
- `POST /api/v1/inquiry/confirm`：确认待确认配货并扣减库存（支持 `expected_revision` 乐观校验，冲突返回 409）
- `POST /api/v1/inquiry/withdrawal`：登记供应商撤回、失效相关待确认行并触发重算
- `GET /api/v1/inquiry/withdrawals`：查询供应商撤回事件
