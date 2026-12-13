# 参赛作品说明：`scientific-multistep-analysis`（科研多步骤数据分析 Skill）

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

## 三、好效果：实测自检、多形态压测与相对基础 Agent 的改进依据

> **诚实声明**：官方 3 个固定评测案例及基础 Agent/Skill Agent 正式对照得分由平台评测环境统一运行生成，本说明**不编造任何平台评测分数**，仅报告本地可复跑的合成测试与故障注入实测结果，以及方法论层面的确定性机制对照。

### 1. 相对基础 Agent 的确定性增益机制

| 常见失败维度 | 无 Skill 基础 Agent 典型风险 | 加载本 Skill 后的确定性保障 |
|---|---|---|
| **清洗可核验性** | 即兴写 pandas 清洗代码，静默丢行或未记录规则 | 声明式 `cleaning_rules.json` + 逐步行数/分布对比 + `raw_row_id` 级异常账本 |
| **SQLite 安全性** | 直接 `sqlite3.connect(db)` 读写混合，忽略列内混入文本或孤立外键 | `?mode=ro` + `PRAGMA query_only=ON` + 写 SQL 拦截 + `typeof(col)` & `foreign_key_check` |
| **统计前提严谨度** | 跳过正态/齐性检验直接报单一 p 值，漏多重比较校正 | 组内 Shapiro-Wilk + Brown-Forsythe Levene 自动路由主检验 + 敏感性对照 + Holm/BH-FDR |
| **报告与数据同源** | LLM 口述或手抄数字进入 Markdown/JSON 引发口径漂移 | `{{metric_id}}` 自动回填 + `report_and_validate.py` 数值对账与 `output_contract` 机械闸门 |
| **预算与鲁棒性** | 从零手写绘图/校验易耗尽 64 步预算或因 `NaN`/空表/编码报错中断 | 预置测试过的 6 个 CLI 引擎，6–10 步即可跑完主链；Stage 0 早检查点防中途失联 |

### 2. 本地可复跑实测验证结果（均可通过 `scripts/self_check.py` 独立复现）

在 Python 3.13（`numpy 2.5.5`, `pandas 3.1.2`, `scipy 1.18.1`, `matplotlib 3.11.2`, `sqlite3 3.53.1`）下实测：

1. **10 项端到端与故障注入自检全部通过（`10/10 ALL_PASSED`）**：
   - `1_end_to_end_minimal_case`：在合成催化实验案例（`examples/minimal_case/`，25 行 CSV + 2 表 SQLite）上完整跑通 Stage 0 → 1b → 1 → 2 → 3 → 4，精准捕获表头尾部空格、1 行完全重复、1 处 `N/A`、1 处类型转换失败（`approx_82`）、1 处极端异常值（`98.5%`）、SQLite `REAL` 列混入 TEXT 及孤立外键；因异常值破坏组内正态性自动切换至 Kruskal-Wallis（$p = 0.00519$），生成 4 张通过非空白校验的 200-DPI PNG、`report.md`、`reproduce.sh` 与通过校验的 `result.json`。
   - `2_repeat_run_determinism`：两次独立重复运行产出**完全一致**的 `cleaned_data.csv` SHA-256 与全部统计指标。
   - `3–9 异常边界注入`：0 字节空 CSV、必需列/分组列/目标列缺失、GB18030 编码 + 分号分隔、混合类型逐行记录、零方差/除零保护、SQLite 拦截 `DELETE` 写语句与捕获错误 SQL 语法、严格 JSON 过滤/拒收 `NaN`/`Infinity` 均安全通过、零未捕获崩溃。
   - `10_drift_and_contract_detection`：人为注入报告数字漂移（`99.9` vs 真值 `70.5`）与缺失契约字段后，`report_and_validate.py` 准确返回退出码 `2` 并定位全部 2 处数值失配与缺失字段。
2. **多数据形态与规模压测实测耗时**：
   - **1,050 行 × 9 列连续回归形态**（含偏态特征与 20 行完全重复）：清洗 + OLS 回归 + 双重敏感性分析 + 回归/相关性双图验证，端到端耗时 **4.15 秒**。
   - **180 行 × 13 列宽表 + SQLite 形态**（特征量纲跨度 **2,893.89 倍** + 异方差 3 组）：SQLite 导出 + 清洗 + 自动识别量纲跨度预警 + 自动检出 Levene $p = 5.75 \times 10^{-10}$ 并切换 **Welch ANOVA** + 组间图/分布网格验证，端到端耗时 **4.47 秒**。
