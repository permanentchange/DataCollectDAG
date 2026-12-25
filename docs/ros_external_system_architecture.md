# ROS2 外部控制接口

外部系统使用 `std_msgs/msg/String` topic 发送 JSON 控制命令、订阅状态，结果通过文件系统交付。服务端实现位于 `ros_adapter.py`、`app.py`、`session.py` 和 `status.py`；CLI 客户端为 `ros_control_client.py`。

## 接口配置

```yaml
ros:
  node_name: data_collect_dag
  control:
    control_topic: /data_collect/control
    status_topic: /data_collect/status
```

服务端只注册 YAML 明确配置的接口，省略字段则不注册；未知控制字段拒绝。上述为 demo 和 CLI 使用的默认 topic。`ros.control` 可配置 `start_service`、`stop_service`、`status_service`，类型均为 `std_srvs/srv/Trigger`：start 启动程序启动时选择的 pipeline，stop 结束会话，status 的 message 返回状态 JSON。start/stop 分别返回 starting/stopping，仅表示入队。

## 控制命令

发布至 control_topic 的 `data` 必须是 JSON 对象字符串：

| 命令 JSON | 行为 |
| --- | --- |
| `{"command":"start","pipeline":"x2"}` | 验证名称后停止活动会话，启动目标 pipeline |
| `{"command":"pause"}` | 暂停接收新帧和启动新样本；连续采集关闭当前片段，已接纳的保存继续 |
| `{"command":"resume"}` | 恢复暂停的会话 |
| `{"command":"stop"}` | 收尾会话，保留程序及控制接口 |
| `{"command":"shutdown"}` | 收尾并退出程序 |

command 必须小写，start 的 pipeline 须为非空字符串，查找前去除首尾空白。非法 JSON、未知命令或缺失 pipeline 只记录日志 warning，不修改 last_error 或 warnings 计数。合法命令执行失败记录 last_error。未知 pipeline 保留当前会话及暂停状态；有效目标 setup 失败时，原会话已结束，状态为 IDLE/FAILED。无活动会话时 pause/resume/stop 不启动采集。

CLI 无需采集配置，使用独立匿名 ROS 节点，不加载标定、DAG 或推理模型：

```bash
data_collect_dag run start x2
data_collect_dag run pause
data_collect_dag run resume
data_collect_dag run stop
data_collect_dag status
data_collect_dag shutdown
data_collect_dag run start x2 --control-topic /vehicle/control --timeout 5
data_collect_dag status --status-topic /vehicle/status --timeout 5
```

写命令接受 `--control-topic`，使用 `reliable + volatile`。客户端在 `--timeout` 内等待订阅端匹配并确认可靠传输。查询接受 `--status-topic`，收到一条有效状态后退出。超时以秒计，默认 5；无目标或超时返回 1，参数错误返回 2，成功返回 0。

成功退出表示已发布，执行是异步的，无请求 ID 或执行回执。直接使用 ROS 发布相同命令：

```bash
ros2 topic pub --once --qos-reliability reliable --qos-durability volatile /data_collect/control std_msgs/msg/String "data: '{\"command\":\"start\",\"pipeline\":\"x2\"}'"
```

## 生命周期与错误边界

`run launch --config CFG [--pipeline NAME] [--background]` 创建进程，默认启动 init；run start 仅控制已有进程。参数放在叶子命令后。本机 DDS 域和完整 ROS 节点名共同决定实例锁，前后台共用，IDLE 时也持有；不同名称可并存，应分配独立控制／状态 topic。

| 阶段 | 检查及失败表现 |
| --- | --- |
| 静态检查 | inspect 校验整个配置，不检查在线 topic、消息包、标定／模型或 CUDA，不创建输出 |
| 应用启动 | 获取锁、解析配置、加载并校验标定、初始化 ROS2、解析全部配置消息类型；失败在终端或后台日志报告，进程返回非零 |
| 会话 setup | 容量准入、创建目录、topic 预检查和节点初始化；失败通常保持进程运行，报告 IDLE/FAILED |
| 会话运行／停止 | 在途任务收尾，写索引和摘要；清理或写入失败记 FAILED，并通过日志及 last_error 报告 |

配置中的所有消息类型均须具有可加载的 ROS2 类型支持。pipeline 的 `topics` 和 `time_delay_ms` 同时配置或同时省略。预检查仅统计窗口内新收到的原始消息；对使用 `transient_local` 的配置，临时使用 `volatile` 订阅来确认新发布。类型、发现和 QoS 问题在超时时结合端点信息报告。

容量准入失败不创建会话目录；目录创建失败不写摘要。目录创建后的 setup 失败尝试写 setup_failed 摘要，不写 saved_samples.json。启动预检查可被 shutdown、SIGINT/SIGTERM 或外部 ROS 关闭取消，检查取消标记间隔至多 100 ms；正常取消写 STOPPED 摘要及退出原因，不写样本索引。取消不强行中断节点初始化或磁盘写入。

shutdown、信号、Context 关闭或 Executor 失败均进入应用控制队列。正常收尾的 `end_reason` 分别为 `external_shutdown`、`signal_<编号>` 和 `ros_shutdown`。会话收尾后停止发布状态并释放本机锁。

### 连续采集状态

所有 Pipeline 使用相同控制协议。连续采集的 samples_saved 在完整媒体、对应定位及组索引提交后增加，包含未达到目标时长的片段内成功保存的组。一次 Session 可包含多个 Recording；门控、同步失败、源时间断层、队列反压和手动暂停均可能影响片段边界。

`recording_gate` 使用会话内部状态，不新增 ROS 命令、状态字段或状态枚举。启动预检查尚未完成时不代表会话已进入 RUNNING；预检查通过后的门控等待、自动排空及重新预热均保持 RUNNING。只有手动暂停使用 PAUSED；正常结束后为 IDLE。可通过会话日志及结束后的片段目录确认门控活动，而不能仅凭 RUNNING 判断正在接纳完整组。

| 操作或阶段 | 外部 tool_state | 连续采集行为 |
| --- | --- | --- |
| 启动后等待输入预热 | RUNNING | 门控关闭，符合条件后开始接纳主帧 |
| 正常连续采集 | RUNNING | 按序接纳完整组，异步提交 |
| 自动切段、排空及恢复 | RUNNING | 结束当前片段，按门控策略恢复 |
| 手动 pause | PAUSED | 不接收新帧，结束当前片段并重置输入代次；已接纳的保存继续 |
| 手动 resume | RUNNING | 已有任务排空且输入预热后允许新片段 |
| 正常 stop 完成 | IDLE | 结束当前 Session，控制接口保留 |

stop、shutdown 与正常信号退出均停止接收并尝试在停止期限内完成待处理主帧及已接纳任务。写入异常或排空超时报告 FAILED，片段结束原因与实际源时间跨度写入文件。定位覆盖、队列及指标见 [连续原始采集](architecture.md#连续原始采集)。

## 状态消息

`status_topic` 启动时即发布，之后每约 **0.5 秒** 更新。使用 `reliable + transient_local`，保留最新一条。

```bash
ros2 topic echo --qos-reliability reliable --qos-durability transient_local /data_collect/status
```

完整状态 JSON 示例：

```json
{
  "tool_state": "RUNNING",
  "version": "0.9.4",
  "config_path": "/home/operator/data_collect_config/cfg.yaml",
  "calibration_path": "/home/operator/data_collect_config/calibration/sa4/cali.json",
  "output_root_dir": "/data/DATA_COLLECT",
  "recent_session_status": null,
  "current_session_id": "20261014_120000_abcd1234",
  "current_pipeline_name": "x2",
  "current_session_root": "/data/DATA_COLLECT/20261014_120000_abcd1234",
  "recent_session_id": null,
  "recent_pipeline_name": null,
  "recent_session_root": null,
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
| `version` | 采集进程的程序版本，不是查询客户端版本 |
| `config_path`、`calibration_path` | 应用启动时加载的配置、标定文件绝对路径；IDLE 时保留，不随文件内容修改而热加载 |
| `output_root_dir` | 配置的输出根目录绝对路径；IDLE 时保留，不表示目录已创建 |
| `recent_session_status` | 最近结束 session 的结果：`STOPPED`、`COMPLETED`、`FAILED` 或 `null` |
| `current_session_id`、`current_pipeline_name`、`start_time` | 活动 session 信息；`IDLE` 时为 `null` |
| `current_session_root` | 成功启动的活动 session 目录绝对路径；暂停时保留，IDLE 时为 `null` |
| `recent_session_id`、`recent_pipeline_name`、`recent_session_root` | 与 `recent_session_status` 对应的最近结束或启动失败的 session；未产生记录时为 `null`。本次成功创建过目录才提供路径，容量准入或目录创建失败时路径为 `null` |
| `disk_free_gb` | 输出目录所在文件系统的可用空间，查询失败时为 `null` |
| `output_size_gb` | 输出目录普通文件总大小的缓存值；未启用限额统计或查询失败时为 `null` |
| `disk_storage_limit_gb`、`disk_storage_need_gb` | 配置的目录容量上限和启动空闲空间门槛；关闭时为 `null` |
| `last_error` | 最近一次控制/运行错误或 `input_recovery:` 恢复告警；该字段非空不单独表示 session 已失败 |
| `warnings` | 样本节点及运行时显式记录的累计 warning 数，包含每次输入恢复尝试；恢复成功不回退计数，不等于所有日志 warning 的条数 |
| `received_messages` | 活动 session 接入的每个 `topic_key` 的消息数量；暂停或未绑定 session 时不计入 |
| `main_frame_events` | 已进入主帧队列的事件数；不包括门控准备阶段未接纳的主帧 |
| `samples_saved`、`samples_skipped`、`samples_failed`、`samples_canceled` | 样本计数 |
| `drop_reasons`、`skip_reasons`、`fail_reasons` | 按原因归类的计数 |

`samples_saved` 按样本计数：一个样本即使由多个保存节点输出，也只增加一次；保存已成功而后续节点失败时，保存计数与失败计数可以同时增加。自定义多保存节点 DAG 的多个数据集不分别计为多个样本。样本索引和多数据集路径的关系见 [数据与文件](architecture.md#4-数据与文件)。

`RUNNING`、`PAUSED` 是活动状态；`STOPPED`、`COMPLETED`、`FAILED` 属于最近 session 的最终结果。状态切换至 `IDLE` 后，当前 session 的 ID、pipeline、启动时间和目录被清空，计数仍保留到下一次成功启动。成功启动重置计数和 `last_error`，但最近会话结果、ID、pipeline 和目录保留，RUNNING 可与先前 STOPPED 并存。启动失败更新最近会话信息，目录已创建的 setup 失败保留该路径，未创建目录的失败清空最近路径，避免错误引用上一个会话；未知 pipeline 等未创建会话的控制错误不覆盖这些信息。`start_time` 为 session 构造时的本机时间。状态 topic 会向新订阅者发送保留的最近一条状态；不能单凭发布命令成功或一条缓存状态判断命令已执行，应等待活动状态/session id 变化并检查 `last_error`。

CLI 的 `status` 默认显示上述版本和路径、当前及最近会话、启动时间、保存／跳过／失败／取消数、告警数、磁盘可用空间、输出占用、容量门槛和最近错误。ROS1／ROS2 使用同一份摘要格式；字段为空或旧服务端未提供时显示 `N/A`。路径来自采集进程，客户端不读取配置、不扫描目录，也不使用本机路径推测远端结果。会话目录包含日志、索引、摘要及按 pipeline 生成的数据；连续采集媒体位于其 `raw_recordings/` 子目录。路径存在不保证已保存样本或输出写入成功。

容量字段使用十进制 GB；`disk_free_gb` 和 `output_size_gb` 保留两位小数，配置门槛保留配置数值。`output_size_gb` 使用缓存，状态查询不扫描输出目录。容量检查规则见 [YAML 配置](architecture.md#2-yaml-配置)。

容量拒绝启动时保持 `IDLE`，最近结果为 `FAILED`，不创建该会话目录。运行中达到容量上限或检查失败时，停止新样本并收尾，进入 `IDLE` / `FAILED`。错误使用 `storage_limit_reached`、`insufficient_disk_space` 或 `storage_check_failed` 标识；运行中失败的摘要也记录对应 `end_reason`。释放空间后可显式 `start` 重试。

## 确认结果

发送 stop 前记录 current_session_id，等待 IDLE，再读取对应会话的 session_summary.json，检查 end_status、end_reason、last_error 和 save_outputs。正常停止的 saved_samples.json 顶层为 `{"items": [...]}`，setup 失败不生成；文件写入错误可能使其缺失。

IDLE 仅表示无活动会话，不保证输出写入成功。shutdown 或 ROS 关闭时也可能没有最终 IDLE 消息，须结合进程退出、日志及文件确认。Xtreme1 保存失败可留下部分帧，使用 dataset check 检查文件集合。对于连续采集，检查 `raw_recordings/recordings.jsonl` 中每段 `closed: true`、`meets_target: true`、`error: null`、`duration_sec` 以及对应组索引和定位覆盖；正常结束的 Session 也可能没有达标片段。短片段保留供诊断，nuScenes 默认导出已关闭且无错误的片段，使用 `--meets-target-only` 才筛选达标片段，并可能再排除无法补偿的组。门控和保存统计位于 `session_summary.json` 的 `metrics.performance`，不属于 ROS 状态 JSON。输出格式见 [运行参考](architecture.md#4-数据与文件)，诊断工具见 [工具指南](../tools/README.md)。


## ROS1 控制传输

Noetic/Python 3.8 使用 rospy，Humble/Python 3.10 使用 rclpy。两端共享现有命令 topic、JSON 和 Trigger 服务语义。ROS1 状态使用 latched 发布，ROS2 状态使用 transient-local；命令发送成功均只表示异步提交。先 source 目标 ROS 环境，再执行控制命令；不同 ROS 版本之间不直接通信。
