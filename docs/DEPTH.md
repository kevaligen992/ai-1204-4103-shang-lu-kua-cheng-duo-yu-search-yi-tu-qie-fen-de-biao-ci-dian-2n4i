# 工程深度与模块登记（travel_intent_parser）

- 项目：商旅机酒跨城多语种搜索意图切分、地标别名字典热发布与拼写纠偏网关（`travel_intent_parser`）
- 领域：AI/ML - 搜索与推荐
- 运行形态：纯后端（CLI + Python 3.11 标准库 HTTP API，无 Web 前端）
- 核心业务对象：差旅多语种搜索词与地标别名词典批次
- 核心业务产出：结构化出行槽位改写包与地标歧义消解裁决
- 存储引擎：SQLite WAL 模式（`geo_vault.py`）+ 原子 JSON 清单文件

## 功能模块

| 编号 | 模块名称 | 核心职责 | 核心代码位置 | 独立测试文件 |
| --- | --- | --- | --- | --- |
| M1 | 多语种意图切分器（`multilang_segmenter`） | 中/英/日/拼音混合差旅查询切分、旅行复合实体识别及原始字符偏移保真 | `src/travel_intent_parser/multilang_segmenter/contracts.py`, `src/travel_intent_parser/multilang_segmenter/script_tokenizer.py`, `src/travel_intent_parser/multilang_segmenter/service.py` | `tests/test_multilang_segmenter.py` |
| M2 | 地标别名字典热发布（`geo_lexicon_hotload`） | SQLite WAL 持久化地标/机场/高铁站批次热加载、半开生效时间窗冲突校验、顺序无关别名归一与事务回滚 | `src/travel_intent_parser/geo_lexicon_hotload/contracts.py`, `src/travel_intent_parser/geo_lexicon_hotload/interval_registry.py`, `src/travel_intent_parser/geo_lexicon_hotload/service.py` | `tests/test_geo_lexicon_hotload.py` |
| M3 | 差旅拼写纠偏器（`spell_rectifier`） | 拼音模糊音、中文近音字与加权 Damerau-Levenshtein 编辑距离纠偏及束搜索长度/重复度护栏 | `src/travel_intent_parser/spell_rectifier/contracts.py`, `src/travel_intent_parser/spell_rectifier/phonetic_beam.py`, `src/travel_intent_parser/spell_rectifier/service.py` | `tests/test_spell_rectifier.py` |
| M4 | 地标歧义消解与 OOD 门控（`landmark_disambiguator`） | 跨城同名地标/机场上下文消歧、Log-Sum-Exp 数值稳定评分、温度校准置信度与非差旅 OOD 拒识 | `src/travel_intent_parser/landmark_disambiguator/contracts.py`, `src/travel_intent_parser/landmark_disambiguator/calibrated_scorer.py`, `src/travel_intent_parser/landmark_disambiguator/service.py` | `tests/test_landmark_disambiguator.py` |
| M5 | 差旅行程槽位与差标校验（`itinerary_slots`） | 中/英/日方向介词起终点归属、多格式日期与晚数推算、酒店星级及分城市档差标上限校验 | `src/travel_intent_parser/itinerary_slots/contracts.py`, `src/travel_intent_parser/itinerary_slots/constraint_parser.py`, `src/travel_intent_parser/itinerary_slots/service.py` | `tests/test_itinerary_slots.py` |
| M6 | 多意图改写包与版本化缓存（`route_rewrite_pack`） | 机票/铁路/酒店/差标四类垂搜改写子句装配及绑定字典批次校验和的 LRU 自动失效缓存 | `src/travel_intent_parser/route_rewrite_pack/contracts.py`, `src/travel_intent_parser/route_rewrite_pack/versioned_assembler.py`, `src/travel_intent_parser/route_rewrite_pack/service.py` | `tests/test_route_rewrite_pack.py` |
| M7 | 解析轨迹与字典血缘台账（`intent_trace_store`） | SQLite WAL 解析轨迹落库、跨四模块字典批次血缘一致性核验、热发布与回滚审计台账及批次影响统计 | `src/travel_intent_parser/intent_trace_store/contracts.py`, `src/travel_intent_parser/intent_trace_store/lineage_ledger.py`, `src/travel_intent_parser/intent_trace_store/service.py` | `tests/test_intent_trace_store.py` |
| M8 | 跨城机酒一致性裁决（`cross_city_arbitration`） | 机票落点与酒店入住地同城核验、可确认停留依据加权裁定、多城同名地标阻塞与 OOD 直通，输出带证据链的酒店筛选指令 | `src/travel_intent_parser/cross_city_arbitration/contracts.py`, `src/travel_intent_parser/cross_city_arbitration/service.py` | `tests/test_cross_city_arbitration.py` |
| M9 | 待确认单台账（`pending_hold_ledger`） | 跨城待确认/歧义阻塞单的 SQLite WAL 幂等持久化、字典版本钉扎、显式确认/释放与重试去重 | `src/travel_intent_parser/pending_hold_ledger/contracts.py`, `src/travel_intent_parser/pending_hold_ledger/hold_ledger.py`, `src/travel_intent_parser/pending_hold_ledger/service.py` | `tests/test_pending_hold_ledger.py` |

## 深度登记表（TRAP 映射）

| 陷阱编号 | 场景与退化风险 | 防护实现要点 | 处理位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| TRAP-22 | 地标别名批次按不同实体顺序、重复 `canonical_id` 或混杂全角/大小写导入时，别名反查表与批次哈希漂移 | 统一经 NFKC+小写+空格折叠归一，对重复实体采用交换律/结合律归并并按全序键 `(-popularity, type_rank, canonical_id)` 排序生成确定性 SHA-256 | `src/travel_intent_parser/geo_lexicon_hotload/interval_registry.py:56` | `tests/test_geo_lexicon_hotload.py::TestGeoLexiconHotload::test_order_independent_alias_canonicalization_trap22` |
| TRAP-25 | 同发布通道内新字典批次生效时间窗与既有批次重叠或起止倒置，导致热发布路由歧义 | 按 UTC 半开区间 `[effective_from, effective_to)` 执行重叠判定（`s1 < e2 and s2 < e1`），允许零缝衔接并拒绝重叠与倒置区间 | `src/travel_intent_parser/geo_lexicon_hotload/interval_registry.py:135` | `tests/test_geo_lexicon_hotload.py::TestGeoLexiconHotload::test_overlapping_batch_effective_window_rejected_trap25` |
| TRAP-31 | 极端正向或负向原始 Logit（如 `±1e4`）在朴素 Softmax 指数计算中触发 `OverflowError`、下溢归零或 `NaN` | 在 `stable_logsumexp` 与温度校准 Softmax 中先平移最大值并对 `<-745` 截断，保证概率分布有限且恒归一 | `src/travel_intent_parser/landmark_disambiguator/calibrated_scorer.py:16` | `tests/test_landmark_disambiguator.py::TestLandmarkDisambiguator::test_extreme_logits_logsumexp_stability_trap31` |
| TRAP-44 | 过度自信的未校准分数误把非差旅文本或高歧义短词当作有效商旅地标放行 | 结合温度缩放校准概率、自由能阈值与差旅信号占比，拒绝无地标非差旅文本及高温度低置信歧义请求 | `src/travel_intent_parser/landmark_disambiguator/calibrated_scorer.py:157` | `tests/test_landmark_disambiguator.py::TestLandmarkDisambiguator::test_temperature_calibration_and_ood_rejection_trap44` |
| TRAP-45 | 查询包含全角字符、Emoji 变体选择符与零宽字符时，直接正则替换导致下游字符偏移错位 | 构建逐字符 NFKC 投影映射表 `orig_starts / orig_ends`，所有切分结果均校验 `raw_text[span.start:span.end] == surface` | `src/travel_intent_parser/multilang_segmenter/script_tokenizer.py:98` | `tests/test_multilang_segmenter.py::TestMultilangSegmenter::test_fullwidth_emoji_mixed_offsets_preserved_trap45` |
| TRAP-49 | 拼写纠偏束搜索面对恶意重复刷词或短噪声词时发生重复展开与长度失真 | 引入候选长度比上下限过滤、`max_repeat_ngram` 滑动窗口去重抑制与平方根长度归一化剪枝 | `src/travel_intent_parser/spell_rectifier/phonetic_beam.py:193` | `tests/test_spell_rectifier.py::TestSpellRectifier::test_beam_length_and_repetition_guard_trap49` |
| TRAP-54 | 地标字典热发布新版本或回滚旧版本后，改写包缓存仍返回旧版本失效地标结果 | 缓存键强绑定 `(batch_id, lexicon_checksum)` 并在 `GeoLexiconHotloadService` 变更回调时立即清空过期条目并递增代次 | `src/travel_intent_parser/route_rewrite_pack/versioned_assembler.py:210` | `tests/test_route_rewrite_pack.py::TestRouteRewritePack::test_lexicon_hotload_and_rollback_invalidate_cache_trap54` |
| TRAP-58 | 机票落点与酒店入住地不同城时，简单按机票城市改酒店筛选会订错城市，机械保留酒店城市又会拆单；证据不足时若自动放行将产生错误订单 | 按“OOD→多城歧义阻塞→同城一致→显式住宿锚点+地面接驳/多晚/命名城市则酒店城市权威→纯回退锚点则机票城市权威→否则待确认”的固定裁决顺序输出带证据链 verdict 与 `hotel_directive`，所有 HOLD/BLOCK 指令均禁止拆单与自动下单 | `src/travel_intent_parser/cross_city_arbitration/service.py:82` | `tests/test_cross_city_arbitration.py::TestCrossCityArbitration::test_weak_evidence_cross_city_conflict_goes_pending` |
| TRAP-59 | 多城同名地标即使评分 margin 很宽也仍是跨城歧义；若仅凭 margin 阈值放行会自动下错城市的单 | 不依赖 `MentionResolution.ambiguous` 的 margin 判定，改用候选城市集合基数 ≥2 且该提及实际绑定航班端点或住宿锚点作为阻塞条件，输出 `BLOCKED_AMBIGUOUS` | `src/travel_intent_parser/cross_city_arbitration/service.py:272` | `tests/test_cross_city_arbitration.py::TestCrossCityArbitration::test_multi_city_homonym_landmark_blocks_auto_ordering` |
| TRAP-60 | 批次切换失败污染在途回执，或切换完成后旧版待确认单被新地标自动放行；同一查询重试产生重复待确认单 | 待确认单以 UNIQUE 幂等键绑定 `(查询, locale, policy, batch_id, checksum)` 实现重试去重；OPEN 单永久钉扎创建批次，热发布/回滚不改写、不自动放行，仅允许显式确认并记录确认批次；热发布 409 事务回滚保留原版回执 | `src/travel_intent_parser/pending_hold_ledger/hold_ledger.py:46` | `tests/test_pending_hold_ledger.py::TestPendingHoldLedger::test_hotload_never_auto_releases_old_batch_hold` |
