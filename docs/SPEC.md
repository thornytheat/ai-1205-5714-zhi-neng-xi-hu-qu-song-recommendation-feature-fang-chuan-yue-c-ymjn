# 规格契约与数学定义 · `laundry_route_feats`

## 1. 数据与张量契约

### 1.1 算子世代与半开时间窗契约 (`plant_schema_catalog`)
- `OperatorGenerationSpec`：`(generation_id, version, effective_from, effective_to, config_hash, upstream_digest, params)`。
- 时间区间统一采用半开区间 `[effective_from, effective_to)`，要求 `effective_from < effective_to`。
- 任意两个激活世代 `A` 与 `B` 满足不重叠判定：`not (A.effective_from < B.effective_to and B.effective_from < A.effective_to)`；冲突直接返回 `409 OVERLAPPING_EFFECTIVE_WINDOW`。
- 版本提交采用 SQLite `BEGIN IMMEDIATE` + `WHERE active_version = expected_version` 乐观锁；版本陈旧返回 `409 STALE_VERSION_CONFLICT`。

### 1.2 洗护工厂遥测与 Welford 标准化 (`washer_load_encoder`)
- 干洗负荷率：`dry_clean_ratio = dry_clean_load / max(dry_clean_capacity, 1e-6)`
- 整烫负荷率：`pressing_ratio = pressing_load / max(pressing_capacity, 1e-6)`
- 综合负荷：`weighted_plant_load = (w_dry * dry_clean_ratio + w_press * pressing_ratio) / (w_dry + w_press)`
- Welford 单趟方差归约：
  - $\delta_k = x_k - \mu_{k-1}$，$\mu_k = \mu_{k-1} + \delta_k / k$，$M_{2,k} = M_{2,k-1} + \delta_k (x_k - \mu_k)$
  - $\sigma^2 = \max(0, M_{2,n} / n)$，$\text{std} = \sqrt{\sigma^2 + \varepsilon}$，默认 $\varepsilon = 10^{-8}$
  - 常数序列判定：$\sigma^2 \le 10^{-12} \cdot \max(1, |\mu|)$ 时置 `load_z_score = 0.0`。
- 数值容限：相对 50 位 `Decimal` Oracle 基线，方差绝对误差 `< 1e-10`。

### 1.3 防穿越水位线与 OOF 编码 (`pickup_leak_guard`)
- 因果窗口过滤：对于观测时刻 `obs_ts` 与回看跨度 `lookback_sec`，仅保留满足以下全部条件的订单：
  - `order_ts < obs_ts`
  - `signoff_ts is not None`
  - `(obs_ts - lookback_sec) <= signoff_ts < obs_ts`
- 折分配：`fold_id = sha256(order_id)[:4] % n_folds`，与输入顺序无关。
- 折外（OOF）贝叶斯平滑目标编码：样本 `i` 仅使用非所属折 `f != fold(i)` 的聚合统计量：
  $$\hat{p}_{\text{oof}}(i) = \frac{\sum_{j \in G_i, f_j \neq f_i} y_j + m \cdot \bar{y}_{-f_i}}{N_{G_i, -f_i} + m}$$
- 线上服务先验按 `(zone_id, slot_bucket, garment_tier)` -> `(zone_id, slot_bucket)` -> `zone_id` -> `global_prior` 四级层次回退。

### 1.4 漂移监控与退化桶状态码 (`turnaround_drift_watch`)
- PSI 计算：对非空观测切片统计直方图分布 $O_k$ 与基线 $E_k$，下限地板 $\varepsilon_{\text{psi}} = 10^{-6}$：
  $$\text{PSI} = \sum_k (\max(O_k, \varepsilon_{\text{psi}}) - \max(E_k, \varepsilon_{\text{psi}})) \ln\frac{\max(O_k, \varepsilon_{\text{psi}})}{\max(E_k, \varepsilon_{\text{psi}})}$$
- 显式状态码表：
  - `EMPTY_BUCKET`：样本数 `0` 或全非有限值，`psi_value = None`
  - `DEGENERATE_REFERENCE`：期望分布总和 `<= 0`
  - `ZERO_POSITIVE_BUCKET`：切片正样本数为 `0`，`recall / f1 / pr_auc_proxy = None`
  - `ALL_POSITIVE_BUCKET`：切片负样本数为 `0`
  - `SPARSE_BUCKET_SMOOTHED`：含空分箱但总样本 `> 0`
  - `OK`：正常完整分箱

### 1.5 温度校准与商圈兜底 (`zone_history_fallback`)
- 温度缩放校准概率：$p_{\text{cal}} = \sigma(\text{logit} / T)$，默认 $T = 1.38$，校验温度缩放后 ECE 不高于未校准（$T=1.0$）。
- OOD 马氏距离近似：
  $$d_{\text{ood}} = \sqrt{\frac{z_{\text{dry}}^2 + z_{\text{press}}^2 + z_{\text{dist}}^2}{3}}$$
- 触发兜底优先级：`MISSING_TELEMETRY_FALLBACK` -> `TELEMETRY_TIMEOUT_FALLBACK` (`age > 300s`) -> `EMPTY_SLOT_FALLBACK` (`slot_count == 0`) -> `OOD_FALLBACK_DISTRICT_PROFILE` (`d_ood > 3.25`)。

### 1.6 批次不变特征编译 (`dispatch_feat_builder`)
- 8 维输出向量：`[dry_clean_ratio, pressing_ratio, slot_capacity_ratio, on_time_prior, masked_mean_slot_util, masked_max_slot_util, masked_recency_slot_util, calibrated_confidence]`。
- 序列池化仅对 `valid_mask == 1` 的真实取件时段生效，补齐位 `0` 不参与均值、最大值与指数衰减权重和计算。
- 批不变性容限：`batch=1` 与混合长度补齐 `batch=8` 逐元素最大绝对误差 `< 1e-6`。

### 1.7 值班告警证据裁定与撤回 (`turnaround_drift_watch.duty_*`)
- 批次以 `batch_id` 为逻辑幂等键，快照带 `revision`；期望工厂名册来自显式 `roster` 或 `plants` 条目并集，条目支持 `reported=false`、`report_state/status ∈ {missing, telemetry_missing, uplink_failure, factory_gateway_down, ...}` 等宽容缺报记号，无任何负荷证据的条目按缺报处理。
- 告警码与范围：
  - `OVERFLOW_RISK`（`scope_type=plant`）：已上报工厂综合负荷 `weighted_load >= duty_overflow_load_threshold`（默认 1.0）即发工厂级 `ACTIVE` 告警；`>= duty_critical_load_threshold`（默认 1.25）为 `critical`。不等齐缺报工厂。
  - `COLLECTIVE_MISSING_REPORT`（`scope_type=batch`）：缺报工厂数 `>= duty_collective_missing_min_plants`（默认 2）且缺报占比 `>= duty_collective_missing_ratio`（默认 0.34）时发出，证据含全部缺报工厂、原因与受影响商圈；`missing_ratio >= 0.5` 时 severity=`alert`，否则 `warn`。
  - `ZONE_REPORT_MISSING_PENDING_CONFIRMATION`（`scope_type=zone`）：某商圈名册工厂全部缺报时置 `PENDING_CONFIRMATION`，评估 verdict 为 `PENDING_CONFIRMATION`（若无 ACTIVE 告警）。
  - `LOAD_DRIFT` / `ZONE_LOAD_DRIFT`：仅在覆盖率完整且样本数达到 `duty_psi_min_sample_count`（默认 12）/ `duty_zone_psi_min_sample_count`（默认 3）且 PSI severity 为 `warn/alert` 时发出。
- 误报护栏：覆盖率不完整时，对“剩余已上报样本 vs 全网基线”计算的残余 PSI 只写入 `psi_diagnostic` 与 `guardrail_rejections[code=RESIDUAL_PSI_VS_NETWORK_BASELINE_WITH_MISSING]`，**不得**产生 `LOAD_DRIFT` 告警；样本不足时记 `INSUFFICIENT_SAMPLES_FOR_PSI_ALERT`。
- 基线同版不变量：每次评估先解析唯一 `BaselineSnapshot(baseline_id, version, bin_edges, expected_probs, config_hash)`，分桶 `_assign_bin` 与参考比例归一化、PSI 计算、全部告警的 `baseline_ref` 与运行记录均使用该同一对象；基线版本表 `load_baseline_versions` 内容不可变（同 id+version 不同 hash 返回 `409 BASELINE_VERSION_CONFLICT`），活动游标 `load_baseline_cursor` 乐观锁推进。请求可显式钉 `baseline_id + baseline_version`，换版并发时旧快照评估仍落旧版分桶与比例。
- 生命周期与撤回：逻辑告警 id = `alt_<sha256({batch_id, alert_code, scope_type, scope_id})[:16]>`，跨重跑稳定。每次运行在单事务内对账：新证据插入 `duty_alert_records` 并写 `RAISED`/`MARKED_PENDING` 事件；存活告警刷新证据与基线钉住并写 `REAFFIRMED`；消失的 OPEN 告警中，`ACTIVE` 者置 `WITHDRAWN`（更正批次 `is_correction=true`/含 `corrections`/revision 推进时 `closure_reason=CORRECTED_DATA_OVERTURNED`，否则 `RERUN_RECONCILED`）并写 `WITHDRAWN` 事件，`PENDING_CONFIRMATION` 者置 `CLEARED`（`MISSING_REPORT_RESOLVED`）并写 `CLEARED` 事件；已终态记录不重复关闭（同快照重跑幂等）。
- 派单收据：值班评估以稳定 `receipt_id = rcpt_duty_<sanitize(batch_id)>` 调用 `LaundryFeatReceiptService.record_receipt`（同批重跑 upsert 同一 SQLite 行与原子 JSON 清单），`psi_status ∈ {DUTY_HAS_ACTIVE_ALERT, DUTY_PENDING_CONFIRMATION, DUTY_ALL_CLEAR}`，`details.duty` 含 `run_id/revision/verdict/baseline_ref/coverage/raised/reaffirmed/withdrawn/cleared/active_alert_ids/pending_confirmation`；撤回条目带 `alert_id/alert_code/scope_id/closure_reason/withdrawn_run_id`，回读收据与 `receipts/<id>.json` 清单均可验证撤回。
- 验收样本：`sample_data/duty_alert_cross_zone_batch.json`（同一 `BATCH-DUTY-2611-CROSSZONE` 的 t0 缺报快照与 t1 更正重跑快照 + 基线 v1/v2），验收器 `turnaround_drift_watch.duty_scenario.run_duty_scenario_acceptance` 与 `scripts/accept_duty_alert.py` 回读告警表、事件表、收据 API 与 JSON 清单，22 项检查全部通过为验收标准。

## 2. 跨模块状态传播与只读降级

- 当 `plant_schema_catalog` 通过 `advance_generation_and_propagate` 推进算子世代时，显式失效 `washer_load_encoder`、`turnaround_drift_watch` 与 `dispatch_feat_builder` 中旧世代及旧 `config_hash` 的 SQLite 缓存条目，并在 `laundry_feat_receipt` 写入不可变收据与原子 JSON 清单。
- 当宿主机工作目录以只读模式挂载时，`core.laundry_db.resolve_writable_state_dir` 自动回退至系统临时目录，保证 SQLite WAL 与收据 JSON 正常写入。
