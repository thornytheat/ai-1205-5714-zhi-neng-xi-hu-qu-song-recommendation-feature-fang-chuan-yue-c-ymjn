> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# laundry_route_feats · 智能洗护取送推荐特征防穿越与超时兜底服务

面向同城洗护工厂产能实时特征流与时段履约特征算子世代的纯 Python 3.11 标准库后端服务（CLI + JSON HTTP API），输出严防未来签收标签穿越、具备商圈历史兜底与批次不变性的派单特征批。

## 核心对象与工程结构

- **服务端口**：宿主机默认 `18614` 映射容器 `8000`
- **依赖边界**：Python 3.11 纯标准库零第三方依赖（`sqlite3` WAL、`http.server.ThreadingHTTPServer`、`argparse`、`decimal`、`unittest`）
- **七大独立领域子包**（`src/laundry_route_feats/`）：
  - `plant_schema_catalog/`：算子世代半开时间窗注册、重叠检测与 SQLite WAL 乐观版本提交
  - `washer_load_encoder/`：中央洗护工厂干洗/整烫负荷率、取件时段容量与 Welford 在线标准化
  - `pickup_leak_guard/`：严格 `[obs_ts - lookback, obs_ts)` 水位线过滤与折外（OOF）平滑目标编码
  - `turnaround_drift_watch/`：负载分布 PSI 偏移监控与空桶/零正样本安全切片评估
  - `zone_history_fallback/`：温度缩放校准、OOD 距离拒识与遥测超时商圈历史画像兜底
  - `dispatch_feat_builder/`：带有效槽位掩码的批次不变序列特征编译与世代缓存校验
  - `laundry_feat_receipt/`：跨模块缓存失效记录、防穿越审计计数与原子 JSON 清单落盘

## 快速运行

### 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

### 运行 CLI 演示与退化场景自检

```bash
PYTHONPATH=src python3 -m laundry_route_feats.cli demo
PYTHONPATH=src python3 -m laundry_route_feats.cli degraded
```

### 值班告警：跨商圈缺报 → 更正撤回验收

负荷漂移评估内置值班告警台（`turnaround_drift_watch.duty_service.DutyAlertDeskService`），
按“能取得的证据”裁定告警范围：已上报工厂的爆仓级负荷立即发出工厂级告警（不等齐缺报工厂）；
工厂集中缺报发出批次覆盖告警并列出缺报清单；整片商圈缺报只标记
`ZONE_REPORT_MISSING_PENDING_CONFIRMATION`（待确认）；剩余样本对全网基线的残余 PSI
仅作护栏诊断，覆盖率不完整时不产生全网漂移误报。每次评估钉住同一版基线快照
（分桶边与参考比例同源）；同一 `batch_id` 的迟到更正重跑会把被推翻的 ACTIVE 告警置为
`WITHDRAWN`（追加事件）、把待确认标记置为 `CLEARED`，并以批次稳定收据
`rcpt_duty_<batch_id>` 原子重写派单收据，`details.duty.withdrawn` 反映撤回。

用仓库自带的同一批跨商圈缺报、随后更正样本回读告警与收据：

```bash
.venv/bin/python scripts/accept_duty_alert.py
# 或经 CLI：
PYTHONPATH=src python3 -m laundry_route_feats.cli duty-accept --ephemeral
# 单批评估 / 场景重放 / 告警回读：
PYTHONPATH=src python3 -m laundry_route_feats.cli duty-alert --batch-file <batch.json>
PYTHONPATH=src python3 -m laundry_route_feats.cli duty-scenario
PYTHONPATH=src python3 -m laundry_route_feats.cli list-alerts --batch-id BATCH-DUTY-2611-CROSSZONE
```

验收样本：`sample_data/duty_alert_cross_zone_batch.json`（8 家工厂 / 5 个商圈，
t0 缺报 5 家、2 个商圈整片缺报、1 条 1.28 虚高爆仓读数；t1 更正为 0.78 且全部补报，
并含基线 v1/v2 用于换版并发校验）。完整回归见 `tests/test_duty_alert_watch.py`。

### 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m laundry_route_feats.server --host 0.0.0.0 --port 8000
```

或通过容器编排启动：

```bash
docker compose up --build
```

### 核心接口

- `GET /healthz`：存活探针与当前激活算子世代版本
- `GET /routes`：结构化接口清单
- `GET /api/v1/laundry/generations`：查询算子世代列表与激活游标
- `POST /api/v1/laundry/generations/advance`：乐观锁推进算子世代并级联失效下游缓存
- `POST /api/v1/laundry/plants/encode`：Welford 稳定归一化编码洗护工厂负载
- `POST /api/v1/laundry/leak-guard/audit`：未来签收防穿越过滤与 OOF 目标编码
- `POST /api/v1/laundry/drift/evaluate`：安全 PSI 与切片覆盖率计算（批次含缺报字段时同时返回 `duty_alerts` 值班裁定）
- `POST /api/v1/laundry/drift/duty-evaluate`：缺报/更正批次的值班告警裁定与生命周期对账（别名 `/drift/alerts/evaluate`、`/duty-alerts/evaluate`、`/duty/evaluate`）
- `GET /api/v1/laundry/drift/duty-alerts?batch_id=`：回读批次告警及其 `ACTIVE/PENDING_CONFIRMATION/WITHDRAWN/CLEARED` 状态
- `GET /api/v1/laundry/drift/duty-runs?batch_id=`：回读评估运行与基线版本钉住记录
- `GET /api/v1/laundry/drift/duty-alerts/{alert_id}/events`：回读追加式告警生命周期事件
- `POST /api/v1/laundry/drift/duty-accept`：用跨商圈缺报→更正样本执行全链路验收并回读
- `POST /api/v1/laundry/fallback/resolve`：遥测超时与 OOD 商圈历史画像兜底
- `POST /api/v1/laundry/dispatch/compile`：执行端到端派单特征批编译并落盘收据
- `GET /api/v1/laundry/receipts`：查询历史派单特征审计收据
