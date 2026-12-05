# 接口与数据契约规范（travel_intent_parser）

## 1. 模块依赖拓扑（严格有向无环图）

跨模块仅允许导入目标模块的 `contracts.py` 或 `service.py` 公开门面，禁止访问任何兄弟模块的私有算法实现文件。

```text
M1 multilang_segmenter      (无兄弟依赖)
M2 geo_lexicon_hotload      (仅依赖 core.geo_vault)
M3 spell_rectifier          -> M1.contracts, M2.contracts, M2.service
M4 landmark_disambiguator   -> M1.contracts, M2.contracts, M2.service, M3.contracts
M5 itinerary_slots          -> M1.contracts, M3.contracts, M4.contracts
M6 route_rewrite_pack       -> M1..M5.contracts, M2.service
M7 intent_trace_store       -> core.geo_vault, M2/M4/M5/M6.contracts
```

## 2. HTTP API 路由契约

默认容器监听端口 `8000`，Compose 映射 `${PORT:-18203}:8000`，全部接口返回 `application/json; charset=utf-8`。

| 方法 | 路径 | 请求体 / 查询参数 | 成功响应 | 常见错误码 |
| --- | --- | --- | --- | --- |
| `GET` | `/healthz` | 无 | `200`: WAL 模式、当前激活批次 ID/校验和、实体与别名数、缓存指标 | `500` |
| `GET` | `/routes` | 无 | `200`: 已注册路由清单 | — |
| `POST` | `/api/parse` | `{"query": str, "locale"?: str, "policy_profile"?: str, "override_logits"?: dict, "temperature"?: float, "use_cache"?: bool}` | `200`: 切分结果、纠偏报告、消歧裁决、结构化行程槽位、差标合规摘要、改写包与跨模块血缘 | `400 QUERY_VALIDATION_ERROR` |
| `POST` | `/api/lexicon/hotload` | `{"batch": LexiconBatchSpec, "reason"?: str}` | `200`: 激活审计、失效缓存条数、审计台账记录 | `400`, `409 LEXICON_INTERVAL_CONFLICT` |
| `POST` | `/api/lexicon/rollback` | `{"target_batch_id"?: str, "reason"?: str}` | `200`: 回滚结果、失效缓存条数、审计台账记录 | `400 LEXICON_ROLLBACK_ERROR` |
| `GET` | `/api/traces` | `?batch_id=&ood_only=false&limit=30` | `200`: WAL 日志模式、各批次影响聚合、热发布/回滚审计记录与解析轨迹 | `400` |

## 3. CLI 子命令规范

入口命令：`PYTHONPATH=src python3 -m travel_intent_parser.cli <command>`

- `demo`：使用临时 WAL 数据库运行 `sample_data/travel_queries_normal.jsonl`，依次验证缓存命中、v2 热发布（新增大阪关西/成都天府）、缓存失效与回滚 v1，输出 JSON 报告。
- `degraded`：运行 `sample_data/travel_queries_degraded.jsonl` 及重叠生效窗/乱序别名归并探针，验证全部 7 项 TRAP 防护，输出 JSON 报告。
- `parse --db <path> --query <text> [--locale zh-CN] [--policy corp_standard_2026]`：解析单条查询并落库。
- `hotload --db <path> --batch-file <json> [--reason ...]`：热发布指定地标字典批次。
- `rollback --db <path> [--target-batch <id>] [--reason ...]`：回滚当前激活字典批次。
- `traces --db <path> [--batch-id <id>] [--ood-only] [--limit 20]`：查看持久化轨迹与审计台账。

## 4. SQLite WAL 表结构

所有表由 `src/travel_intent_parser/core/geo_vault.py` 初始化并启用 `PRAGMA journal_mode=WAL` 与 `PRAGMA foreign_keys=ON`：

1. `geo_lexicon_batches`：记录批次元数据、半开生效时间窗 `[effective_from, effective_to)`、确定性 SHA-256 校验和及状态（`active` / `superseded` / `rolled_back`）。
2. `geo_lexicon_entries`：存储每个批次下规范化后的地标/机场/高铁站实体及其排序后的多语种别名集合。
3. `geo_lexicon_activations`：记录每次 `hotload` 与 `rollback` 的前后批次迁移轨迹。
4. `intent_parse_traces`：记录每次查询的 `trace_id`、批次校验和、缓存命中状态、OOD 标志、最高置信度、四模块血缘快照及改写包 JSON。
5. `lexicon_audit_events`：记录每次字典变更触发的改写缓存失效条数与操作说明。

## 5. 状态传播链路

当 `geo_lexicon_hotload` 执行热发布或回滚时：
1. 事务提交更新 SQLite WAL 中的激活批次状态，并原子写入 `.manifest.json`；
2. 同步刷新 `multilang_segmenter` 的动态 CJK 词表边界；
3. 触发 `route_rewrite_pack` 回调立即清空旧批次缓存条目并递增缓存代次；
4. 下游 `spell_rectifier` 与 `landmark_disambiguator` 读取新激活快照；
5. `intent_trace_store` 落库四模块一致的 `(batch_id, lexicon_checksum)` 血缘与缓存失效审计记录。
