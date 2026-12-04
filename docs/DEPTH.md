# 深度与架构登记文档

- 领域分类：AI/ML - 搜索与推荐
- 核心场景：工业滚子与球轴承非标型号查询改写、多国标准词典版本生效与禁用代用阻断
- 运行基线：Python 3.11 纯标准库（SQLite WAL + `http.server.ThreadingHTTPServer` + `argparse`）

## 功能模块

| 编号 | 模块名称 | 核心职责 | 跨模块依赖 | 核心代码 | 独立测试 |
|---|---|---|---|---|---|
| M1 | 型号词法与偏移对齐 | 全半角/NFKC 归一、复合后缀拆分与原始字符 `[start, end)` 映射 | 无 | `src/bearing_alias_search/iso_code_lexer/service.py` | `tests/test_iso_code_lexer.py` |
| M2 | 多国标准词典账本 | ISO/DIN/JIS/GB 词典版本持久化、半开生效窗重叠检测与乐观锁 | `catalog_db` | `src/bearing_alias_search/synonym_ledger/service.py` | `tests/test_synonym_ledger.py` |
| M3 | 后缀改写与缓存失效 | 密封/游隙/保持架后缀改写、规则图环检测与上游哈希缓存失效 | `M1`, `M2` | `src/bearing_alias_search/suffix_rewriter/service.py` | `tests/test_suffix_rewriter.py` |
| M4 | 轴承多路倒排检索 | BM25 词项召回、有效掩码批不变向量编码、尺寸匹配与空命中保护 | `M1`, `M3`, `catalog_db` | `src/bearing_alias_search/bearing_inverted/service.py` | `tests/test_bearing_inverted.py` |
| M5 | 载荷兼容校准打分 | 动静载荷与 BM25 异构通道分位数/RRF 融合校准与 IPS 位置偏置纠偏 | `M4` | `src/bearing_alias_search/load_compat_scorer/service.py` | `tests/test_load_compat_scorer.py` |
| M6 | 禁用代用阻断门禁 | 重复业务键规则取值冲突仲裁落库与高温/精密/锥孔代用阻断 | `M4`, `M5`, `catalog_db` | `src/bearing_alias_search/banned_swap_gate/service.py` | `tests/test_banned_swap_gate.py` |
| M7 | 检索追溯审计账本 | 绑定生效词典版本与配置指纹的追溯记录存储与原子 JSON 快照导出 | `M2`, `M3`, `M5`, `M6`, `catalog_db` | `src/bearing_alias_search/query_trace_audit/service.py` | `tests/test_query_trace_audit.py` |

## 深度陷阱登记（TRAP）

| TRAP 编号 | 风险现象 | 工程处理方案 | 处理位置 | 验证测试 |
|---|---|---|---|---|
| TRAP-45 | 全角数字、组合变音符与 Emoji 混排导致切分后原文字符偏移错位 | 按字素簇展开 NFKC 映射表并回溯原始 `[start, end)` 区间逐字校验 | `src/bearing_alias_search/iso_code_lexer/service.py:57` | `tests/test_iso_code_lexer.py::TestIsoCodeLexer::test_trap45_fullwidth_emoji_and_combining_marks_offset_alignment` |
| TRAP-25 | 两版标准词典生效时间窗重叠导致线上改写取版不确定 | 声明半开区间 `[effective_from, effective_to)`，检测交集并标记 `OVERLAP_CONFLICT` 拒绝激活 | `src/bearing_alias_search/synonym_ledger/service.py:62` | `tests/test_synonym_ledger.py::TestSynonymLedger::test_trap25_overlapping_effective_window_flagged_and_rejected` |
| TRAP-26 | 并发修改词典时陈旧提交无条件覆盖已生效新修订 | 在 `lexicon_families` 维护单调 `revision_lock` 条件更新，旧锁抛出 `StaleRevisionError` | `src/bearing_alias_search/synonym_ledger/service.py:237` | `tests/test_synonym_ledger.py::TestSynonymLedger::test_trap26_stale_optimistic_lock_rejected_on_update_and_publish` |
| TRAP-54 | 别名改写规则存在有向环或词典/配置更新后继续复用陈旧缓存 | DFS 环检测输出环路径，缓存键绑定代码版本+配置哈希+词典哈希实现自动失效 | `src/bearing_alias_search/suffix_rewriter/service.py:53` | `tests/test_suffix_rewriter.py::TestSuffixRewriter::test_trap54_lexicon_update_invalidates_stale_rewrite_cache` |
| TRAP-43 | 无命中查询或全负样本桶触发指标 `0/0` 除零异常或指标失真 | 显式定义空正样本状态码 `EMPTY_MATCH_SET` / `EMPTY_POSITIVE_BUCKET` 并零除保护输出 PR-AUC/F1/NDCG | `src/bearing_alias_search/bearing_inverted/service.py:233` | `tests/test_bearing_inverted.py::TestBearingInverted::test_trap43_empty_match_query_returns_safe_status_without_zero_division` |
| TRAP-53 | 长短查询动态 Padding 拼批编码污染有效特征导致 `batch=1` 与 `batch=8` 输出偏移 | 为每行构造显式 `valid_mask`，仅在有效槽位内均值聚合与 L2 归一化，误差 `<1e-6` | `src/bearing_alias_search/bearing_inverted/service.py:111` | `tests/test_bearing_inverted.py::TestBearingInverted::test_trap53_batch1_vs_batch8_mixed_length_exact_equivalence` |
| TRAP-50 | BM25 与载荷余弦异构分数直接相加被单路垄断且受历史首屏位置偏置影响 | 采用分位数与 RRF 秩融合实现通道尺度不变性，叠加截断 IPS 权重纠偏尾部候选 | `src/bearing_alias_search/load_compat_scorer/service.py:94` | `tests/test_load_compat_scorer.py::TestLoadCompatScorer::test_trap50_multiplying_channel_scale_preserves_fused_ranking` |
| TRAP-14 | 多源禁用代用规则出现重复业务键取值冲突时静默后写覆盖 | 按阻断严格度与标准权威级别确定性仲裁保留规则，冲突明细落入 `banned_swap_conflicts` 并支持导出 | `src/bearing_alias_search/banned_swap_gate/service.py:75` | `tests/test_banned_swap_gate.py::TestBannedSwapGate::test_trap14_duplicate_key_value_conflict_recorded_and_exported` |
