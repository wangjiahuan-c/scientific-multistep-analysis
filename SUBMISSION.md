# 参赛作品说明：`scientific-multistep-analysis`（科研多步骤数据分析 Skill）

- **GitHub 公开仓库**：https://github.com/wangjiahuan-c/scientific-multistep-analysis （免登录可公开访问，根目录含完整 `SKILL.md`、`SUBMISSION.md`、`scripts/`、`references/`、`templates/`、`examples/`）

## 一、好任务：解决什么真实问题，为什么值得做

在真实科研场景中，研究者交付给 Agent 的往往不是单步干净的编程题，而是原始实验表格、多表 SQLite 数据库、数据字典和一句复合分析需求：“先核对字段、清洗缺失值/重复行/异常值，再比较组间差异或拟合回归，出图并写一份能直接放进组会或论文补充材料的分析报告。”

这类多步骤分析链条（**导入对齐 → 规则化清洗 → SQLite 核查 → 假设校验统计 → 防失真可视化 → 同源报告回填与契约校验**）中，任何一步发生隐蔽失配都会沿链条放大到最终结论。无 Skill 约束的基础 Agent 在此类任务中反复出现六类高危失真：

1. **盲信名称而非真实文件**：面对知名公开数据集的修订变体或带重复行的真实快照，凭记忆引用教科书数字而非读取磁盘实际文件。
2. **静默清洗与失真**：未记录规则优先级便执行 `dropna()` / `drop_duplicates()` / `to_numeric(errors='coerce')`，事后无法追查丢弃了哪些行、清洗前后分布偏移了多少，或直接删掉潜在真实极端值而不做敏感性分析。
3. **SQLite 隐蔽类型污染与误写风险**：SQLite 动态类型允许在 `REAL`/`INTEGER` 列中混入 `'NA'`、`'approx_82'` 等文本；基础 Agent 很少检查 `typeof(col)` 或 `PRAGMA foreign_key_check`，甚至可能意外修改原始库。
4. **跳过统计前提校验**：不检验组内正态性与方差齐性就直接跑经典 ANOVA / Student $t$，漏报效应量、置信区间和多重比较校正（Holm-Bonferroni / BH-FDR）。
5. **图表失真与报告数字漂移**：条形图截断零基线、未标样本量 $n$ 与误差线口径；或正文报告手抄数字与底层计算结果不一致（转录漂移）。
6. **契约违约与预算耗尽**：忽略 `/input/case.json` 中的 `output_contract`、`case_id` 或写入非标准 JSON（`NaN`/`Infinity`）；或在 64 步 / 900 秒预算内反复调试样板代码导致最终未能落盘有效结果。

因此，把科研多步骤分析固化为一套**可审计、防漂移、失败可定位、零隐藏依赖的模块化 Skill**，对真实科研复用与评测增益都具有直接价值。

---

## 二、好作品：方案设计、核心流程、输入输出与适用边界

本作品提交一个完整的 UTF-8 纯文本 Skill 包（核心入口为 [SKILL.md](SKILL.md)，配套 8 个模块化 Python 脚本、5 份按需加载参考规范、3 个模板与 1 套可运行合成最小示例，共计 26 个纯文本文件，无任何二进制文件或外部凭证）。

### 1. 六阶段可审计流水线与核心脚本

| 阶段 | 脚本 | 核心机制与产物 |
|---|---|---|
| **Stage 0 接入与早检查点** | `scripts/intake_discover.py` | 扫描 `/input` 计算全部原始文件 SHA-256（`raw_snapshots.json`）；自动嗅探编码（UTF-8/BOM/GB18030/Latin-1）与分隔符；识别空表、无表头 CSV、混合类型、重复行；解析 `/input/case.json` 的 `case_id` 与 `output_contract`；立即写入诚实的初始检查点 `/app/output/result.json`（`status: "in_progress"`）。 |
| **Stage 1b SQLite 只读审计** | `scripts/sqlite_audit.py` | 强制以只读 URI（`?mode=ro`）与 `PRAGMA query_only=ON` 打开数据库并拦截任何写/DDL 语句；审计全部表结构、`PRAGMA foreign_key_check`、主键唯一性以及每列 `SELECT typeof(col)` 存储类型分布（捕获数值列中混入的文本）；记录每条只读 SQL 的源码、耗时、行数与导出 CSV 的 SHA-256（`sqlite_audit.json`）。 |
| **Stage 1 声明式清洗与审计** | `scripts/clean_and_audit.py` | 按固定优先级执行 `cleaning_rules.json`（1.字段对齐 → 2.逐格类型转换与单位换算 → 3.重复行策略 → 4.缺失值策略 → 5.值域核查与 IQR/MAD/z-score 异常值标记）；默认 `flag_only` 不静默删数据；输出 `cleaned_data.csv`、`cleaning_audit_log.json`（逐步行数变化与清洗前后分布对比）、`schema_mapping.json`、`sensitivity_masks.json`、`anomaly_register.json`。 |
| **Stage 2 前提校验统计引擎** | `scripts/stat_analyze.py` | 计算描述统计（含精确 $t$ 分布 95% CI、中位数/IQR、偏度/峰度）与跨特征量纲差异预警（$>100\times$）；**组内逐组检验** Shapiro-Wilk / D'Agostino 正态性与 Brown-Forsythe Levene 方差齐性，据此自动选择 Student $t$ / Welch $t$ / Mann-Whitney U 或经典 ANOVA / Welch ANOVA / Kruskal-Wallis，并始终同步给出参数/非参数对照、效应量、Holm-Bonferroni 与 BH-FDR 事后校正；支持 Pearson/Spearman/Kendall 相关性（含非线性/异常值分歧标记 $|r-\rho|>0.15$）、OLS 线性回归（$R^2$、调整 $R^2$、RMSE、MAE、VIF、残差正态性、Breusch-Pagan、Cook's $D$）、分类卡方/Fisher 精确检验；联动 `sensitivity_masks.json` 自动跑剔除重复行/异常值敏感性对照；输出扁平 `Metric-ID` 注册表（`stats_results.json`）。 |
| **Stage 3 防失真可视化引擎** | `scripts/plot_builder.py` | 强制无头后端 `Agg`、色盲友好 Okabe-Ito 配色、固定随机种子（确定性散点抖动）；支持 `group_compare`（箱线图+原始散点+组样本量 $n$+检验副标题）、`corr_heatmap`（固定 $[-1,1]$ 对称色标）、`scatter_reg`（散点+OLS+95% CI+残差诊断双面板）、`dist_grid`、`audit_flow`（严格零基线柱图）；输出 200 DPI PNG 后自动执行像素方差/尺寸非空白机械校验并写入 `figures_manifest.json`。 |
| **Stage 4 同源回填与契约闸门** | `scripts/report_and_validate.py` | 从各阶段 JSON 直接程序化回填模板中的 `{{metric_id}}` 占位符生成 `report.md` 及 `backfill_manifest.json`（杜绝手抄漂移）；支持内联断言与 `result.json` 关键指标反向数值核对；严格按 RFC 8259 校验 `/app/output/result.json`（禁止裸 `NaN`/`Infinity`）、核验 `case_id`、全部 `output_contract` 必需字段、引用产物路径真实存在性（`validation_report.json`），并生成可一键复跑的 `reproduce.sh`。 |

### 2. 环境依赖与调用方式

- 仅依赖 Python 3.9+ 标准库（`sqlite3`、`json`、`csv`、`hashlib` 等）与常规科学计算库（`numpy`、`pandas`、`scipy`、`matplotlib`）；不依赖 `seaborn`、`statsmodels` 或外网服务。
- 平台评测安装至 `/skills/weekly-skill` 后，Agent 按 `SKILL.md` 六步命令即可串通 `/input` → `/app/work` → `/app/output`；用户或复核者亦可在 Skill 根目录运行 `python3 scripts/self_check.py` 一键复核全套能力。

### 3. 适用边界与不适用情况

- **适用**：中小规模科研表格（CSV/TSV/JSON/Excel/Parquet）、SQLite 关系型实验数据库、组间差异比较、相关与线性回归建模、需要严格可复算证据链与契约化 JSON/报告交付的分析任务。
- **不适用**：超内存分布式大数据仓库、深度学习 GPU 训练、专门时间序列计量模型（如状态空间/ARIMA）、仅靠观测数据得出因果结论，或依赖闭源商业统计软件的场景。遇到缺失材料或无法解释的数据异常时，本 Skill 严格标记 `partial` / `needs_human_review`，绝不补造数据。

---

## 三、好效果：实测自检、同输入 A/B 对照与确定性改进依据

> **诚实声明**：官方 3 个固定评测案例及基础 Agent/Skill Agent 正式对照得分由平台评测环境统一运行生成，本说明**不编造任何平台评测分数或未实测的基线数据**，仅报告本地可复跑的同输入 A/B 对照与 13 项自检实测结果。

### 1. 相对历史高分版 A（#159642）的核心修复与同输入 A/B 对照

| 同输入验证场景 | 旧版 A（#159642） | 候选版 B（当前提交） |
|---|---|---|
| **主分析 30 行 + 敏感性 27 行合并与调换文件顺序** | `load_merged_metrics` 后读覆盖前读；调换文件顺序主结论从 `n=27` 变成 `n=30` | 未命名冲突直接抛 `MetricCollisionError` 拒绝覆盖；显式 `primary.*` / `sensitivity.*` 命名后调换文件顺序报告 **逐字节一致** |
| **正文未写隐藏标记但数字错误（`n=300、均值 999 mg` vs 真值 `30 / 9`）与数值容差** | `reconcile_report_and_metrics` 返回 `passed=true, checks_count=0`；默认 `rtol=1e-3, atol=1e-3` 将 `999` 与 `1000`、`0.0496` 与 `0.0504` 判为相符 | 零核对拒绝报 `passed=true`（标 `unverified_zero_checks`）；正文可见数字扫描直接定位 `n=300` 与 `均值 999`；整数精确比（`999 != 1000`）、显示精度与未舍入方向/显著性阈值守卫拦截 `0.0496 != 0.0504` 与方向翻转 |
| **多表 SQLite JOIN 重复计权**（10 个受试者连明细表膨胀为 14 行，高值个体重复 5 次） | 无多表连接重复计权检测，直接对连接行求均值造成偏移 | `sqlite_audit.py` 自动捕获 `sqlite_join_fanout_duplicate_weighting`（14 行 vs 10 个唯一受试者，1.4× 膨胀）；`independent_raw_verification` 从原库独立复算拦截重复计权，实体粒度聚合查询零误报通过 |
| **单条 SQL 查询失败但其余问题可完成** | 缺少工单问题索引与分题回答/不可答契约核验 | `intake_discover.py` 生成 `question_index.json`；Q2 失败后保留 Q1 完整清洗/统计/报告，`result.json`（`status="partial"` + 具体 `unanswerable_reason`）通过 Stage 4 机械校验 |

### 2. 本地可复跑实测验证结果（可通过 `python3 scripts/self_check.py` 独立复现）

在 Python 3.12（`numpy 2.5.5`, `pandas 3.1.2`, `scipy 1.18.1`, `matplotlib 3.11.2`）下实测：

1. **13 项端到端、故障注入与防串用自检全部通过（`13/13 ALL_PASSED`）**：
   - `1–10` 原有全套测试（端到端最小案例、重复运行确定性、空 CSV、缺失列、GB18030 分号编码、混合类型转换、零方差除零、SQLite 只读防写、严格 JSON `NaN` 拦截、漂移与契约检测）全部保持通过（零退步）。
   - `11_namespace_isolation_tolerance_and_visible_reconcile`：验证冲突拒绝、命名空间调序不变、`999!=1000`、`0.0496!=0.0504`、方向翻转、无标记错误正文定位及零核对诚实拒绝。
   - `12_sqlite_join_duplicate_weighting`：验证多表 JOIN 重复计权（14 行 vs 10 个唯一主体）检出与独立原始库核验。
   - `13_partial_query_failure_preservation`：验证一条 SQL 失败时保留已回答问题结果与诚实 `partial` 交付通过校验。
