# AISBench 自动化使用与维护

本说明对应 v2026.12.24。日常启动入口和默认配置分别是根目录的 `run_benchmark.sh` 和 `config.env`。本版验证范围见[根目录 README](../README.md#验证范围)。

## 目录与修改位置

| 位置 | 职责及修改边界 |
|---|---|
| 根目录 `config.env` | 服务、镜像、路径和场景；日常只改这里即可 |
| 根目录 `run_benchmark.sh` | 定位安装目录、检查 Python、启动管理器 |
| `aisbench_auto_tools_prefix/` | 选定上游的原生源码；不加入增补代码，不产生运行文件 |
| `automation/core/aisbench_run_manager.py` | 加载及冻结配置、全部任务预检、并行调度、互斥、取消、容器身份监督 |
| `automation/core/aisbench_configuration.py` | 公开参数默认值、参数校验、场景展开和执行计划 |
| `automation/core/aisbench_worker.py` | 单任务容器准备、原生源码副本配置、固定轮次与摸高调用 |
| `automation/core/aisbench_execution.py` | 一次实际执行及请求/结果作用域判定 |
| `automation/core/aisbench_prefill_warmup.py` | 单入口可见 rank 的定向前缀准备、路由和缓存验证 |
| `automation/core/aisbench_perf_matrix.py` | 摸高搜索、复测、预算及终态 |
| `automation/core/aisbench_perf_matrix_config.py` | 正常摸高和独立摸高入口共用的默认配置接口 |
| `automation/core/aisbench_result_adapter.py` | 按表头读取原生结果、23 列投影、单位及适用性校验 |
| `automation/core/aisbench_result_validation.py` | 运行时及离线共用的作用域、原始来源、完整性和结果检查，也可单独执行 |
| `automation/core/aisbench_artifact_archive.py` | 保存原始证据、作用域、清单与校验值 |
| `automation/core/aisbench_batch_results.py` | 批次/任务索引、合并视图及一致快照发布 |
| `automation/core/aisbench_logging.py` | 人类日志、结构化事件、脱敏及写盘错误传播 |
| `automation/examples/` | 两份可改名的小规模完整配置 |
| `outputs/` | 运行日志、原始结果和验证报告，不作为公开源码提交 |

开发回归测试、发布检查工具、原生版本核对记录和 CI 配置由维护者在本地保存，不随运行版本发布。`core/` 中的结果校验、归档和日志模块属于正常运行流程，继续保留。

新增参数时同步修改参数定义、使用它的执行模块、配置末尾参考和本地回归测试；新增执行行为或算法时修改负责该行为的模块。无需为了修改输入长度、并发、服务地址而改 Python。原生接口发生变化时，兼容逻辑继续放在 `core/`。

## 运行条件与启动

需要 Linux、Bash、Python 3.7+、Docker 和常用 Linux 工具。默认镜像为：

```text
ghcr.io/aisbench/aisbench_benchmark:v3.1-20261013-master-openeuler24.03-py311
```

宿主机架构须匹配镜像；宿主机模型路径应可读，镜像内 tokenizer 应能加载。被测模型服务应已就绪，且能由使用宿主机网络的 AISBench 容器访问。需要缓存指标时，相关 `/metrics` 地址也须可访问。

在仓库根目录运行，无需先 `source`：

```bash
vi config.env
bash run_benchmark.sh ./config.env
```

默认配置包括两组 64K 输入场景、固定并发和摸高。只验证流程时先改小规模示例中的模型和地址：

```bash
vi automation/examples/test_a.env
bash run_benchmark.sh automation/examples/test_a.env
```

该示例为输入 1024、输出 512、固定并发 4，默认主测试请求数为 16，不摸高。原生数据准备、预热或前缀准备不应与主测试请求数混为一谈。

N 份完整配置可一次启动，文件名不写死：

```bash
bash run_benchmark.sh automation/examples/test_a.env automation/examples/test_b.env
```

也可使用自己的文件名，例如 `./prefill.env`、`./decode.local.env`；路径含空格时加引号。任务名取文件名，去掉 `.env` 或 `.local.env` 后，须以英文字母或数字开始，只包含英文字母、数字、点、下划线和短横线。

每份配置启动一个专用 AISBench 客户端容器；默认名为 `aisbench-<任务名>-<批次号>`。模型服务由用户管理。各任务并行，单个任务中的测试轮次顺序执行。容器名与输出标签中的过长或特殊名称会截短并附校验后缀，索引保留原始名称。

## 配置加载与优先级

一份配置包含全局参数和一个 `SCENARIOS_JSON` 块。全局参数由 Bash 加载一次；场景 JSON 由工具从同一份冻结配置中直接读取，不需要导出为环境变量。配置文件会执行其中的 Shell 语句，只运行自己信任的文件。

| 启动方式 | 全局参数来源 | 场景来源 |
|---|---|---|
| `bash run_benchmark.sh ./config.env` | 指定文件；受支持全局参数不继承调用者的同名值 | 指定文件的 JSON 块 |
| `bash run_benchmark.sh ./a.env ./b.env` | 每份文件独立加载，彼此隔离 | 每份文件自己的 JSON 块 |
| `bash run_benchmark.sh` | 先自动加载根目录 `config.env`，再按“是否已导出”保留父进程的受支持全局覆盖值 | 根目录 `config.env` 的 JSON 块 |

零参数模式兼容已有 `export` 用法，例如父进程已导出的 `PEAK_HARD_CAP=0` 会覆盖文件中的 `1`。空 `API_KEY` 也按存在性保留；随后各参数的空值校验和默认回退仍按参数类型处理。推荐显式传文件，避免旧 shell 中的值影响复现。

未提供的参数使用代码默认值；场景中的对应字段覆盖该场景的全局默认。每份配置的内容及 SHA 在启动时冻结，运行中编辑文件只影响下一批次。配置相对路径和用户填写的相对宿主机路径按启动时工作目录解析；配置会从冻结副本加载，不应依靠 `BASH_SOURCE` 在临时位置查找相邻文件。

`config.env` 末尾附有**仅作注释、不会执行**的完整参数参考，覆盖公开全局参数、场景 JSON 字段及独立摸高 CLI；两个示例末尾也保留参数注释参考。每项说明默认值、单位、作用域、覆盖、空值和示例。应区分：

- **代码默认值**：未配置时采用，例如 `PEAK_HARD_CAP=0`、`MAX_CONTEXT_LEN=512000`。
- **本文件有效赋值**：公开默认文件明确设置 `PEAK_HARD_CAP=1`、`MAX_CONTEXT_LEN=133120`，场景设置 TTFT 15 秒、TPOT 60 毫秒。
- **实际运行值**：以本批次的脱敏配置快照和计划为准；编辑配置后，末尾参考中的示例不会自动变化。

固定轮次未指定 `data_num` 时，使用 `配置并发 × DATA_NUM_MULTIPLIER`，该全局倍数默认 `4`。重复并发合法，如 `[1, 10, 10, 20, "max"]`；重复的固定轮次使用独立名称和归档，不覆盖前一轮。`"max"` 表示增加一次摸高，不是一个固定并发数。

上述请求数公式适用于生成数据。显式设置 `dataset` 时，文件必须在容器内可读；原生使用文件的全部记录，`data_num` 不会截取或补齐该文件。请先确认实际记录数，再安排负载和预算。

场景可使用原生新增的 `reset_corpus`、`reverse_dataset`，均填写 JSON 布尔值。`reset_corpus=true` 清理本轮隔离运行副本中的语料使用记录，不删除已生成的数据集，也不保证现有数据缓存重新生成。`reverse_dataset=true` 按原生分块规则生成主测数据副本：块大小通常为 `prefix_num`，重复率100%时为 `dp × prefix_num`；第1、3、5等块内逆序，其余块保序。它不是整份文件倒序，块大小为1时顺序不变。实际使用的数据副本仍作为测量证据保留。

### 原生生成器的长度边界

当前锁定上游的固定前缀生成器在 `repeat_rate<1` 时预留 3 个随机 token。若 `input_len-floor(input_len×repeat_rate)<3`，后缀预算会变成负数；部分变长前缀组合也存在长度预算偏差。这些边界已在原生函数及受控 tokenizer 下复现，本版保留原生目录，尚未修改该生成逻辑，也没有把相关组合列为实机验收通过。

使用上述边界或变长前缀配置前，应单独核对实际生成的 JSONL 和 tokenizer 长度。结果表保留真实测量值，不能用配置的长度覆盖实际输入统计。比例为 0 也不保证跨轮数据不同或服务无缓存命中。

### 稳态统计

`PERF_SUMMARIZER` 控制每份配置的性能统计方式，仅接受以下两个值：

| 值 | 主测指标口径 |
|---|---|
| `default_perf`（默认） | 原生 `total` 全程统计 |
| `stable_stage` | 原生 `stable` 稳态区间及其选中请求 |

在完整配置文件中设置 `export PERF_SUMMARIZER=stable_stage`，照常执行 `bash run_benchmark.sh ./service.env` 即可。不需要修改 `aisbench_auto_tools_prefix/config.py`。工具将所选值写入容器的运行副本，固定性能测试和摸高使用同一种口径；多份配置可分别选择。当前没有同名场景覆盖，不能在 `SCENARIOS_JSON` 内写 `PERF_SUMMARIZER`。

稳态不是“额外预热几次后统计”，也不等于持续压测。AISBench 根据请求时间线识别稳态区间，只选择符合其区间定义的请求计算指标。请求数仍按原配置执行，工具不会为形成稳态偷偷增加请求或扩大并发。请求太少、未达到并发条件或未形成有效窗口时，该轮不能作为有效稳态测量；摸高也不能把它当成通过点或延迟超限边界。应根据单请求耗时和实际并发曲线安排足够样本，再核对稳态区间。

两类计数分别核对：**全量请求计数**用于确认实际输入数据是否执行完整、失败请求是否超限；**稳态样本计数**对应 CSV 所选测量窗口。`stable` 的 `total_req` 不要求等于全量数据条数，但必须与原生选中的稳态结果一致。稳态阶段、原始来源及全量计数保留在该轮元数据和作用域索引，23 列 CSV 不增加字段。

启用前缀准备时，准备阶段仍使用 `default_perf`，只有主测使用 `stable_stage`，因为准备请求可能只有少量样本或单 token 输出。`test_accuracy=true` 不使用性能 summarizer，继续保留完整精度评分流程。失败请求门禁始终检查全量请求，不能因为失败发生在稳态区间之外而忽略。`POD_INFO` 计数采集仍覆盖原有前后采样范围，不改写为稳态子集的缓存命中率。

`test_accuracy=true` 使用 GSM8K 精度流程，只支持固定并发，不能与 `"max"` 组合。未指定 `dataset` 时，工具从锁定原生仓的 `GSM8K.jsonl` 选择 `data_num` 条真实问题和金标，保留来源行号及校验值；不会按 `input_len` 把问题合成为长输入，配置层的上下文门禁仍会执行。显式数据集使用全部记录，须包含非空 `question` 和带 `#### ` 金标的 `answer`，格式错误在发请求前报错。

精度结果保留实际预测、金标及逐题判定，见该轮 `accuracy_dataset.json`、`evaluation.json` 的精度作用域和 `scope_*/artifacts/experiment/`。模型答错或准确率低不表示工具失败；工具检查评分提取、逐题判定和分母是否一致，不设置模型准确率合格线。精度测试的性能字段留空，不能把准确率、缺失项或原生性能占位值填入性能 CSV。

当前默认镜像的精度命令使用原生默认的 1 次首题预热，再评分全部记录；预热不进入评分分母。性能命令显式设置 `--num-warmups 0`。例如同一份 4 条显式数据分别做性能和精度测试，实际为 4 条性能请求、1 条精度预热和 4 条评分请求，共 9 次 HTTP 请求，正式测量/评分样本为 4+4。其他镜像的预热行为应按实际命令和日志核对。

固定轮次的全局 `PEAK_TRIAL_TIMEOUT` 同样控制一次完整调用的超时，包含前缀准备和该次原生 `repeat`；只有摸高可以用场景字段 `peak_trial_timeout` 覆盖它。`FAILED_REQ_LIMIT` 按每个性能测量作用域检查，也包含前缀准备；精度测试使用独立评分证据。

`FAILED_REQ_LIMIT` 是允许的失败逻辑请求数，不是比例。大于 0 时，未超限且作用域完整、计数可核对才可能通过；`total_req` 仍包含成功和失败。当前默认镜像的 `default_perf/total` 不把失败请求加入时序和 token 数组，时长、`qps` 及吞吐按成功样本窗口计算。超限、零成功或缺少完整可信证据时不发布有效测量；其他镜像或统计模式须重新核对。

`enable_think=true` 按原生方式发送 `enable_thinking=true`；`false` 省略该请求字段，不保证模型关闭思考，需按实际模型响应核验。

锁定上游的已知 generation 模板与原生替换器不匹配时，工具只对每轮隔离的 `native_runtime/` 副本恢复替换位置，宿主机原生文件保持不变。`generation_template.json` 记录原始/适配后 SHA、动作和请求参数；已有合法占位模板保持原样，未知模板在发请求前拒绝并保存诊断。

`API_URL` 是**服务基址**，非空时优先于 `HOST_IP/HOST_PORT`。当前默认镜像先为基址路径补齐尾斜杠，再用 `urljoin` 追加 `v1/chat/completions`：

| 配置中的 `API_URL` | 实际聊天请求地址 |
|---|---|
| `http://192.168.1.10:8000/` | `http://192.168.1.10:8000/v1/chat/completions` |
| `http://192.168.1.10:8000/gateway` 或末尾带 `/` | `http://192.168.1.10:8000/gateway/v1/chat/completions` |

基址中不要重复写客户端负责追加的 `v1`。例如填入 `http://192.168.1.10:8000/v1/chat/completions`，会变成 `.../v1/chat/completions/v1/chat/completions`。留空则使用 `http://HOST_IP:HOST_PORT/`。这里描述的是默认镜像当前客户端合同；更换镜像时应重新核对实际地址拼接行为及网关路由。

场景 `seed` 默认 `1`，传给原生长度采样和前缀构造中的随机逻辑。原生 normal 分支的 `DataPicker` 选题仍使用未被该参数完整控制的全局随机状态，因此相同 seed **不保证删除缓存后重新生成的整份 normal 文本逐字节相同**。前缀生成也不应仅凭相同 seed 宣称整份输入字节一致；严格复现应保留实际生成的数据文件、参数和校验值。

自动化按有效输入参数建立数据缓存 profile：包括 seed、输入长度/长度分布、数据量、数据类型、前缀参数、tokenizer 和原生生成代码身份。参数变化会进入不同 profile，避免复用旧种子或旧分布的缓存；相同 profile 保留原生缓存复用方式。`dataset_profile.json` 记录指纹及参数，可用于核查；目录已存在不等于本轮数据文件必定命中缓存，profile 隔离也不意味着原生选题过程已完全确定化。显式外部 `dataset` 使用所提供文件，不套用生成数据的缓存命名空间。

`NPU_NUM` 是归一化吞吐分母，不自动发现硬件。按物理卡报告就填物理卡数，按芯片报告就填芯片数，并在报告注明。A3 一张物理卡含两颗 NPU 芯片，两种分母的结果不同。

`POD_INFO` 是后端缓存计数端点列表，例如 `192.168.1.10:9081,192.168.1.11:9081`。普通前缀测试可留空：不采集缓存计数，前缀准备和主测照常执行，也不会猜测模型服务的 `/metrics` 地址；严格冷缓存场景则必须提供 Prefill 计数端点。需要采集时应填写实际提供计数的后端地址；如果后端与推理服务共用端口，也应显式填写。其数量不自动设置 `dp`；指标端点共享时，缓存计数也可能包含其他流量。

`PREFILL_RANK_WARMUP_URL` 默认留空。用于定向前缀准备时，仅在 `dataset_type=prefix_cache`、`prefix_test=true` 的性能用例中增加准备请求；普通性能和精度用例不会因此暖身。需要时可设置 `export PREFILL_RANK_WARMUP_URL="http://192.168.1.10:8367"`，端口按实际部署填写。定向准备入口必须直接提供 `/v1/chat/completions` 和 `/metrics`，不填写网关路径或完整聊天路径。

在 `strict_cold_cache=true` 的普通性能场景中，该参数还有一个用途：从 `POD_INFO` 中明确选择用于冷缓存判定的 Prefill 端点，地址的主机和端口必须与其中一项一致。只有一个 `POD_INFO` 端点时可省略；多个端点时需指定。这只选择指标来源，不发送定向暖身请求。严格冷缓存场景要求生成的 `normal` 数据、`repeat_rate=0`，不能与前缀准备、精度评分或显式外部数据集组合。

这里的 `dp` 是**这一个入口实际可见的引擎 rank 数**，不是 NPU 数、其他 Prefill 端口的 rank 数，也不是整套 P/D 集群的 DP 总数。工具先检查该端口的目标模型 query/hit 计数，再按 `X-data-parallel-rank` 发送同一份生成前缀；rank 数不符时，在发出定向推理请求前停止。例如某直连端口只暴露 engine 0，即使另一端口暴露 engine 1，这一个地址也只能按 `dp=1` 验证。只做转发、不能提供相应 rank 计数的 Proxy 不适合作为此地址。

定向步骤以去重后的前缀数 P、可见 rank 数 D 计算额外请求：首次为 P×D；必要时每条前缀最多补一次验证，总计不超过 2×P×D。每条请求只生成 1 token、不使用流式，并发上限为 2。它不会自动循环重试来追求命中。实际发送尝试数记录为 `requests.initial`、`requests.verification`、`requests.total`，客户端并发上限记录为 `max_concurrency`。这些是额外准备请求，不加入原生主测 CSV 的请求数；原生前缀准备与主测仍通过 `API_URL` 执行。

`repeat_rate=0` 或很小的正比例取整后，原生可能生成空的共享前缀。所有有效记录的 `question` 都为空字符串时，额外定向预热返回 `not_applicable`，请求数和并发上限为 0，不声称路由或缓存已经验证；原生准备与主测保持原行为。空文件、坏 JSON、缺少 `question` 或混合空/非空前缀仍报错。

结果在 `cache_metrics.json` 的 `prefill_rank_warmup` 中分开记录路由和缓存：

- `route_verified=true` 表示每个目标 rank 的 query 增量与该次请求的 prompt token 数精确对应，其他可见 rank 无额外 query 增量。计数缺失、变化、重置、路由不符或其他流量干扰均不能独立确认路由，不会放宽为“增量大于等于请求量”。
- `cache_verification.state=verified` 表示命中增量覆盖可缓存的完整前缀。优先采用正的 `cache_hit_alignment_tokens`，也可按正的 `block_size` 推导，并记录各 rank 的 `cache_alignment_source`、对齐长度和所需命中量。
- 无可用对齐规则时为 `unavailable`；已知正对齐长度、但前缀不足一个可缓存块时为 `not_applicable`。这两种情况可以确认路由，不能称缓存已验证。`state=pass` 保留路由检查成功的含义，缓存结论应查看上述独立字段；明确缓存未复用时会停止该轮。

请求数和命中量按单入口、目标模型、各 rank 保存。该证据只覆盖实际发送的前缀和可见 rank，不能等同整个 P 集群已热缓存，也不能替代主测命中率或 SLA 结果。验证时应避免其他流量，否则即使服务和路由本身正常，也可能无法独立核对计数。

上述策略适用于 `run_benchmark.sh` 自动化入口；直接运行内层原生脚本时，仍采用原仓自身的默认行为。

显式指标采集的HTTP耗时计入单轮总预算，单次超时沿用原生的30秒设置。端点应指向实际提供计数的服务，采集不可用时不能把缺测写成命中率通过。

### 手动清理缓存

工具不会因为 `repeat_rate=0` 自动清理服务缓存。需要手动清理时，应对实际提供该管理接口的服务 IP 和端口执行，并放在前缀准备之前：

```bash
curl -sS -f -X POST http://192.168.1.10:8367/reset_prefix_cache
```

确认具体服务版本支持该接口，并检查返回正文；返回 `{"success": false}` 仍表示失败，即使 HTTP 状态是 200。默认清理本地缓存的接口不能直接当作外部缓存也已清空，最终仍应检查目标 Prefill 的主测计数。不要在前缀准备后清理，否则刚准备的缓存会失效。该操作会改变共享服务的缓存状态，应在约定的测试窗口手动执行。

## 服务隔离、容器与取消

所有配置先完成预检，再开始请求负载。同批次和本机不同批次之间均检查服务、容器和输出资源：

- 有效服务地址来自 `API_URL`；未配置时使用 `HOST_IP`、`HOST_PORT`。同一有效主机和端口禁止同时压测，换 URL 路径、协议或鉴权不能绕过。
- 同一后端可能有不同 DNS 名或代理入口；应显式填写相同的 `SERVICE_ID`。不同 `SERVICE_ID` 也不能绕过已识别的同主机同端口冲突。
- 锁只协调同一压测主机上的本工具，不是跨宿主机的中心锁；其他客户端流量仍需自行协调。不同端口也须确认确实对应独立服务。
- `CONTAINER_NAME`、`HOST_OUTPUT_DIR`、`TOOLS_HOST_DIR` 可按参考设置。输出路径不允许重叠，也不允许指向原生目录或通过符号链接进入原生目录。

工具操作容器时核对管理标签、镜像、挂载和固定的完整容器 ID。未知同名容器会报错；不会因为名称相同就停止或删除其他容器。每轮执行还要确认当前名称仍指向原容器，避免中途重建后错误归属结果。

普通单任务失败后，其他独立任务可继续；批次公共日志不可写时，整个批次停止。`Ctrl+C` 或 `SIGTERM` 取消本批次负载，按已确认的固定 ID 停止本工具拥有的负载及容器，保留容器、结果和日志，不操作模型服务。

无法确认负载已停止时，任务进入 `cleanup_failed` 并持久隔离相关资源。下次启动必须先确认同一 Docker daemon 上记录的原完整 ID、管理身份及停止/不存在状态。不要删除锁或隔离记录、改名绕过；先根据日志只读核对原容器。

管理器在启动 worker 前持久保存活动资源记录（active lease），包含批次/运行身份、服务/容器/输出资源、管理进程身份和运行报告位置；后续将可信运行报告中的完整容器 ID 写入记录。因此管理器或 worker 被 `SIGKILL` 强杀、内核文件锁随进程退出释放时，仍不能据此认为容器内负载结束。

后续启动先在资源锁保护下核对旧活动记录：原管理进程仍存活时拒绝冲突任务；原管理进程已失踪时，只有以下任一证据可信，才解除对应活动隔离：

- 原运行报告与 run ID、容器名、镜像匹配，明确 `complete=true` 且含整数 `worker_exit`、64 位完整容器 ID，完整 ID 还须与活动记录已知 ID 一致。这里确认的是 worker 已结束，退出码非零仍可满足结束证据，不代表压测成功。
- 在记录的同一 Docker daemon 上，只读检查原固定完整 ID，确认它已不存在；或确认该原容器的名称、镜像、管理标签匹配且 `Running=false`。

ID 未知、身份不符、原容器仍运行、Docker 不可达或记录损坏时均保留隔离；不会按当前同名容器猜测原 ID，也不自动停止身份未知的负载。已进入清理失败的隔离记录还须按原固定 ID 的停止/不存在证据解除。已知镜像不存在、当前新容器名被他人占用等启动错误会在提交活动记录前检查；该名称检查不能用来清除旧活动记录。

检查失联管理器时，原有的隔离机制会将中断批次的 `batch_state.json` 标为 `interrupted`、`reason_code=MANAGER_LOST`、`exit_code=null`，保留原 `finished_at`，追加恢复观察时间和原因。请结合 `recovery_observations`、任务运行报告和原完整容器 ID 判断负载是否结束。不要删锁、改名或换目录绕过隔离。

## 恢复批次汇总

Linux 入口忽略终端挂断信号 `SIGHUP`，保留 Ctrl+C 和 SIGTERM 的取消逻辑。终端失联后请看磁盘日志。若系统直接清理整个会话的所有进程，工具无法使已退出的工作进程继续执行。

管理器启动工作进程前，在 `batch_state.json` 的 `recovery_tasks` 固定任务身份和运行编号。管理器存活时仍由它发布一致快照。工作进程检测到管理器退出后，在后台汇总已提交的任务结果，结束前再核对一次。并行任务共用批次内的文件锁，按计划顺序重建，原子替换顶层 `merged_metrics.csv`。下次启动检查到冲突的旧活动记录，并确认工作进程已结束或原容器已停止时，也会尝试补齐汇总。恢复失败会提示手工操作，原资源隔离条件保持不变。

手工操作时，使用新版入口和原机器上的批次目录。对 `v2026.12.17`，任务身份取自旧 `batch_results.json` 中最后提交的快照。自定义输出目录也需保留。

```bash
bash run_benchmark.sh --rebuild-metrics "/path/to/outputs/default/批次号"
```

工具按每个运行编号读取 `scenario_results/<运行编号>/all_results.csv` 和 `result_scopes.json`，核对原始测量来源。若 CSV 刚更新而索引尚未提交，只读旧索引摘要匹配的完整行。在途请求和未生成的摸高终态不会补入。原管理器仍在运行、来源校验失败、已有行将丢失或变化时，拒绝覆盖。工作进程自动恢复遇到错误时会尝试在运行结果目录写入 `metrics_recovery_error.json`，可在排除问题后重试。

恢复后查看批次根目录的 `merged_metrics.csv` 和 `metrics_recovery.json`，按 `csv_sha256` 核对文件、按 `rows_by_run` 核对各任务行数。恢复不会补跑任务、回填缺失日志或宣布成功。任务原始 CSV、日志、`.generations`、`batch_results.json` 和索引仍保留原样，快照可能显示之前的 `running`。需要同代文件时继续使用原快照，不能将恢复后的 CSV 与旧快照混作同一次提交。

## 摸高算法与终态

摸高的目标是在本场景、请求率、指标口径和预算下，寻找满足所选延迟 SLO 的已验证并发边界。它不代表模型在其他输入、输出、缓存或流量条件下的通用容量。

给定初始整数区间 `peak_min_cc..peak_max_cc`，先测中点 `(min + max) // 2`。默认 1 并发精度下，探索可根据有效 TTFT/TPOT 距各自 SLA 的余量选择后续测点。通过点接近阈值时可朝预计边界先试一次。有实测通过点和超限点时，可按各已启用指标估计最早触达的边界，测点限制在能保持区间二分最大步数的范围内。指标不足或不一致时使用中点。只有实际有效测量的 PASS 和 SLO_FAIL 才能作为通过/失败边界。

`peak_min_cc` 是初始区间的软下界。首次测量明显超限且估算边界已低于软下界时，可先实测软下界。初始区间内未找到通过点，或临界候选确认失败后仍需向下寻找稳定点时，允许继续下探到 `peak_floor_cc`；`floor` 才是不可越过的硬底。

按 TTFT 与 TPOT 分别设置相对容差。两项默认均为 0，使用同一统计口径和窗口。以下示例给 TTFT 2% 容差，TPOT 保持严格判定。

```bash
export PEAK_TTFT_TOLERANCE=0.02
export PEAK_TPOT_TOLERANCE=0
```

场景 JSON 可写 `"peak_ttft_tolerance": 0.02` 和 `"peak_tpot_tolerance": 0`。每项依次查找场景分项、场景共用 `peak_slo_tolerance`、全局分项、全局共用 `PEAK_SLO_TOLERANCE`，全部省略时为 0。显式 0 覆盖上层容差。比例须为 0 到 1 的有限数值。TTFT 的配置单位为秒，TPOT 为毫秒。基础门槛 13 秒和 30 毫秒在此例中的有效上限为 13.26 秒和 30 毫秒，两项等于上限都可通过。任一启用项超出自己的上限都判为超限。

独立矩阵命令行支持 `--ttft-tolerance` 和 `--tpot-tolerance`。共用 `--slo-tolerance` 指定两项的命令行默认值，同一命令行内分项优先。Python 配置和 `--cases-json` 可写 `ttft_tolerance` 与 `tpot_tolerance`。轨迹与报告里的 `slo_tolerance` 保留共用回退值，实际比例查看 `ttft_tolerance`、`tpot_tolerance`，实际门槛查看 `effective_limits`。`strict_slo_passed` 始终按两项原始阈值计算。容差只作用于延迟判定，原始测量和 `merged_metrics.csv` 的 75 列保持不变。

在配置文件的全局参数区设置 `export PEAK_SLA_METRIC=p99` 可启用 P99 SLA 判定。可选值为 `avg`（均值，默认）、`p50`、`p75`、`p90`、`p99`，两项延迟使用同一个口径。`PERF_SUMMARIZER` 选择全程或稳态统计窗口。P50（原生 `Median`）、P75 和 P99 直接读取当轮主测窗口的原生 AISBench CSV，缺少所选分位或来源校验失败时，该轮测量无效。

阈值仍以 TTFT 秒、TPOT 毫秒填写。选用 P50、P75 或 P99 时，从 `search_trace.csv`、`best_result.csv` 和单轮 `evaluation.json` 查看实际 SLA 值。

仅对有效测量判定，启用的各项分别计算有效上限。

- **严格通过**：所有已启用项的实际值均不超过各自基础阈值。
- **容差通过**：至少一项高于基础阈值，但所有已启用项均不超过各自有效上限。
- **超限**：任一已启用项的实际值高于其有效上限。

等于基础阈值归严格通过，等于容差上限仍可通过。容差不会修改原始测量值；原始值、基础阈值、容差比例、有效上限及分类保存在元数据和搜索轨迹中，最终 23 列指标 CSV 不增加列。请求失败、缺失或无效数据、日志/证据错误和基础设施异常仍按原有规则处理，不能作为容差通过；容差也不放宽样本量、独立确认次数或搜索预算。

某基础阈值不大于零时关闭该项 SLO；两项都关闭时，结果仅表示预算内的执行观测，不可解读为延迟容量。请求率大于零时，还受该请求率约束。摸高要求流式测试且输出至少 2 个 token。

`PEAK_HARD_CAP=1` 时不超过计划的最大并发；按所选模式在最大并发通过后标记 `peak_capped`。设为 `0` 时，初始最大并发实测 PASS 后建立新窗口 `(max, 2×max]`，先测新窗口的整数中点，例如 200 通过后先测 300。若中点通过，再测窗口上端 400。遇到有效超限后在两端之间收紧区间，上端通过后才继续扩大窗口。整个过程仍受轮次数、总时间预算及既有扩容保护上限约束。

新增的控制量可通过全局参数或对应场景字段调整：

| 全局参数 | 场景字段 | 默认值及含义 |
|---|---|---|
| `PEAK_TTFT_TOLERANCE` | `peak_ttft_tolerance` | TTFT 相对容差，留空时继承共用比例 |
| `PEAK_TPOT_TOLERANCE` | `peak_tpot_tolerance` | TPOT 相对容差，留空时继承共用比例 |
| `PEAK_SLO_TOLERANCE` | `peak_slo_tolerance` | 兼容旧配置的共用比例，默认 0 |
| `PEAK_PRECISION` | `peak_precision` | `1`，边界并发差精度 |
| `PEAK_CONFIRM_RUNS` | `peak_confirm_runs` | `2`，通过端和超限端各做 2 次新的独立测量。可设为 3。设为 0 时启用快速摸高，只有明确的临时请求故障最多补测一轮，单轮结果不代表独立确认 |
| `PEAK_CONFIRM_MIN_REQUESTS` | `peak_confirm_min_requests` | `100`，确认轮次和快速模式各轮的最少主测试请求数 |
| `PEAK_MAX_TRIALS` | `peak_max_trials` | `40`，单场景总尝试数预算，含复测和无效重试 |
| `PEAK_TRIAL_TIMEOUT` | `peak_trial_timeout` | `1800` 秒，单次执行超时 |
| `PEAK_TOTAL_TIMEOUT` | `peak_total_timeout` | `14400` 秒，单场景总时间预算 |
| `PEAK_INVALID_RETRIES` | `peak_invalid_retries` | `1`，启用独立确认时无效测量的重试次数 |
| `PEAK_FLOOR_CONCURRENCY` | `peak_floor_cc` | `1`，允许下探的最低并发 |

使用生成数据时，普通探索轮次的主测试请求数由并发和 `peak_data_multiplier` 决定；确认阶段和快速模式每轮至少取 `max(并发 × 倍数, 最少请求数)`。显式 `dataset` 保留全量记录，确认门禁检查每个主测作用域实际完成的请求数；低于配置下限时测量无效，不会补造记录。这与原生 `repeat` 不同。无效或不完整数据只按限制重试；请求失败、容器故障和日志/证据错误不当作“延迟已越界”用于收缩区间。最少样本量和复测次数也不是统计置信度保证。

自动生成的普通 `normal` 摸高数据集逐轮生成。探索、确认和重试轮使用各自的目录，每次主测调用给请求配置新的 `cache_salt`，避免支持该参数的 vLLM 服务跨轮复用 KV 缓存。轮内仍可能有重复输入。测严格 0% 命中时，用 `strict_cold_cache=true` 并按 Prefill 缓存计数验收。

该请求下限针对完整主测执行。`stable_stage` 用独立核对的 `full_counts` 检查完成数，延迟、吞吐和 CSV 仍只取稳态子集；例如完整 100 请求、稳态 99 样本时，请求下限按 100 检查，不会反复重跑同样的 100 请求。缺少可信全量计数、请求未完成或稳态无效仍拒绝。

摸高摘要的累计 `success_requests`、`failed_requests` 同样按完整执行计数，覆盖已观测的原生前缀准备和主测作用域；缺失或不可信时保留空值，额外定向预热请求单独记录。最终 23 列 CSV 仍来自选中的一次实际测量，不是跨轮累计。例如两轮完整请求 5+100、稳态样本 4+99，累计成功数为 105，选中确认轮的 CSV 请求数为 99。

快速模式（`peak_confirm_runs=0`）按每档的有效测量直接收紧并发区间，不因延迟波动重复确认。只对有原始明细佐证的临时主测请求故障按原并发补测一次，并计入轮次和时间预算。失败轮仍保留。明确的永久错误、过载、预热失败和无效测量均不在此模式下重测。查看报告中的 `request_retries` 可核对补测来源。

自动生成的定长 `prefix_cache` 性能数据若设置 `repeat_rate=0`，探索、确认和重试每轮都会更新生成种子并隔离主测数据，复测不会重新生成之前轮次已经发过的数据集。有效种子记录在 `generated_zero_prefix_seed`。变长场景（`length_mean`/`length_std` 或 `length_min`/`length_max`）的确认复测仍沿用原规则，因为种子同时驱动长度采样，复测不应改变长度分布；分离两个种子留待后续处理。快速模式保持原行为。显式数据集、正共享比例以及固定并发测试仍按原规则处理。零共享比例仍使用 `prefix_cache` 生成器。

启用独立确认时，临界候选使用独立的新执行进行确认，不能用探索阶段的缓存测量充数。若候选的确认出现 `SLO_FAIL`，继续检查更低并发能否通过同样的确认要求。例如并发 35 的确认混合了通过和 SLO 不通过，而并发 34 达到配置的独立通过次数，可以保留 34 的一次真实主测作用域和数值。若上界仍波动，最终为 `peak_unstable`。发生不一致即可判定该点波动。只有两端独立测量满足配置次数和并发精度时，才能返回 `peak_confirmed`。

候选回退时可用本场景同请求规模的观测选择附近测点。最近通过点与失败端已在配置精度内时，直接开始该点的独立确认；距离较远时，先运行一次新的探测再收紧区间。失败端重新测量通过时，从该点向上探测，首步优先参考最近的已有失败观测，之后每步扩大一倍，遇到有效失败再二分。用于定位的观测仍与最终独立确认分开计数。

| 最终 CSV 状态 | 含义 |
|---|---|
| `peak_estimated` | 快速模式下观察到通过和超限两端，已达到要求精度，未独立复测 |
| `peak_confirmed` | 新复测确认的通过/失败边界达到配置精度 |
| `peak_capped` | 达到硬上限且通过。快速模式记录估计值，启用确认时记录确认值。更高并发尚未验证 |
| `peak_budget` | 次数或总时间预算耗尽，边界未完成确认 |
| `peak_unstable` | 通过/失败边界仍有波动；可保留更低处已独立复测通过的真实测量，不能据此宣称最高边界已确认 |
| `peak_no_pass` | 搜索到最低并发仍无符合所选模式的通过点；不推断未测点的结果 |
| `peak_request_error` | 请求失败超过允许值，不能当作延迟上限 |
| `peak_error` | 进程、基础设施、日志或证据异常 |
| `peak_cancelled` | 摸高引擎收到取消；整进程取消也可能只有批次取消状态 |

`peak_round` 是中间测量行，不计入最终场景成功数。成功摸高终态为 `peak_estimated`、`peak_confirmed` 和 `peak_capped`，兼容读取旧结果中的 `peak`。快速模式查看 `highest_estimated`，独立确认查看 `highest_confirmed`。预算耗尽、错误或边界不稳定仍单独报告。未选中可信的主测结果时，最终指标留空，观测记录可查搜索轨迹。

选中结果来自已确认并发的一次实际主测试作用域，并记录试验和作用域身份；边界不稳定时保留的较低稳定点也遵守此规则。不拼接不同轮次的最优字段，不平均各轮 P90；保留稳定下界不改变预算、请求错误、执行故障或不稳定的真实终态。每次测量的执行判定、轨迹和选中依据可在 `evaluation.json`、`search_trace.*`、`case_summary.json` 和 `peak_summary.json` 中追溯。

## 结果与数值口径

单份与多份配置使用同一结构：

```text
outputs/default/<批次号>/
├── batch_state.json                 # 全局阶段、原因和退出码，包括早期预检失败
├── batch_results.json               # 任务、终态、实际路径及快照入口
├── batch_results.csv                # 每任务状态与计数
├── merged_metrics.csv               # 带任务身份的各任务指标行
├── .generations/<代号>/             # 一次完整发布的不可变快照
├── logs/
│   ├── <配置A>__<模型名>.log        # API A：所有场景/并发的完整AISBench输出
│   ├── <配置B>__<模型名>.log        # API B：独立保存，不混入API A
│   └── .diagnostics/               # 内部来源、传输及预检诊断，日常无需进入
│       └── api_logs.json           # 原生/工具片段的来源、范围及校验值
└── tasks/<配置名>__<模型名>/
    ├── config.redacted.json
    ├── result_index.json
    ├── <配置名>__<模型名>__all_results.csv
    ├── <配置名>__<模型名>__execution.log
    ├── <配置名>__<模型名>__launcher.log
    ├── .launcher/<运行号>/
    │   ├── runtime.json             # 完整容器 ID、运行身份、进度和结果位置
    │   ├── launcher.log
    │   ├── stdout.raw.log
    │   └── stderr.raw.log
    ├── scenario_results/<运行号>/
    │   ├── all_results.csv
    │   ├── result_scopes.json
    │   ├── execution.log
    │   ├── events.jsonl
    │   ├── fixed_<轮次>/...          # evaluation、作用域、原始文件及校验清单
    │   └── process_logs/call_<标识>/ # Docker 调用原始 stdout.raw.log / stderr.raw.log
    └── peak_<场景和运行标识>/...       # 每轮原始结果、搜索轨迹及最终摘要
```

自定义输出目录时，批次索引仍是入口，任务原始文件可位于自定义路径。`latest.json` 及可用时的 `latest` 符号链接用于快速访问；失败或中断后不可仅凭 `latest` 判断本批次结果，应核对批次号、运行号和状态。

批次 JSON 的 `generation_dir` 和 `generation_hashes` 指向一次一致快照；需要严格一致的机器读取，应从该入口读取同一代文件。顶层 CSV 为便捷入口。`merged_metrics.csv` 的前 29 列沿用六个身份字段和 23 个任务字段。其后导出该行主测窗口的原生性能分布统计 `Min`、`Max`、`Median`（P50）、`P75`、`P90`、`P99`，按 `<指标> <统计项>` 命名。TTFT、TPOT 的 P90 保留在现有的 `TTFT P90` 和 `TPOT SLO_P90` 列。标准延迟指标的单位是毫秒，吞吐的单位是 token/s，Token 长度的单位是 token。其他原生指标按原表单位输出。原始报告或统计项缺失时，对应单元格留空。

运行中每完成一个固定场景或摸高轮次，就会更新结果 CSV。结果目录的 `execution.log` 从任务启动时持续写入。任务失败或取消后，汇总保留能够核对原始证据的已完成行，任务索引显示原终态和 `results_state=partial`。核验失败的行记录在 `results_rejected_rows`，缺少结果目录日志时标记 `execution_log_missing`。未完成的摸高不会写成已确认结果。

每任务汇总保留以下 **23 列及顺序**，按原生表头名称读取，支持相应旧/新原生列格式，不按位置盲取：

```text
scenario,current_time,input_len,output_len,total_req,max_cc,cc,rr,TTFT avg,TTFT P90,TPOT avg,TPOT SLO_P90,E2E_time,output_throughput,single_output_throughput,E2E_throughput,single_E2E_throughput,qps,qpm,input_token_throughput,prefill_token_throughput,repeat_rate,status
```

| 字段 | 解释与单位 |
|---|---|
| `scenario`, `current_time` | 展开的轮次名、原生解析汇总时的时间标识；后者不是请求开始时间；重复轮次独立标识 |
| `input_len`, `output_len` | 选定主测试作用域内成功请求的平均输入/输出 token 数；不是配置的合成输入长度或最大输出上限 |
| `total_req` | 选定主测试作用域及统计阶段的请求数；稳态模式只计其子集，不累加预热、其他尝试或其他轮次 |
| `max_cc` | 该作用域归档模型配置的 `batch_size`，即配置目标并发；不是实测在途请求峰值 |
| `cc` | 原生统计窗口内的平均在途并发；当前默认 total 口径为成功请求 E2EL 累计时长除以统计时长 |
| `rr` | 该作用域配置的 `request_rate`，请求/s；0 表示不限制发送速率，不是实测请求率 |
| `TTFT avg`, `TTFT P90` | 首 token 延迟，毫秒 |
| `TPOT avg`, `TPOT SLO_P90` | 逐请求 TPOT 的均值/P90，毫秒；TPOT 为首 token 后耗时除以剩余输出 token 数，不是把所有响应 chunk 间隔混合求分位数 |
| `E2E_time` | 选中阶段的 Benchmark Duration，秒；稳态模式为稳态窗口时长，不是整轮墙钟时间或单请求 E2EL |
| `output_throughput`, `E2E_throughput` | 全局输出/输入加输出吞吐，token/s |
| `single_output_throughput`, `single_E2E_throughput` | 对应全局吞吐除以 `NPU_NUM`，分母口径必须注明 |
| `qps`, `qpm` | 成功请求数除以统计时长所得请求/s；`qpm` 为原生已舍入的 `qps × 60` |
| `input_token_throughput`, `prefill_token_throughput` | 原生对应吞吐，token/s；不拿不同分母的字段互相填充 |
| `repeat_rate` | 配置的前缀重复比例，不是实测缓存命中率 |
| `status` | 固定轮次执行判定、摸高中间轮次或最终状态 |

不适用的值留空，不写成零。文本模式没有流式 TTFT/TPOT；流式测试中，每条请求都没有首 token 之后的输出 token 时，TPOT 不适用。平均输出长度为 1 不能单独判定 TPOT 不适用，例如 0 和 2 token 请求混合时仍可能存在有效 TPOT，脚本会保留原始有效数值；只有平均输出不超过 1 且原始 TPOT 缺失或为占位值时才留空。缺失的原生 prefill 吞吐占位值不作为真实吞吐。精度测试使用独立精度证据，不能把缺失性能项伪造为有效性能值。原生新增的 E2EL 等额外字段保留在原始文件中，不悄悄改变 23 列兼容接口。

没有可信的选中测量作用域时，最终行的 `input_len`、`output_len` 及其他测量字段留空，不能用配置长度、最大输出上限、上一轮或未确认的临时值补齐。配置输入/输出长度仍保留在执行计划及摸高元数据中，与实际平均 token 数分开。

当前默认镜像的 total 统计时长从成功请求的最早开始到最晚结束；吞吐和 `cc` 使用其未显示舍入的时长，界面/CSV 的时长值已按原生规则舍入。P90 是逐请求指标分布的线性分位数，不能用各轮 P90 求平均来代替。若采用其他原生统计窗口，应按该作用域原始定义核验，不能套用 total 的分母。token 数来源是实际原始记录中的服务 usage/原生 tokenizer 计数；聚合核对不能独立证明服务 usage 或 tokenizer 绝对正确。

原生 normal 分支按 `repeat` 重复执行，每次 main 作用域分别保留；固定汇总选择该次执行最后一个 main，摸高选中行还绑定确认试验及其具体 main。当前原生 prefix_cache 分支忽略 `repeat`：`prefix_test=true` 只执行一次前缀准备和一次主测，`false` 只执行一次主测。例如 `repeat=2`、主测 16 条、`dp=1`、`prefix_num=2` 且启用前缀准备时，实际是准备 2 条加主测 16 条，不是两轮主测。

汇总的 `total_req`、时长与吞吐来自选中的单个 main 作用域，不是所有 repeat 的总计。前缀准备作用域独立保留，不计入主测汇总。`repeat_rate` 是配置的重复比例，不是实测缓存命中率。启用前缀准备且显式配置 `POD_INFO` 时会采集缓存计数；严格冷缓存普通场景也采集，并要求有效的 Prefill 主测计数证据。未配置、采集成功和采集不可用分别记录，不把主测请求通过当成缓存指标采集通过。配置后发生的原生请求错误仍完整保留。

每次采样对同一端点只请求一次 `/metrics`，normal/external 的 queries 和 hits 均取自这份响应；测试前、后分别采样，不跨两次复用。计数按 `MODEL_NAME` 精确匹配 `model_name`，再按完整的 `engine` 标签归属，其他模型不能覆盖本模型。同模型/rank 重复、缺少目标指标、无效计数或不能由所用原生解析器无损表示的整数，都记为采集不可用，不按零命中处理。原始相关计数行与来源校验信息保留在该轮 `cache_metrics.json`。

计算要求测试前后的 normal/external queries/hits 计数齐全、引擎集合一致，且增量有效；分母为0时比率未定义，不生成实测的 `0%`。多个端点按命中与查询增量分别求和后计算总体比率，不能平均各端点的百分比。缓存计数与全局 `prefill_token_throughput` 是不同指标，不能互相填充；原生缺测占位 `9999` 不作为实测吞吐，正式CSV对应位置留空。

“计数采集完成”只说明前后计数证据完整，不代表命中率或SLA通过。没有查询增量时会明确报告命中率未定义；前缀准备与主测的计数和比率分别保存。

固定轮次 `passed` 表示执行和适用的数据/请求完整性检查通过，不表示已经按摸高 SLO 筛选。`failed`、`no_result` 表示执行或结果失败。中间摸高行及最终摸高状态见上一节。控制台为可读性格式化，数值核验以保存的原始作用域和 CSV 为准。

## 日志排查与保留

**每个 API 一份 `.log`，同一 API 的所有组合写在一起。** 日常只需打开批次 `logs/<配置名>__<模型名>.log`。例如一次运行 `dsv4.env`、`glm.env`，对应日志放在同一层：

```text
outputs/default/<批次号>/logs/
├── dsv4__<DeepSeek模型名>.log
├── glm__<GLM模型名>.log
└── .diagnostics/                 # 内部核查材料
```

每份日志覆盖该 API 从启动到结束的流程、所有固定并发、前缀及摸高轮次。原生 AISBench 输出作为完整连续片段追加，流程说明只放在轮次前后，使用 `[AUTOMATION]` 标识。不同 API 的内容分别保存，不按模型名将不同接口混在一起。

原生片段保留原始字节：不逐行加前缀，不删进度，不改换行、表格、数值、警告或错误，也不经过显示层的脱敏和排版。原始源文件及各作用域 stdout/stderr 继续保存。`logs/.diagnostics/api_logs.json` 记录各片段的来源和字节范围，用于逐段核对。整份 API 日志还包含工具说明，因此整文件校验值不等于纯原生源文件的拼接值；验收按原生片段逐字节对照，不能只比较日志大小或退出码。

脚本自动写入日志，启动与结束时打印实际路径，无需再用 `tee` 生成另一份 `benchmark.log`。例如：

```bash
bash run_benchmark.sh ./dsv4.env ./glm.env

# 在另一个终端查看；替换为启动时打印的实际路径。
tail -n 100 -f 'outputs/default/<批次号>/logs/dsv4__<模型名>.log'
```

默认终端显示所有 API 的详细输出。切换 API 时标明来源，已识别的完整结果表整块显示，不让其他 API 或 stderr 提示插入表格内部。终端是可读显示，不作为原始字节的验收来源；每个 API 的日志始终保存完整原生内容。

| 显示选项 | 当前终端 | 每个API的日志 |
|---|---|---|
| `--console full`（默认） | 全部任务详情，来源明确、结果表连续 | 完整保存 |
| `--console summary` | 只显示流程、轮次、决策和结束原因 | 完整保存 |
| `--console auto` | TTY使用full，文件或管道使用summary | 完整保存 |

例如 `bash run_benchmark.sh --console summary ./dsv4.env` 只减少终端输出，不关闭原生日志。用户自行重定向或使用 `tee` 时，外部文件是额外的终端副本，不是脚本要求再查看的一套日志。

出现问题时，先看该 API 日志的轮次前后说明：场景、配置并发、实测指标、阈值、后续动作及结束原因。固定测试 `passed` 仅表示执行及适用的完整性检查通过，不代表满足摸高SLO；`peak_unstable` 表示边界尚未确认，不能把保留的稳定下界写成最高并发。请求失败、无有效数据、预算耗尽和基础设施错误分别记录。

需要核对数值时，再按任务 `result_index.json` 定位该轮 `evaluation.json`、`result_scopes.json`、原始CSV/JSON/SQLite/NPY及校验清单。`.diagnostics/` 下的结构化事件、显示传输、预检和封存清单供维护者排查，不再生成 `automation.log`、`batch.log`、`console.log` 三个日常入口。内部诊断不能代替 API 的完整日志，也不用于重新计算性能数值。

日志写入、原始流保存或片段汇总失败会传给监督器，停止受影响任务并报告失败，不能缺日志仍报成功。终端显示与持久写盘分离，终端阻塞或断开时记录显示降级；已经写入的 API 日志仍可读取。`batch_state.json` 保存最终退出码及完整性状态。预检失败尚未产生原生输出时，日志明确记录“未开始测量”及失败原因，不伪造空的成功结果；模型名尚未确认时，以配置名保存这份失败日志。

原始文件、内部诊断及封存材料均保留，已有批次不删除、不截断。原生镜像内时间与宿主机批次时间可能不同。日志可能含真实地址、请求或凭据，分享前需审查；公开仓库不提交真实配置和输出。

容器故障时，从任务 `runtime.json` 取当时的完整ID，再只读检查：

```bash
docker inspect '<原完整容器ID>' --format 'ID={{.Id}} OOM={{.State.OOMKilled}} Exit={{.State.ExitCode}} Started={{.State.StartedAt}} Finished={{.State.FinishedAt}} Restarts={{.RestartCount}}'
```

退出码137本身不能证明OOM，同名容器当前Up也不能证明故障时是同一容器。不要删锁或换名字绕过隔离；按[服务隔离、容器与取消](#服务隔离容器与取消)核对原运行及未结束的请求。

## 验证与发布

任务汇总时会自动检查结果及原始来源。需要单独复核已有结果时，可使用运行模块中的同一入口。从仓库根目录执行，将下列批次号、任务名和运行号替换为 `result_index.json` 中的实际路径：

```bash
BATCH_DIR="outputs/default/<批次号>"
TASK_OUTPUT="$BATCH_DIR/tasks/test_a__your-model-a"
RESULT_DIR="$TASK_OUTPUT/scenario_results/<运行号>"
python3 -B automation/core/aisbench_result_validation.py \
  --result-dir "$RESULT_DIR" --host-output-dir "$TASK_OUTPUT" --require-scopes
```

这个入口检查结果结构、适用字段、作用域、请求计数、原始清单与最终选中证据；可用 `--expected-statuses` 指定完整 CSV 的按行状态列表（包括中间 `peak_round`）。失败终态不是“校验通过的性能结果”，但失败证据仍应完整。校验模块与执行模块共享部分规则，正式数值验收还应从真实原始 JSON/SQLite/NPY 独立复算，逐项对照 CSV。

开发检查和回归测试在维护者本地进行，不要求使用者在运行版本中安装或执行发布工具。本地检查不能代替真实 Docker 和模型验证。维护者发布前应核对实际提交内容，并保留以下验收证据：

- 目标镜像及实际服务的小规模固定测试、重复并发、文本/流式与适用字段、正常/前缀/精度等保留接口。
- 两个及更多独立服务并行，分别生成任务 CSV/日志；同服务、同容器、重叠目录及跨批次冲突被阻止。
- 摸高扩展、下探、二分、硬上限开/关、精度、重新确认、不稳定、无效重试、请求失败、超时/预算和取消，轨迹与终态一致。
- 所有 23 列按实际原始证据核对，重复测试作用域、归一化分母、选中轮次及空值适用性正确，归档损坏能够检出。
- 配置加载失败、启动异常、容器丢失/替换、日志及磁盘错误、终端断开、取消和停止失败均有明确状态及证据，不碰其他服务。
- 发布内容、原生文件字节和模式、公开隐私检查、本地回归结果及实机证据对应同一版本；未覆盖项明确列出。

版本以 `v2026.12.24` 注释标签对应的源码为准，发布分支为 `release/v2026.12.24`。

## 更新原生仓

当前锁定[原仓 `main` 的提交 c8af996](https://github.com/rayn-zzz/aisbench_auto_tools_prefix/commit/c8af996bdbcd2e665675c8e3e282671fdb7c95bf)。该版本已包含日志重复解析修复，以及 `reset_corpus`、`reverse_dataset` 等数据集选项。本仓通过 subtree 保留来源历史，原生子树与所选提交整树一致；运行时不自动跟随浮动分支。

先确认工作区干净、处于升级维护分支，按需添加上游 remote（已有则省略第一条）：

```bash
git remote add upstream https://github.com/rayn-zzz/aisbench_auto_tools_prefix.git
git fetch upstream main
TARGET_UPSTREAM="$(git rev-parse upstream/main)"
git log --oneline c8af996bdbcd2e665675c8e3e282671fdb7c95bf.."$TARGET_UPSTREAM"
git subtree merge --prefix=aisbench_auto_tools_prefix "$TARGET_UPSTREAM"
git diff --exit-code "$TARGET_UPSTREAM^{tree}" HEAD:aisbench_auto_tools_prefix
```

使用完整历史，不添加 `--squash`；命令含义见 [Git subtree 官方文档](https://github.com/git/git/blob/master/contrib/subtree/git-subtree.adoc)。合并后原生目录应与选定提交的整棵树一致，包含文件内容和模式。出现冲突时先查明来源；不要把自动化兼容修改留在原生目录。

先核对目标提交的版本及变更，不要仅凭分支名判断它比当前基线更新。同步后必须完成整树检查，不能保留混入原生目录的本地兼容补丁。

随后在本地维护记录中更新原生提交号、文件内容和模式清单，审查原生配置、CLI 和结果接口变化，在 `core/` 适配并补充本地回归测试。更新记录不能替代原生文件的实际比对；最后重新验证目标镜像、实际服务和数值提取，保留对应上游提交号及证据。
