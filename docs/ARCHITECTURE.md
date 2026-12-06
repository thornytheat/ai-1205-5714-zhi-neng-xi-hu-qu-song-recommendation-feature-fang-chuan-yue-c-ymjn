# 架构与核心设计 · laundry_route_feats · 智能洗护取送推荐特征防穿越与超时兜底服务

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：基于 SQLite WAL 算子世代目录、Welford 数值稳定负载编码、严格半开水位线 `[obs_ts - lookback, obs_ts)` 防签收标签穿越、空桶安全 PSI 与 OOD 商圈历史兜底、以及掩码隔离的批次不变特征编译。
- **业务场景**：同城洗护平台派单算法工程师验证线上取送推荐特征在未来签收泄露诱饵、遥测高偏置常数漂移、超时/过载 OOD 与混长短拼批场景下的稳定性与可审计性。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `算子世代与 Schema 目录` | 注册、查询与乐观锁推进算子世代半开生效窗 | `src/laundry_route_feats/plant_schema_catalog/catalog_wal.py` `src/laundry_route_feats/plant_schema_catalog/contracts.py` | `tests/test_plant_schema_catalog.py` |
| `洗护工厂负载编码器` | 执行干洗/整烫负载率计算与 Welford 稳定标准化 | `src/laundry_route_feats/washer_load_encoder/load_encoder.py` `src/laundry_route_feats/washer_load_encoder/contracts.py` | `tests/test_washer_load_encoder.py` |
| `取件签收防穿越守卫` | 过滤未来签收标签并计算 OOF 平滑目标编码 | `src/laundry_route_feats/pickup_leak_guard/watermark_shield.py` `src/laundry_route_feats/pickup_leak_guard/contracts.py` | `tests/test_pickup_leak_guard.py` |
| `履约漂移与退化桶监控` | 计算安全 PSI 偏移与空桶/零正样本切片覆盖指标 | `src/laundry_route_feats/turnaround_drift_watch/drift_monitor.py` `src/laundry_route_feats/turnaround_drift_watch/contracts.py` | `tests/test_turnaround_drift_watch.py` |
| `值班告警证据裁定与撤回` | 缺报/集中缺报/整片商圈缺报的告警范围裁定、待确认标记、同版基线钉住、更正重跑撤回与收据对账 | `src/laundry_route_feats/turnaround_drift_watch/duty_adjudicator.py` `duty_service.py` `alert_registry.py` `baseline_registry.py` `duty_scenario.py` | `tests/test_duty_alert_watch.py` `scripts/accept_duty_alert.py` |
| `商圈历史画像兜底器` | 执行温度缩放 ECE 校准与遥测超时/OOD 兜底替换 | `src/laundry_route_feats/zone_history_fallback/zone_fallback.py` `src/laundry_route_feats/zone_history_fallback/contracts.py` | `tests/test_zone_history_fallback.py` |
| `派单特征批编译器` | 编译掩码隔离的批次不变 8 维特征批并校对一致性 | `src/laundry_route_feats/dispatch_feat_builder/batch_compiler.py` `src/laundry_route_feats/dispatch_feat_builder/contracts.py` | `tests/test_dispatch_feat_builder.py` |
| `特征审计收据存储` | 落盘跨模块缓存失效计数、防穿越计数与原子清单 | `src/laundry_route_feats/laundry_feat_receipt/receipt_store.py` `src/laundry_route_feats/laundry_feat_receipt/contracts.py` | `tests/test_laundry_feat_receipt.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 算子世代生效边界重叠或闭区间双匹配：强制半开区间 `[effective_from, effective_to)` 并在提交前扫描激活区间交叉 | `src/laundry_route_feats/plant_schema_catalog/catalog_wal.py:20` | `tests/test_plant_schema_catalog.py::TestPlantSchemaCatalog::test_half_open_window_boundary_and_overlap_detection` |
| INV-02 | 并发提交世代推进时陈旧写入覆盖新版参数：SQLite `BEGIN IMMEDIATE` + `WHERE active_version = expected_version` 乐观锁拒绝陈旧提交 | `src/laundry_route_feats/plant_schema_catalog/catalog_wal.py:149` | `tests/test_plant_schema_catalog.py::TestPlantSchemaCatalog::test_optimistic_version_commit_rejects_stale_writer` |
| INV-03 | 遥测负荷序列含 `1e7 + 1e-4` 高偏置或全常数：Welford 单趟中心化在线归约，将 `eps` 置于 `sqrt(var + eps)` 内并对常数置零 | `src/laundry_route_feats/washer_load_encoder/load_encoder.py:21` | `tests/test_washer_load_encoder.py::TestWasherLoadEncoder::test_welford_high_offset_stability_vs_decimal_oracle` |
| INV-04 | 历史订单含 `signoff_ts >= obs_ts` 未来签收标签：严格半开水位线 `[obs_ts - lookback, obs_ts)` 过滤 + 确定性折外（OOF）目标编码 | `src/laundry_route_feats/pickup_leak_guard/watermark_shield.py:24` | `tests/test_pickup_leak_guard.py::TestPickupLeakGuard::test_watermark_rejects_future_and_boundary_signoff_leakage` |
| INV-05 | 某商圈/时段空桶或全负样本导致评估除零：显式区分 `EMPTY_BUCKET`/`ZERO_POSITIVE_BUCKET`/`ALL_POSITIVE_BUCKET` 并返回空集诊断码 | `src/laundry_route_feats/turnaround_drift_watch/drift_monitor.py:122` | `tests/test_turnaround_drift_watch.py::TestTurnaroundDriftWatch::test_zero_positive_and_all_positive_slices_safe` |
| INV-06 | 工厂遥测超时或 3.3 倍过载 OOD 触发 0.99 误判：温度缩放校准（降低 ECE）+ 超时/马氏距离 OOD 拒识并切换商圈历史画像 | `src/laundry_route_feats/zone_history_fallback/zone_fallback.py:93` | `tests/test_zone_history_fallback.py::TestZoneHistoryFallback::test_ood_overload_surge_triggers_damped_confidence_and_fallback` |
| INV-07 | 短长不一的取件槽位序列混拼批后特征改变：逐样本 `valid_mask` 严格屏蔽补齐位并按有效槽位数归一化 | `src/laundry_route_feats/dispatch_feat_builder/batch_compiler.py:64` | `tests/test_dispatch_feat_builder.py::TestDispatchFeatBuilder::test_batch_1_vs_batch_8_padded_invariance_within_1e6` |
| INV-08 | 算子世代或权重参数更新后继续复用旧特征缓存：缓存键绑定 `(generation_id, config_hash, upstream_digest)`，推进世代时跨 M2/M4/M6 级联失效 | `src/laundry_route_feats/pipeline.py:100` | `tests/test_pipeline_e2e.py::TestPipelineE2E::test_generation_advance_propagates_cache_invalidation_across_modules` |
| INV-09 | 工厂集中缺报时等齐会错过爆仓、剩余样本对比全网基线又误报；整片商圈缺报被静默；更正重跑不撤告警；基线换版并发混用分桶/比例 | 证据范围裁定（工厂级溢出即时告警 / 批次集中缺报清单 / 整片商圈 `PENDING_CONFIRMATION` / 残余 PSI 护栏拒绝）+ 每运行钉住单一 `BaselineSnapshot` + 稳定逻辑告警 id 的事务对账撤回 + 批次稳定收据重写 | `src/laundry_route_feats/turnaround_drift_watch/duty_adjudicator.py` `duty_service.py` `alert_registry.py` `baseline_registry.py` | `tests/test_duty_alert_watch.py`（含 `sample_data/duty_alert_cross_zone_batch.json` 22 项回读验收，`scripts/accept_duty_alert.py` 退出码 0） |
