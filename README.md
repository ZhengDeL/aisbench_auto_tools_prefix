# AISBench 自动化压测工具

[v2026.12.24](https://github.com/ZhengDeL/aisbench_auto_tools_prefix/releases/tag/v2026.12.24) · 发布分支 `release/v2026.12.24`

基于 AISBench，对已部署的模型服务执行固定并发测试和并发摸高，支持前缀缓存、GSM8K 精度测试，以及多个独立服务并行测试。每份配置独立执行，分别保存结果、日志和原始数据。

原生仓保留在 `aisbench_auto_tools_prefix/`，自动化代码位于 `automation/`。运行时使用原生代码副本，配置、缓存和结果均写在原生目录之外，便于后续同步上游。

原生代码固定在[原仓 `main` 的提交 c8af996](https://github.com/rayn-zzz/aisbench_auto_tools_prefix/commit/c8af996bdbcd2e665675c8e3e282671fdb7c95bf)，其中已包含日志重复解析修复及新的数据集选项。原生子树与该提交完整一致，来源及后续同步方法见 [更新原生仓](automation/README.md#更新原生仓)。

本版从 `release/v2026.12.17` 分支的 `9623946` 构建，保留零前缀摸高复测的数据隔离修复。管理进程异常退出后，存活的工作进程继续更新批次汇总。旧批次也可[手动重建汇总](#恢复批次汇总)。

摸高可分别设置 TTFT 和 TPOT 的相对容差，还可选择快速模式减少边界复测。默认仍按原阈值判断，每端独立确认 2 次。

自动生成的普通 `normal` 摸高在探索、确认和重试时逐轮生成数据，并为每次主测配置独立的 `cache_salt`，用于 vLLM 的跨轮缓存隔离。要验收零缓存命中，可启用 `strict_cold_cache=true` 并核对 Prefill 缓存计数。

摸高的 `PEAK_SLA_METRIC` 支持 `avg`、`p50`、`p75`、`p90`、`p99`，默认使用均值。合并 CSV 在原 29 列之后追加对应主测窗口的 Min、Max、Median（P50）、P75、P90、P99。TTFT 和 TPOT 的 P90 沿用原列，标准性能表共 75 列。每任务的 `all_results.csv` 保留 23 列。

本版继续支持稳态统计、定向预热、缓存指标和失败结果索引。

- 通过配置选择全程或稳态统计，分别核对全量请求和稳态样本；没有有效稳态时明确报错。
- 缓存计数按目标模型和 rank 隔离，queries 与 hits 使用同一次响应，避免跨模型串值及采样不一致。
- 定向预热分别报告路由验证、缓存验证和额外请求数，校验不通过时停止该轮。
- 配置加载失败也保留批次状态、失败索引和日志；自定义输出目录可从索引定位。

## 获取版本

```bash
git clone --branch v2026.12.24 https://github.com/ZhengDeL/aisbench_auto_tools_prefix.git
cd aisbench_auto_tools_prefix
```

该命令获取发布标签对应的固定源码。已有部署请先保留自己的配置和结果；发布新版本不会自动更新服务器上的旧目录或容器。

## 运行条件

- Linux、Bash、Python 3.7 或更高版本、Docker。
- 已启动且可从压测主机访问的模型服务。
- 本机可读取的模型 tokenizer 目录，以及与宿主机架构匹配的 AISBench 镜像。

默认镜像：

```text
ghcr.io/aisbench/aisbench_benchmark:v3.1-20261013-master-openeuler24.03-py311
```

脚本启动的是 AISBench 压测客户端容器，模型服务需提前部署。

## 配置与启动

日常使用只需编辑配置文件，不需要先执行 `source`。主要配置项如下，完整参数参考位于配置文件末尾。

| 配置项 | 填写内容 |
|---|---|
| `MODEL_NAME` | 服务提供的模型名称或别名 |
| `MODEL_HOST_PATH` | 压测主机上的模型 tokenizer 目录 |
| `HOST_IP`、`HOST_PORT` | 模型服务地址和端口 |
| `API_URL`、`API_KEY` | 可选的服务基址和鉴权；网关带路径时填写基址，示例见下文 |
| `NPU_NUM` | 吞吐归一化使用的卡数或 NPU 芯片数，报告时注明口径 |
| `POD_INFO` | 可选的后端缓存计数端点；为空时不采集，不自动使用模型服务端口 |
| `PERF_SUMMARIZER` | 性能统计模式：`default_perf` 为全程统计，`stable_stage` 为稳态统计 |
| `PEAK_SLA_METRIC` | 摸高判定指标可选 `avg`（均值，默认）、`p50`、`p75`、`p90`、`p99` |
| `PREFILL_RANK_WARMUP_URL` | 可选的直连 Prefill 预热入口；不需要定向预热时留空 |
| `SCENARIOS_JSON` | 输入长度、输出长度、并发、摸高阈值等测试场景 |

仓库中的地址、模型名和路径均为示例，使用前应填写实际值。默认 `config.env` 包含两组 64K 输入场景、固定并发和摸高。首次检查流程时，建议先编辑小规模示例：

```bash
vi automation/examples/test_a.env
bash run_benchmark.sh automation/examples/test_a.env
```

该示例配置输入 1024、输出 512、固定并发 4，不进行摸高。默认主测试请求数为 `4 × DATA_NUM_MULTIPLIER(4) = 16`；配置长度与实际 token 数可能因 tokenizer 和聊天模板而不同。

使用默认配置时，在仓库根目录运行：

```bash
vi config.env
bash run_benchmark.sh
```

不带参数时自动读取入口脚本同目录的 `config.env`；当前 shell 已导出的受支持全局参数可以覆盖文件中的值。需要隔离这些值时，显式指定配置：

```bash
bash run_benchmark.sh ./config.env
```

通常填写 `HOST_IP` 和 `HOST_PORT` 即可。使用 `API_URL` 时，应填写服务基址，例如 `http://192.168.1.10:8000/` 或 `http://192.168.1.10:8000/gateway/`。默认镜像会追加 `v1/chat/completions`，不要在基址中重复填写 `/v1/` 或完整聊天接口。地址与配置优先级见 [配置说明](automation/README.md#配置加载与优先级)。

### 严格冷缓存场景

在生成普通性能数据的 0% 前缀场景中，可设置 "strict_cold_cache" 为 true，并通过 run_benchmark.sh 启动。每条输入带有唯一前缀，每轮使用独立的 cache_salt。工具根据 Prefill 的主测增量判定冷缓存，缺少查询证据或出现命中时该轮无效。POD_INFO 含多个端点时，使用 PREFILL_RANK_WARMUP_URL 指定其中的 Prefill 端点。

`dataset_type=prefix_cache`、`repeat_rate=0`、`prefix_test=true` 是另一种合法组合：原生仍执行前缀准备和主测；没有有效共享前缀时，额外定向预热记为 `not_applicable`，发送 0 条额外请求。共享比例为 0 不等于清空服务缓存，也不保证实测命中率为 0。工具不会自动调用 `reset_prefix_cache`；手动清理的顺序及返回值说明见[缓存清理](automation/README.md#手动清理缓存)。

### 稳态性能测试

在使用的完整配置文件中设置：

```bash
export PERF_SUMMARIZER=stable_stage
```

随后照常运行 `bash run_benchmark.sh ./config.env`。不需要修改原生目录的 `config.py`；固定并发和摸高主测都会采用稳态统计。默认值仍为 `default_perf`，不同服务的配置可以分别选择。

稳态模式只改变指标的统计窗口，不自动增加请求数，也不启用持续压测。完整请求的执行情况仍单独核对；CSV 中的请求数、延迟及吞吐来自选中的稳态子集。前缀准备使用普通统计，避免用少量准备请求寻找稳态；精度评分保持原流程。没有形成有效稳态时，该轮不会作为有效结果或摸高通过点。详细口径见[稳态统计](automation/README.md#稳态统计)。

## 多个服务并行测试

配置文件名可以自定，例如 `dsv4.env`、`qwen.env`。每份文件都包含完整的全局参数和场景，运行时自动加载：

```bash
bash run_benchmark.sh ./dsv4.env ./qwen.env
```

一份配置对应一个任务、一个专用 AISBench 容器；传入三份配置就启动三个，四份就启动四个。默认容器名为 `aisbench-<配置名>-<批次号>`。各任务并行执行，每个任务内部的测试轮次顺序执行。

并行配置必须指向不同的独立服务。同一有效主机和端口不能同时测试，换模型别名或 URL 路径也不能绕过检查。不同域名或代理实际共用同一后端时，应填写相同的 `SERVICE_ID`。互斥检查仅协调本压测主机上的本工具，其他主机的流量仍需自行协调。

## 目录与结果

```text
仓库根目录/
├── run_benchmark.sh             # 启动入口
├── config.env                   # 默认配置，末尾附参数参考
├── aisbench_auto_tools_prefix/  # 原生仓
├── automation/                  # 自动化模块、使用说明和配置示例
└── outputs/default/<批次号>/    # 本批次结果与日志
```

启动和结束时会打印批次目录。单份与多份配置使用相同结构：

```text
outputs/default/<批次号>/
├── batch_state.json
├── batch_results.json
├── batch_results.csv
├── merged_metrics.csv
├── logs/                       # 日常只看对应API的这一份日志
│   ├── dsv4__<模型名>.log
│   └── qwen__<模型名>.log
└── tasks/
    ├── dsv4__<模型名>/
    │   ├── dsv4__<模型名>__all_results.csv
    │   ├── dsv4__<模型名>__execution.log
    │   └── result_index.json
    └── qwen__<模型名>/...
```

每组有自己的 CSV 和日志；批次汇总保留任务、模型、服务和原始文件位置，不将不同服务的吞吐相加或延迟平均。设置 `HOST_OUTPUT_DIR` 后，任务数据写入指定目录，批次索引和 API 日志仍在根目录的 `outputs/default/<批次号>/`；从 `batch_results.json` 和任务 `result_index.json` 查看实际数据路径。原生目录下的 `outputs/` 不是自动化入口的结果位置。

固定测试的 `passed` 表示执行及适用的数据完整性检查通过，不代表满足摸高 SLO。摸高在给定的初始 `min..max` 内先测整数中点并二分，不预先倍增，也不假定上界已经失败。`PEAK_HARD_CAP=0` 时，实测初始上界通过后进入新窗口 `(max, 2×max]`，仍先测中点；例如 200 通过后先测 300，不直接跳到 400。`PEAK_HARD_CAP=1` 则在配置上界封顶；`min` 是可向 `floor` 下探的软下界。详见 [摸高算法](automation/README.md#摸高算法与终态)。

### 并发摸高与分项容差

按 TTFT 与 TPOT 分别设置相对容差。两项默认均为 0，使用同一统计口径和窗口。以下示例给 TTFT 2% 容差，TPOT 保持严格判定。

```bash
export PEAK_TTFT_TOLERANCE=0.02
export PEAK_TPOT_TOLERANCE=0
```

场景 JSON 可写 `"peak_ttft_tolerance": 0.02` 和 `"peak_tpot_tolerance": 0`。每项依次查找场景分项、场景共用 `peak_slo_tolerance`、全局分项、全局共用 `PEAK_SLO_TOLERANCE`，全部省略时为 0。显式 0 覆盖上层容差。比例须为 0 到 1 的有限数值。TTFT 的配置单位为秒，TPOT 为毫秒。基础门槛 13 秒和 30 毫秒在此例中的有效上限为 13.26 秒和 30 毫秒，两项等于上限都可通过。任一启用项超出自己的上限都判为超限。

独立矩阵命令行支持 `--ttft-tolerance` 和 `--tpot-tolerance`。共用 `--slo-tolerance` 指定两项的命令行默认值，同一命令行内分项优先。Python 配置和 `--cases-json` 可写 `ttft_tolerance` 与 `tpot_tolerance`。轨迹与报告里的 `slo_tolerance` 保留共用回退值，实际比例查看 `ttft_tolerance`、`tpot_tolerance`，实际门槛查看 `effective_limits`。`strict_slo_passed` 始终按两项原始阈值计算。容差只作用于延迟判定，原始测量和 `merged_metrics.csv` 的 75 列保持不变。

### 快速摸高与默认确认

设 `export PEAK_CONFIRM_RUNS=0` 或在场景中设 `"peak_confirm_runs": 0` 即可启用快速模式。该模式没有额外的边界复测，延迟超限会收紧搜索区间。主测发生可识别的临时请求故障时，在预算内按相同并发最多重测一轮，保留失败记录。自动生成数据时，每轮都应用 `PEAK_CONFIRM_MIN_REQUESTS` 的请求下限，默认 100。

快速模式达到配置精度后返回 `peak_estimated`。两种模式在配置的硬上限通过时均返回 `peak_capped`，此时更高并发的表现仍未知。查阅 `highest_estimated`、`highest_confirmed` 和实际轮次可区分估计值与独立确认结果。

默认模式的 `peak_confirmed` 表示通过和超限两端都完成独立确认，边界达到配置精度。临界候选复测出现 SLO 不通过时，会继续寻找更低的稳定点；例如 35 波动而 34 的独立复测全部通过，可保留 34 的真实结果，但若更高边界仍波动，终态仍为 `peak_unstable`，不能把 34 写成已确认的最高并发。预算、请求失败和执行错误仍分别记录。23 列指标的单位、空值及选中轮次规则见 [结果说明](automation/README.md#结果与数值口径)。

## 排查与维护

**每个 API 只看一份日志：`logs/<配置名>__<模型名>.log`。** 同一个 API 的多个场景、固定并发、前缀测试及摸高轮次按执行顺序追加到这份文件，不必逐轮找文件。不同 API 分别保存，启动和结束时打印各自的实际路径。

每轮 AISBench 原生日志按原始字节完整保存，内容、进度、换行、表格、警告和错误均不改写。工具的流程说明只放在轮次前后，不插入原生正文。运行时即可跟踪这份日志：

```bash
bash run_benchmark.sh ./service.env

# 在另一个终端查看；替换为启动时打印的实际文件路径。
tail -n 50 -f 'outputs/default/<批次号>/logs/service__<模型名>.log'

# 只需要业务摘要时，主动指定 summary。
bash run_benchmark.sh --console summary ./service.env
```

脚本自动保存日志，无需再用 `tee` 创建另一份 `benchmark.log`。默认终端显示全部任务详情，切换 API 时标明来源，结果表整块显示；`--console summary` 只减少终端显示，不影响每个 API 的完整日志。显式 `--console auto` 仍按 TTY 选择显示模式。

内部来源清单、显示传输文件及预检诊断放在 `logs/.diagnostics/`，原始测量文件继续留在任务目录，供故障和数值核查。它们不是另一套日常日志入口；已有批次和原生源文件不会被删除。具体规则见 [日志排查与保留](automation/README.md#日志排查与保留)。

管理器被强杀后，容器中的请求可能仍在执行。不要删锁、改容器名或换输出路径绕过隔离，应按 [恢复规则](automation/README.md#服务隔离容器与取消) 核对原任务和完整容器 ID。日志、配置和原始结果可能含真实地址、请求内容或凭据，分享前需单独审查。

日常调整服务和测试场景只需修改配置。新增功能时修改 `automation/core/` 中对应模块。原生目录只随选定源提交同步更新，方法见 [更新原生仓](automation/README.md#更新原生仓)。复测隔离和汇总恢复用例在 `automation/tests/`。历史数据回放、发布检查工具和 CI 配置保留在维护者本地。

更换镜像、上游或模型后，应重新检查请求参数、运行流程，并将 CSV 与对应原始结果核对。运行模块保留结果核对入口，使用方法见 [验证与发布](automation/README.md#验证与发布)。

## 恢复批次汇总

新批次默认忽略终端挂断信号 `SIGHUP`。管理进程被强杀后，仍在运行的工作进程会根据已落盘的固定测试、摸高轮次和终态更新 `merged_metrics.csv`。下次启动遇到旧活动记录且确认可安全解除隔离时，也会尝试恢复旧批次汇总。

在原压测机上使用新版本入口，传入保留原始证据的旧批次目录。兼容 `v2026.12.17`，无需模型、配置文件或 Docker。

```bash
bash run_benchmark.sh --rebuild-metrics "/path/to/outputs/default/批次号"
```

请把整个路径替换为实际批次目录。命令只重建顶层 CSV，并将行数和文件摘要写入 `metrics_recovery.json`。它不会发请求、补跑未完成轮次、改变批次结论或释放资源锁。原管理进程仍存活时会拒绝操作。旧版工作进程若仍在运行，待新数据落盘后可再次执行。详见[恢复条件与限制](automation/README.md#恢复批次汇总)。

## 验证范围

v2026.12.24 在 Linux/aarch64 上使用隔离的模拟负载，验证终端关闭、管理进程强杀、两任务同时恢复及下次启动重建。历史全程和稳态数据回放覆盖固定结果、摸高轮次和终态，恢复后的标准 75 列 CSV 与正常汇总逐字节一致。另对一个旧版批次做了只读恢复核对。本轮未向模型发送压测请求。

v2026.12.17 通过 92 项本地回归。开发期间在专用服务运行 19 个任务，覆盖全量与稳态、均值及四种分位、独立容差、复测、缓存与故障处理。输入目标为 256 或 512 token，输出目标为 16 token，实测配置并发最高为 4。主测共 492 条请求，其中两条失败由测试代理主动注入。汇总表 46 行、75 列，25 个有效测量窗口的时间戳复算与原生结果一致。

最终代码修复 TTFT 等于毫秒上限时的浮点误判。修复后新跑的 2 个任务计入上述 19 个任务，另对全部 23 个有效摸高窗口按 5 种统计口径回放。以上为功能验证，未测服务容量上限和长时稳定性。

v2026.12.15 完成了逐轮生成、请求隔离、严格冷缓存、历史 SLA 和中断汇总的本地回归。模拟的 100 并发摸高包含一次探索和两次确认，每轮 400 条输入。另用锁定原生脚本与客户端替身核对数据生成、请求配置和原生结果解析。真实服务的缓存命中率和延迟仍需实测。

v2026.12.09 使用历史全程及稳态原生结果回放新增 SLA 与合并 CSV，覆盖固定测试、摸高探索、复测及最终结果。原有列逐项对照，任务 CSV 按字节核对。P50、P75、P99 的 SLA 功能验收使用历史数据回放。

v2026.12.08 的 P90 改动已在 Linux/aarch64 上使用指定 AISBench 镜像完成并发 1 的流式固定测试、摸高探索和独立确认。探索和确认均记录所选 P90 列。16 条主测请求成功，任务和批次 CSV 已与原始请求数据核对。这次试跑的并发硬上限为 1。

v2026.12.03 的既有回归在 Linux/aarch64、宿主机 Python 3.9 和默认镜像 Python 3.11 环境验证。完成 116 项稳态、预热、缓存、输出与汇总回归，88 项日志和进程检查；独立的上游 PR #34 在镜像内完成 36 项回归。真实模型测试覆盖 0% 和极小共享前缀、全程与稳态统计、默认 100 请求确认下限及累计计数；CSV 与原始结果、请求明细、缓存计数分别核对，原生日志片段按字节核对。定向预热、严格冷缓存、自定义输出等既有实测证据继续保留。

v2026.12.03 的实测配置输入 128 或 512、输出 8 或 16 token，并发 1；前一版验证范围为输入 128–2048、输出 16–64、并发 1–5。摸高实测仅验证硬顶 1 的探索及确认流程，没有进行服务容量、P99 SLA 或长期压力验收。Python 3.7 完成语法兼容检查，未运行 3.7 解释器实测。原生生成器另有[长度预算边界](automation/README.md#原生生成器的长度边界)，尚未修复，不能将本轮通过扩大到所有参数组合。测试和审计材料由维护者本地保留。
