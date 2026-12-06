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

## 2. 跨模块状态传播与只读降级

- 当 `plant_schema_catalog` 通过 `advance_generation_and_propagate` 推进算子世代时，显式失效 `washer_load_encoder`、`turnaround_drift_watch` 与 `dispatch_feat_builder` 中旧世代及旧 `config_hash` 的 SQLite 缓存条目，并在 `laundry_feat_receipt` 写入不可变收据与原子 JSON 清单。
- 当宿主机工作目录以只读模式挂载时，`core.laundry_db.resolve_writable_state_dir` 自动回退至系统临时目录，保证 SQLite WAL 与收据 JSON 正常写入。
