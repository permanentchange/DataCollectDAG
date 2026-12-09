# ROS1 外部控制接口

DataCollectDAG 在 ROS1 Noetic 中作为一个 ROS node 运行。外部系统通过 `std_msgs/String` topic 发送 JSON 控制命令、订阅 JSON 状态；采集结果由文件系统交付。服务端由 `ros_adapter.py`、`app.py`、`session.py` 和 `status.py` 实现；CLI 客户端位于 `ros_control_client.py`。

## 接口配置

`demo/cfg.yaml` 及 `init` 导出的配置使用：

```yaml
ros:
  node_name: data_collect_dag
  control:
    control_topic: /data_collect/control
    status_topic: /data_collect/status
```

| 方向 | 接口 | 类型 | 用途 |
| --- | --- | --- | --- |
| 输入 | `/data_collect/control` | `std_msgs/String` | 接收控制命令（JSON 位于 `data`） |
| 输出 | `/data_collect/status` | `std_msgs/String` | 周期发布状态（JSON 位于 `data`） |

服务端 topic 名称由 YAML 指定；省略接口字段时不注册对应接口。CLI 的默认名称与 demo 一致，自定义名称通过 CLI 参数指定。`ros.control` 还可选填 `start_service`、`stop_service`、`status_service`（均为 `std_srvs/Trigger`）；未配置则不会注册。未知控制配置字段会被拒绝。

`start_service` 没有参数，用于启动程序启动时选择的 pipeline；如果要切换到其他 pipeline，应使用控制 topic。`stop_service` 的 `message` 为 `stopping`，`start_service` 的 `message` 为 `starting`；它们只表示命令已进入控制队列，不代表执行成功。`status_service` 的 `message` 为当前状态 JSON。

## 控制命令

发布到配置的 `control_topic`，`data` 必须是 JSON 对象字符串：

| 命令 | JSON 内容 | 行为 |
| --- | --- | --- |
| 启动/替换 | `{"command":"start","pipeline":"fps"}` | 先验证名称，再停止活动 session 并启动目标 pipeline |
| 暂停 | `{"command":"pause"}` | 暂停接收新帧及新样本执行 |
| 恢复 | `{"command":"resume"}` | 恢复暂停的 session |
| 停止 | `{"command":"stop"}` | 停止活动 session，程序继续运行，可再次 start |
| 退出 | `{"command":"shutdown"}` | 停止活动 session、保存摘要、释放资源并退出整个程序 |

`command` 必须为小写；`start` 的 `pipeline` 必须是非空字符串，服务端去除首尾空白后查找名称。非法 JSON、未知命令、缺失 pipeline 会被忽略并记录日志 warning，不会直接修改 `last_error`，也不增加状态中的 `warnings`。合法命令执行失败时，错误信息写入 status 的 `last_error`。

收到 `start` 时先验证目标 pipeline 名称，存在才结束当前 session 并启动新 session。目标不存在时记录 `last_error`，保留活动 session 的运行或暂停状态及 session id，计数不重置。目标存在但初始化失败时，原 session 已结束，工具进入 `IDLE` 并报告错误。

CLI 可直接复用这些 topic，无需配置文件；默认 `/data_collect/control` 和 `/data_collect/status`。`run start`、`run pause`、`run resume`、`run stop` 及根级 `shutdown` 接受 `--control-topic TOPIC`；根级 `status` 接受 `--status-topic TOPIC`。四个 pipeline 控制命令只发送叶子动作 `start/pause/resume/stop`，JSON 协议保持不变：

```bash
data_collect_dag run start fps
data_collect_dag run pause
data_collect_dag run resume
data_collect_dag run stop
data_collect_dag status
data_collect_dag shutdown
```

`run launch --config CFG [--pipeline NAME] [--background]` 创建采集系统进程，默认 pipeline 为 `init`；`run start NAME` 仅向已有实例发送指令。单独执行 `run` 显示命令组帮助并返回 0。参数放在叶子命令之后。不存在运行实例时，控制客户端等待超时并返回失败，不会创建采集进程。自定义 topic 示例：

```bash
data_collect_dag run start fps --control-topic /vehicle/control --timeout 5
data_collect_dag status --status-topic /vehicle/status --timeout 5
```

客户端使用独立匿名 ROS 节点，不加载采集配置、标定、DAG 或推理模型。发送命令前检查 Master 并等待控制订阅者；`status` 等待状态消息及活动发布连接。`--timeout SEC` 为有限正数，默认 5 秒，分别用于 Master 检查和 topic 连接/消息等待。成功返回 0，超时、无目标接口或检测到发送失败返回 1，参数错误返回 2。

控制命令成功退出表示消息已发布；应用通过控制队列异步执行。`status` 读取一条现有状态 JSON，展示状态、pipeline、session、保存/跳过/失败计数、磁盘空闲空间及最近错误。例如下方 JSON 对应：

```text
State:       RUNNING
Pipeline:    fps
Session:     20261014_120000_abcd1234
Saved:       20
Skipped:     2
Failed:      0
Disk Free:   120.5 GB
Last Error:  None
```

也可直接使用 ROS 工具发送相同 JSON：

```bash
rostopic pub -1 /data_collect/control std_msgs/String "data: '{\"command\":\"start\",\"pipeline\":\"fps\"}'"
```

## 生命周期与退出

采集程序获取本机实例锁后，加载配置和标定并启动 ROS 接口，再自动提交一次 `start`，默认 pipeline 为 `init`。锁按完整 `ros.node_name` 生成，前后台共用，`IDLE` 时也被持有；进程退出后释放。不同配置或输出目录不能绕过同名锁；完整流程见 [运行架构](architecture.md#1-运行路径)。

`pause`、`resume` 和 `stop` 在没有活动 session 时不启动采集。暂停阻止接收新帧及启动新样本；在途节点继续执行。`stop` 结束 session，保留程序及 ROS 控制接口。完成条件触发或 Pipeline 启动失败也保留程序，允许查询状态或重新 `start`。

`raw_recording` pipeline 使用同一控制协议。v2 按显式主参考和有符号时间窗在线组帧，全部相机、雷达齐全才接纳；同步超时、主参考时间缺口/回退或车速过滤结束内部 recording，session 仍为 RUNNING。阈值为 0 允许停车采集，仍需要有效车速。只有新的完整组才创建下一片段。

`overflow_policy: pause_until_empty` 在组队列（含正在写入的组）、主参考候选队列或定位队列满时暂停接收；已有完整组、媒体任务、索引和定位全部写完并关闭片段后才恢复。自动排空不覆盖手动 pause/stop/shutdown，不改变 RUNNING/PAUSED 状态。未接收消息通过 `drop_reasons.raw_backpressure_paused` 和 `cache_dropped_messages` 统计，组队列满的候选记入 `skip_reasons.raw_queue_full`。

原始采集默认开启 `input_recovery`：证实接收积压持续 500ms 且同期没有完整组接纳后，先结束片段并写完已有组，再异步重建受影响的输入订阅。最小重试间隔默认 2000ms，失败时持续重试并保持 RUNNING；`last_error` 的 `input_recovery:` 前缀表示正在恢复或等待恢复后的完整组。下一完整组被接纳时仅清除这条恢复报警，不覆盖其他错误。session 的 warnings 列表保留最新一条尚未解除的恢复报警，恢复后移除该条目；warnings 计数仍累计。该内部操作不增加外部命令、topic 或状态字段；pause/stop/shutdown 和 session 替换使待处理旧请求失效，恢复不会自动执行手动 resume。进行中的订阅操作可以完成，但暂停/停止状态仍阻止采集。关闭自动恢复及接收队列参数见 [连续原始采集](architecture.md#连续原始采集)。

源时间回退按各路时钟周期隔离；后续输入加入新周期不会反复清空新周期缓存。循环回放相同源时间会保存新 UUID 文件。候选已落在保留历史之前时计入 `skip_reasons.raw_input_expired`；旧周期消息计入 `drop_reasons.raw_old_epoch`。RUNNING 不代表正在增长，持续报警时应检查 `samples_saved` 及源时钟、上游输入，恢复过程允许实际采集缺口。

外部 pause/resume 切分片段，stop 排空已接纳组并完成可由缓存匹配的候选。`overflow_policy: stop` 下队列满报告 FAILED；写入失败或排空超时在两种策略下都报告 FAILED。v2 的 `samples_saved` 是成功提交的完整相机/雷达组数；在线不检查定位覆盖，因此仍可能在离线导出排除。v1 旧录制的同名计数是主相机观测数。控制消息字段不变，`saved_samples.json` 仍为空索引，通过 summary 的 `save_outputs` 获取片段组索引和定位 CSV。输出结构及配置见 [连续原始采集](architecture.md#连续原始采集)。

`shutdown` 停止活动 session、保存摘要并退出整个程序。SIGINT/SIGTERM 通过同一控制队列收尾。正常收尾的摘要为 `STOPPED`，`end_reason` 分别为 `external_shutdown` 或 `signal_<信号编号>`；无活动 session 时直接退出。停止过程的节点线程池等待已提交任务，`runtime.stop_timeout_sec` 用于部分线程等待，并非整个退出流程的总时限。收尾失败记录 `FAILED` 和具体错误。退出后停止发布 status。

session 启动时若正在等待 topic 预检查，`shutdown`、SIGINT/SIGTERM 或外部 ROS 关闭会取消等待，无需等到 `time_delay_ms` 超时。取消标记至多每 100 ms 检查一次，之后仍需完成资源清理和摘要写入。已创建的会话目录保留 `STOPPED` 摘要及对应退出原因，不生成 `saved_samples.json`；正常取消不记录错误。此时 session 尚未进入活动状态，`IDLE` 不能用于判断进程是否已完成退出。

外部 ROS 关闭请求（包括 `rosnode kill` 或其他主机向同一 Master 注册同名节点）也通过控制队列收尾退出，活动 session 正常收尾时记为 `STOPPED`，`end_reason` 为 `ros_shutdown`。程序退出后释放本机实例锁，允许重新启动。ROS 在启动阶段已关闭时不启动初始 pipeline。该行为不包含 Master 失联检测或自动重连。

## 状态消息

`status_topic` 每约 **0.5 秒** 发布一次，`latch=True`；可通过以下命令订阅：

```bash
rostopic echo /data_collect/status
```

完整状态 JSON 示例：

```json
{
  "tool_state": "RUNNING",
  "recent_session_status": null,
  "current_session_id": "20261014_120000_abcd1234",
  "current_pipeline_name": "fps",
  "start_time": "2026-10-14T12:00:00.123456789",
  "disk_free_gb": 120.5,
  "output_size_gb": 25.3,
  "disk_storage_limit_gb": 100.0,
  "disk_storage_need_gb": 100.0,
  "last_error": null,
  "warnings": 0,
  "received_messages": {"front_ext_camera": 100},
  "main_frame_events": 100,
  "samples_saved": 20,
  "samples_skipped": 2,
  "samples_failed": 0,
  "samples_canceled": 0,
  "drop_reasons": {},
  "skip_reasons": {},
  "fail_reasons": {}
}
```

`StatusSnapshot.to_dict()` 的字段说明：

| 字段 | 含义 |
| --- | --- |
| `tool_state` | 当前状态：`IDLE`、`RUNNING` 或 `PAUSED` |
| `recent_session_status` | 最近结束 session 的结果：`STOPPED`、`COMPLETED`、`FAILED` 或 `null` |
| `current_session_id`、`current_pipeline_name`、`start_time` | 活动 session 信息；`IDLE` 时为 `null` |
| `disk_free_gb` | 输出目录所在文件系统的可用空间，查询失败时为 `null` |
| `output_size_gb` | 输出目录普通文件总大小的缓存值；未启用限额统计或查询失败时为 `null` |
| `disk_storage_limit_gb`、`disk_storage_need_gb` | 配置的目录容量上限和启动空闲空间门槛；关闭时为 `null` |
| `last_error` | 最近一次控制/运行错误或 `input_recovery:` 恢复告警；该字段非空不单独表示 session 已失败 |
| `warnings` | 样本节点及运行时显式记录的累计 warning 数，包含每次输入恢复尝试；恢复成功不回退计数，不等于所有日志 warning 的条数 |
| `received_messages` | 活动 session 接入的每个 `topic_key` 的消息数量；暂停或未绑定 session 时不计入 |
| `main_frame_events` | 已进入主帧队列的事件数 |
| `samples_saved`、`samples_skipped`、`samples_failed`、`samples_canceled` | 样本计数 |
| `drop_reasons`、`skip_reasons`、`fail_reasons` | 按原因归类的计数 |

`samples_saved` 按样本计数：一个样本即使由多个保存节点输出，也只增加一次；保存已成功而后续节点失败时，保存计数与失败计数可以同时增加。`compare_motion` 的两个数据集不分别计为两个样本。样本索引和多数据集路径的关系见 [数据与文件](architecture.md#4-数据与文件)。

`RUNNING`、`PAUSED` 是活动状态；`STOPPED`、`COMPLETED`、`FAILED` 属于最近 session 的最终结果。状态切换至 `IDLE` 后，当前 session 的三个字段被清空，计数仍保留到下一次成功启动。成功启动重置计数和 `last_error`，但 `recent_session_status` 保留最近结束结果；不能据此字段单独判断当前是否运行。`start_time` 为 session 构造时的本机时间。状态 topic 会向新订阅者发送最近一条 latched 消息；不能单凭发布命令成功或一条缓存状态判断命令已执行，应等待活动状态/session id 变化并检查 `last_error`。

例如，`tool_state: RUNNING` 与 `recent_session_status: STOPPED` 并存时，表示当前 session 正在运行，前一次结束的 session 被停止；不是当前 session 同时处于两种状态。该历史结果没有对应的历史 session id 字段，不能把它关联到 `current_session_id`。需要追溯某次采集结果时，读取对应目录中的 `session_summary.json`。CLI 的 `State` 只展示 `tool_state`。

容量字段使用十进制 GB；`disk_free_gb` 和 `output_size_gb` 保留两位小数，配置门槛保留配置数值。`output_size_gb` 使用缓存，状态查询不扫描输出目录。容量检查规则见 [YAML 配置](architecture.md#2-yaml-配置)。

容量拒绝启动时保持 `IDLE`，最近结果为 `FAILED`，不创建该会话目录。运行中达到容量上限或检查失败时，停止新样本并收尾，进入 `IDLE` / `FAILED`。错误使用 `storage_limit_reached`、`insufficient_disk_space` 或 `storage_check_failed` 标识；运行中失败的摘要也记录对应 `end_reason`。释放空间后可显式 `start` 重试。

## 启动前置检查与错误边界

配置的每个 `ros.topics` 在 adapter 启动时都要能解析成 ROS message class，包括自定义消息包。先安装 ROS Noetic 和对应 catkin package，并正确 `source` ROS 工作空间；ROS master 地址由 `ROS_MASTER_URI` 指定，默认 `http://localhost:11311`，采集启动时的 Master 探测等待约 5 秒。

消息类优先由已安装的 ROS Python 包解析；无法解析时会尝试读取 ROS 包的 `.msg` 文件并动态生成。所有配置的 `ros.topics` 都会在订阅前解析，即使当前 pipeline 未使用某个 topic，其消息定义不可用也会导致程序启动失败。

当 pipeline 同时配置 `topics` 和 `time_delay_ms` 时，每次 session 启动前都会检查这些 topic 是否在指定毫秒内各收到一条新消息。这里的 `topics` 使用 YAML 的 topic key；计数在 ROS 回调开始时更新，预检查不验证消息转换成功、时间戳有效、车速达标或跨传感器同步。超时后本次 session 启动失败，`last_error` 会包含缺失的 topic key。两个字段均省略时跳过检查，只提供一个字段会在静态配置验证时失败。

实例锁获取、YAML 解析、标定加载、Master 连接和 message class 解析发生在状态接口就绪之前；失败时启动进程返回非零，通过终端输出或后台日志诊断。后台父进程的零退出码及 PID 只表示子进程已创建。

ROS 接口就绪后的 Pipeline 容量检查、会话目录创建、topic 预检查和节点初始化错误通过 `last_error` 及进程日志报告，状态为 `IDLE` / `FAILED`，进程继续接受控制。容量准入失败不创建该会话目录；目录创建失败也不写摘要。会话目录创建后的 setup 失败尝试写入 `end_reason: setup_failed` 的失败摘要，不写 `saved_samples.json`。`init`、`inspect` 和 `clean` 不启动 ROS 接口。

## 配套诊断工具

仓库的 `python tools/toolkit.py ros sync` 可读取 bag 或采样实时图像、点云时间戳；`ros record` 按配置记录 topic，默认包含 `/iccp_status`；`ros camera-reset` 管理指定相机节点。这些命令不向采集程序发送 pipeline 控制命令。输入、默认值、只读预演和输出格式见 [工具指南](../tools/README.md)。

`inspect --config CFG [--pipeline NAME]` 只读取并静态校验整个配置，不查询运行实例，也不检查 topic 在线情况、消息包、标定/模型加载或 CUDA。查看当前实例使用 `status`；离线配置摘要及错误边界见 [配置检查](../README.md#inspect-configuration-offline)。

## 读取输出

会话输出目录：

```text
<output.root_dir>/<session_id>/
  debug.log
  saved_samples.json
  session_summary.json
  xtreme1/<dataset_name>/...  # 保存节点 setup 创建目录，处理样本时写入帧文件
```

`session_summary.json` 包含 `end_status`（`STOPPED`、`COMPLETED` 或 `FAILED`）、`end_reason`、`metrics`、`last_error`、`save_outputs` 等字段。`saved_samples.json` 顶层为 `{"items": [...]}`，正常停止流程才写入；setup 失败时的文件差异见上文。

协议不提供命令请求 ID 或执行回执。发送停止命令前记录活动 session id，之后等待状态转入 `IDLE`，再检查该目录的摘要和索引。`IDLE` 本身不保证文件写入成功；检查 `last_error`、摘要状态及文件是否存在。`shutdown` 和 ROS 关闭期间可能没有最终 `IDLE` 消息，应结合进程退出、日志及对应会话文件确认结果。运行中的保存节点可能留下部分帧文件，完整帧检查可使用 [工具指南](../tools/README.md) 中的 `dataset check`。

关于采集 DAG、节点和 YAML 的完整字段参见 [运行架构与配置](architecture.md)。

回放测试可使用 `demo/custom_nuscenes_test.yaml`：其 raw pipeline 显式设置 `speed_source: null`，因此不订阅或预检查 `/iccp_status`，停车及缺少车速消息时都可采集完整媒体组。控制 topic、状态协议和停止流程不变；正式 custom 配置继续要求有效车速状态。
