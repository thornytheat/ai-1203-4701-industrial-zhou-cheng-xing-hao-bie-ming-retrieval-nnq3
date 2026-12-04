# 系统数据契约与接口规范

## 1. 业务域模型与数据表

系统采用 SQLite WAL（`PRAGMA journal_mode=WAL`）持久化以下核心实体表：

- `lexicon_families(family, active_version_tag, revision_lock, updated_at)`：维护标准族当前生效词典版本与单调乐观锁版本号。
- `lexicon_versions(version_id, family, version_tag, effective_from, effective_to, author, status, conflict_flag, content_hash, revision_lock, created_at)`：记录全部已发布、已归档与因区间重叠被拒绝的词典修订版。
- `lexicon_entries(entry_id, version_tag, alias_token, canonical_token, standard, category)`：存储按版本隔离的 ISO/DIN/JIS/GB 型号及后缀映射条目。
- `bearing_skus(...)`：工业轴承目录，包含基本代号、内径/外径/宽度、动静额定载荷 `Cr/C0r`、最高工作温度、精度等级、密封、游隙、保持架及历史点击曝光位置。
- `banned_swap_rules(...)` 与 `banned_swap_conflicts(...)`：存储仲裁后的禁代规则及重复业务键取值冲突审计记录。
- `query_trace_records(...)`：持久化每次采购检索的生效词典版本、词典内容哈希、配置指纹、批准与阻断候选列表。
- `bearing_inventory(sku_id, canonical_code, on_hand_qty, reserved_qty, updated_at)`：SKU 现货与待确认占用台账，`reserved_qty <= on_hand_qty` 由检查约束保证。
- `inquiry_sheets(sheet_id, sheet_status, revision, request_fingerprint, ...)`：询单主表，`revision` 单调递增，`request_fingerprint` 支撑幂等回放。
- `inquiry_lines(sheet_id, line_id, ..., spec_digest, blocked_json)`：按行持久化询单规格、规格摘要与禁代/尺寸剔除归因。
- `inquiry_allocations(sheet_id, line_id, revision, state, sku_id, ..., displaced, cross_series)`：每个修订版的逐行配货快照，旧版置 `INVALIDATED` 保留全量历史。
- `supplier_withdrawals(withdrawal_id, sku_id, withdrawn_qty, reason, sheet_id, received_at)`：供应商撤回事件，`withdrawal_id` 幂等。

## 2. 状态传播主干

1. 词典版本通过 `SynonymLedgerService.publish_version` 或 `update_entry_optimistic` 写入 SQLite 并更新 `content_hash` 与 `revision_lock`。
2. `SuffixRewriterService.rewrite` 读取当前生效版本并核对 `(code_version, config_hash, lexicon_content_hash)`；任一摘要变化立即清空旧缓存并重新执行无环改写。
3. `BearingInvertedService` 以改写后词元集合与规格参数执行倒排召回和掩码批不变向量计算，输出候选与空安全指标。
4. `LoadCompatScorerService` 使用分位数与 RRF 融合排序并叠加 IPS 位置纠偏。
5. `BannedSwapGateService` 按场景策略与显式禁代规则分流批准/阻断候选。
6. `QueryTraceAuditService` 将全链结果连同生效词典哈希持久化，并支持通过临时文件 + `os.replace` 原子导出 JSON 快照。
7. `InquiryAllocationService` 仅取禁代通过且内径可互换的推荐 SKU，在 `BEGIN IMMEDIATE` 事务内完成整单回溯配货与占用记账；撤回只失效相关待确认行，先做最小改动求解，必要时在内存快照上试算全局跨行调换并仅在严格减少缺件时落库。

## 3. 错误码与状态语义

- `OK`：正常命中至少 1 条候选轴承。
- `EMPTY_MATCH_SET`：当前查询在目录中无任何匹配项，指标安全归零不抛除零异常。
- `OVERLAP_CONFLICT`：新提交词典生效窗口与既有活跃/排期版本相交，HTTP 接口返回 `409 Conflict`。
- `STALE_REVISION_REJECTED`：乐观锁版本号落后于持久化版本，拒绝覆盖，HTTP 接口返回 `409 Conflict`。
- `REWRITE_GRAPH_CYCLE_DETECTED`：改写规则包含有向环路，返回完整环路径并拒绝执行。
- `STALE_ALLOCATION_REVISION`：确认请求携带的 `expected_revision` 落后于询单当前配货修订号，HTTP 接口返回 `409 Conflict`。
- 配货行状态：`PENDING`（待确认占用）、`CONFIRMED`（已扣库确认）、`SHORTAGE`（无合格现货）、`INVALIDATED`（被撤回或新修订取代）；询单状态：`PENDING` / `PARTIAL` / `CONFIRMED` / `SHORTAGE`。
- 缺件归因码：`NO_GATE_APPROVED_SKU_WITH_FREE_STOCK`（仅存在被禁代或尺寸超差件）、`INSUFFICIENT_FREE_STOCK_ACROSS_APPROVED_SKUS`（合格件现货不足）、`EMPTY_MATCH_SET`（无任何命中）。
