# 系统设计文档 · 智能洗护取送推荐特征防穿越与超时兜底（`laundry_route_feats`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：基于 SQLite WAL 算子世代目录、Welford 数值稳定负载编码、严格半开水位线 `[obs_ts - lookback, obs_ts)` 防签收标签穿越、空桶安全 PSI 与 OOD 商圈历史兜底、以及掩码隔离的批次不变特征编译。
- 使用者与场景：同城洗护平台派单算法工程师验证线上取送推荐特征在未来签收泄露诱饵、遥测高偏置常数漂移、超时/过载 OOD 与混长短拼批场景下的稳定性与可审计性。
- **业务对象与输出**：对象：同城洗护工厂产能实时特征流与时段履约特征算子世代；结果：严防未来签收标签穿越且带商圈历史兜底的派单特征批
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 算子世代与 Schema 目录 | 注册、查询与乐观锁推进算子世代半开生效窗 | `POST /api/v1/laundry/generations/advance` | `src/laundry_route_feats/plant_schema_catalog/catalog_wal.py` `src/laundry_route_feats/plant_schema_catalog/contracts.py` | `tests/test_plant_schema_catalog.py` |
| 洗护工厂负载编码器 | 执行干洗/整烫负载率计算与 Welford 稳定标准化 | `POST /api/v1/laundry/plants/encode` | `src/laundry_route_feats/washer_load_encoder/load_encoder.py` `src/laundry_route_feats/washer_load_encoder/contracts.py` | `tests/test_washer_load_encoder.py` |
| 取件签收防穿越守卫 | 过滤未来签收标签并计算 OOF 平滑目标编码 | `POST /api/v1/laundry/leak-guard/audit` | `src/laundry_route_feats/pickup_leak_guard/watermark_shield.py` `src/laundry_route_feats/pickup_leak_guard/contracts.py` | `tests/test_pickup_leak_guard.py` |
| 履约漂移与退化桶监控 | 计算安全 PSI 偏移与空桶/零正样本切片覆盖指标 | `POST /api/v1/laundry/drift/evaluate` | `src/laundry_route_feats/turnaround_drift_watch/drift_monitor.py` `src/laundry_route_feats/turnaround_drift_watch/contracts.py` | `tests/test_turnaround_drift_watch.py` |
| 商圈历史画像兜底器 | 执行温度缩放 ECE 校准与遥测超时/OOD 兜底替换 | `POST /api/v1/laundry/fallback/resolve` | `src/laundry_route_feats/zone_history_fallback/zone_fallback.py` `src/laundry_route_feats/zone_history_fallback/contracts.py` | `tests/test_zone_history_fallback.py` |
| 派单特征批编译器 | 编译掩码隔离的批次不变 8 维特征批并校对一致性 | `POST /api/v1/laundry/dispatch/compile` | `src/laundry_route_feats/dispatch_feat_builder/batch_compiler.py` `src/laundry_route_feats/dispatch_feat_builder/contracts.py` | `tests/test_dispatch_feat_builder.py` |
| 特征审计收据存储 | 落盘跨模块缓存失效计数、防穿越计数与原子清单 | `GET /api/v1/laundry/receipts` | `src/laundry_route_feats/laundry_feat_receipt/receipt_store.py` `src/laundry_route_feats/laundry_feat_receipt/contracts.py` | `tests/test_laundry_feat_receipt.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 版本生效时间窗重叠控制 | 算子世代生效边界重叠或闭区间双匹配；直觉处理易导致：`t == effective_to` 同时命中新旧两代算子导致随机漂移 | 强制半开区间 `[effective_from, effective_to)` 并在提交前扫描激活区间交叉 | `src/laundry_route_feats/plant_schema_catalog/catalog_wal.py:20` | `tests/test_plant_schema_catalog.py::TestPlantSchemaCatalog::test_half_open_window_boundary_and_overlap_detection` |
| 并发更新乐观锁冲突拦截 | 并发提交世代推进时陈旧写入覆盖新版参数；直觉处理易导致：无条件 `REPLACE` 静默覆盖已升级版本与权重 | SQLite `BEGIN IMMEDIATE` + `WHERE active_version = expected_version` 乐观锁拒绝陈旧提交 | `src/laundry_route_feats/plant_schema_catalog/catalog_wal.py:149` | `tests/test_plant_schema_catalog.py::TestPlantSchemaCatalog::test_optimistic_version_commit_rejects_stale_writer` |
| 单趟方差归约与零方差保护 | 遥测负荷序列含 `1e7 + 1e-4` 高偏置或全常数；直觉处理易导致：`E[x^2] - E[x]^2` 灾难性抵消出负方差 `NaN` 或常数除零 | Welford 单趟中心化在线归约，将 `eps` 置于 `sqrt(var + eps)` 内并对常数置零 | `src/laundry_route_feats/washer_load_encoder/load_encoder.py:21` | `tests/test_washer_load_encoder.py::TestWasherLoadEncoder::test_welford_high_offset_stability_vs_decimal_oracle` |
| 时序防穿越与折外隔离 (历史订单含 `signoff_ts >= obs_ts` 未来签收标签) | 全量统计或未过滤未来签收直接泄漏未来履约结果 | 严格半开水位线 `[obs_ts - lookback, obs_ts)` 过滤 + 确定性折外（OOF）目标编码 | `src/laundry_route_feats/pickup_leak_guard/watermark_shield.py:24` | `tests/test_pickup_leak_guard.py::TestPickupLeakGuard::test_watermark_rejects_future_and_boundary_signoff_leakage` |
| 空集与零正样本安全评测 | 某商圈/时段空桶或全负样本导致评估除零；直觉处理易导致：直接 `tp / positives` 或分箱计数除零抛出 `ZeroDivisionError` | 显式区分 `EMPTY_BUCKET`/`ZERO_POSITIVE_BUCKET`/`ALL_POSITIVE_BUCKET` 并返回空集诊断码 | `src/laundry_route_feats/turnaround_drift_watch/drift_monitor.py:122` | `tests/test_turnaround_drift_watch.py::TestTurnaroundDriftWatch::test_zero_positive_and_all_positive_slices_safe` |
| 置信度校准与分布外拒识 | 工厂遥测超时或 3.3 倍过载 OOD 触发 0.99 误判；直觉处理易导致：未校准 Logit 直接输出 0.99 置信度并沿用陈旧/异常负荷 | 温度缩放校准（降低 ECE）+ 超时/马氏距离 OOD 拒识并切换商圈历史画像 | `src/laundry_route_feats/zone_history_fallback/zone_fallback.py:93` | `tests/test_zone_history_fallback.py::TestZoneHistoryFallback::test_ood_overload_surge_triggers_damped_confidence_and_fallback` |
| 单条与拼批推理结果一致性 | 短长不一的取件槽位序列混拼批后特征改变；直觉处理易导致：未掩码补齐零值稀释均值或跨样本批归一化污染单条结果 | 逐样本 `valid_mask` 严格屏蔽补齐位并按有效槽位数归一化 | `src/laundry_route_feats/dispatch_feat_builder/batch_compiler.py:64` | `tests/test_dispatch_feat_builder.py::TestDispatchFeatBuilder::test_batch_1_vs_batch_8_padded_invariance_within_1e6` |
| 版本与参数变更缓存自动失效 | 算子世代或权重参数更新后继续复用旧特征缓存；直觉处理易导致：仅按 `plant_id` 查缓存导致参数升级后特征与线上错位 | 缓存键绑定 `(generation_id, config_hash, upstream_digest)`，推进世代时跨 M2/M4/M6 级联失效 | `src/laundry_route_feats/pipeline.py:100` | `tests/test_pipeline_e2e.py::TestPipelineE2E::test_generation_advance_propagates_cache_invalidation_across_modules` |

## 4. 核心不变式与一致性约束

- 数值精度基线：`welford_reduce` 相对 50 位 `Decimal` Oracle 方差误差 `< 1e-10`；温度缩放校准后 ECE 低于未校准基线。
- 防穿越不变量：修改任意 `signoff_ts >= obs_ts` 或 `order_ts >= obs_ts` 的样本标签，因果窗口与 OOF 特征输出逐位不变。
- 批不变性：`batch=1` 单条编译与 `batch=8` 混合长度补齐批编译输出 8 维特征向量最大绝对误差 `< 1e-6`。
- 世代传播不变量：每次算子世代推进均强制使旧世代在 M2、M4、M6 的 SQLite 缓存失活并生成可追溯收据。

## 5. 运行边界与非目标范围

- 当前版本聚焦同城洗护工厂与商圈派单特征离线/准在线批编译，不包含骑手实时 GPS 路径规划与外部支付回调网关。
