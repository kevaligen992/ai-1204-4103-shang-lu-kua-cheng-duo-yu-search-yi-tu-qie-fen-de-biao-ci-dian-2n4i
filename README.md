> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# travel_intent_parser

商旅机酒跨城多语种搜索意图切分、地标别名字典热发布与拼写纠偏网关。仅依赖 Python 3.11 标准库，内置 SQLite WAL 持久化、CLI 诊断命令与多线程 HTTP API 服务。

## 核心能力与模块划分

项目按 9 个物理隔离的业务子包组织在 `src/travel_intent_parser/` 下：

1. `multilang_segmenter`：中/英/日/拼音混合差旅查询切分，保留全角、Emoji 与零宽字符场景下的原始字符偏移（`TRAP-45`）。
2. `geo_lexicon_hotload`：基于 SQLite WAL 的地标/机场/高铁站别名字典热加载与回滚，具备半开时间窗冲突校验（`TRAP-25`）与顺序无关别名归一（`TRAP-22`）。
3. `spell_rectifier`：中文近音字、拼音模糊音与加权 Damerau-Levenshtein 拼写纠偏，带长度比与 n-gram 重复度束搜索护栏（`TRAP-49`）。
4. `landmark_disambiguator`：跨城同名地标/机场上下文消歧，采用 Log-Sum-Exp 数值稳定评分（`TRAP-31`）与温度校准置信度/自由能 OOD 拒识（`TRAP-44`）。
5. `itinerary_slots`：起终点方向归属、多格式日期与住晚推算、酒店星级提取与分城市档差标上限校验。
6. `route_rewrite_pack`：机票/高铁/酒店/差标垂搜改写包装配，绑定字典批次校验和并在热发布/回滚时自动清空过期缓存（`TRAP-54`）。
7. `intent_trace_store`：SQLite WAL 持久化解析轨迹、跨模块字典批次血缘一致性核验与热发布/回滚审计查询。
8. `cross_city_arbitration`：机票落点与酒店入住地的跨城一致性裁决，基于可确认停留依据（显式住宿锚点、地面接驳段、多晚住宿、命名酒店城市）裁定酒店/机票城市权威或转入待确认，多城同名地标无法消解时阻塞自动下单（`TRAP-58/59`）。
9. `pending_hold_ledger`：待确认单 SQLite WAL 台账，幂等键绑定查询与字典批次，重试不新增单据；热发布/回滚不自动放行旧单，仅允许显式确认并留存批次戳（`TRAP-60`）。

更多模块登记、陷阱定位与契约细节见 [docs/DEPTH.md](docs/DEPTH.md) 与 [docs/SPEC.md](docs/SPEC.md)。

## 快速启动

### 本地 CLI 验证（零第三方依赖）

```bash
# 运行标准多语种查询 + 热发布 v2 + 回滚演示
PYTHONPATH=src python3 -m travel_intent_parser.cli demo

# 运行脏数据与降级护栏验证（全角/Emoji、极端 Logit、重复词、OOD、时间窗冲突）
PYTHONPATH=src python3 -m travel_intent_parser.cli degraded

# 运行全部单元测试与端到端测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 启动 HTTP API 网关

```bash
PYTHONPATH=src python3 -m travel_intent_parser.api --host 127.0.0.1 --port 8000
```

调用示例：

```bash
curl -s http://127.0.0.1:8000/healthz
curl -s -X POST http://127.0.0.1:8000/api/parse \
  -H "Content-Type: application/json" \
  -d '{"query":"从上海虹桥飞东京羽田 2026-06-20 住新宿四星酒店 1200元以内","locale":"zh-CN"}'

# 跨城冲突会在 booking_gate 中给出裁决；待确认单可查询并显式确认
curl -s 'http://127.0.0.1:8000/api/holds?status=OPEN'
curl -s -X POST http://127.0.0.1:8000/api/holds/confirm \
  -H "Content-Type: application/json" \
  -d '{"hold_id":"hold_xxx","action":"confirm","reason":"人工核实入住城市"}'
```

### Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18203/healthz
```

容器默认映射 `${PORT:-18203}:8000`，基于 `python:3.11-slim` 构建，无需联网安装第三方依赖。
