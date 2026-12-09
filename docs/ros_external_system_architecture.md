# ROS1 外部控制接口

外部系统使用 `std_msgs/String` topic 发送 JSON 控制命令、订阅状态，结果通过文件系统交付。服务端实现位于 `ros_adapter.py`、`app.py`、`session.py` 和 `status.py`；CLI 客户端为 `ros_control_client.py`。

## 接口配置

```yaml
ros:
  node_name: data_collect_dag
  control:
    control_topic: /data_collect/control
    status_topic: /data_collect/status
```

服务端只注册 YAML 明确配置的接口，省略字段则不注册；未知控制字段拒绝。上述为 demo 和 CLI 使用的默认 topic。`ros.control` 可配置 `start_service`、`stop_service`、`status_service`，类型均为 `std_srvs/Trigger`：start 启动程序启动时选择的 pipeline，stop 结束会话，status 的 message 返回状态 JSON。start/stop 分别返回 starting/stopping，仅表示入队。

## 控制命令

发布至 control_topic 的 `data` 必须是 JSON 对象字符串：

| 命令 JSON | 行为 |
| --- | --- |
| `{"command":"start","pipeline":"fps"}` | 验证名称后停止活动会话，启动目标 pipeline |
| `{"command":"pause"}` | 暂停接收新帧和启动新样本，在途任务继续 |
| `{"command":"resume"}` | 恢复暂停的会话 |
| `{"command":"stop"}` | 收尾会话，保留程序及控制接口 |
| `{"command":"shutdown"}` | 收尾并退出程序 |

command 必须小写，start 的 pipeline 须为非空字符串，查找前去除首尾空白。非法 JSON、未知命令或缺失 pipeline 只记录日志 warning，不修改 last_error 或 warnings 计数。合法命令执行失败记录 last_error。未知 pipeline 保留当前会话及暂停状态；有效目标 setup 失败时，原会话已结束，状态为 IDLE/FAILED。无活动会话时 pause/resume/stop 不启动采集。

CLI 无需采集配置，使用独立匿名 ROS 节点，不加载标定、DAG 或推理模型：

```bash
data_collect_dag run start fps
data_collect_dag run pause
data_collect_dag run resume
data_collect_dag run stop
data_collect_dag status
data_collect_dag shutdown
data_collect_dag run start fps --control-topic /vehicle/control --timeout 5
data_collect_dag status --status-topic /vehicle/status --timeout 5
```

写命令接受 `--control-topic`，status 接受 `--status-topic`；`--timeout` 为正有限秒数，默认 5，分别用于 Master 检查及 topic 连接／消息等待。客户端检查 Master，发送前等待订阅者，查询等待状态消息及活动发布连接；无目标或超时返回 1，参数错误返回 2，成功返回 0。同步发布可能产生 Noetic 的 queue_size SyntaxWarning，须结合退出码与状态判断结果。

成功退出表示已发布，执行是异步的，无请求 ID 或执行回执。直接使用 ROS 发布相同命令：

```bash
rostopic pub -1 /data_collect/control std_msgs/String "data: '{\"command\":\"start\",\"pipeline\":\"fps\"}'"
```

## 生命周期与错误边界

`run launch --config CFG [--pipeline NAME] [--background]` 创建进程，默认启动 init；run start 仅控制已有进程。参数放在叶子命令后。本机完整 ROS 节点名决定实例锁，前后台共用，IDLE 时也持有；不同名称可并存，应分配独立控制／状态 topic。

| 阶段 | 检查及失败表现 |
| --- | --- |
| 静态检查 | inspect 校验整个配置，不检查在线 topic、消息包、标定／模型或 CUDA，不创建输出 |
| 应用启动 | 获取锁、解析配置、加载并校验标定、连接 Master、解析全部配置消息类型；失败在终端或后台日志报告，进程返回非零 |
| 会话 setup | 容量准入、创建目录、topic 预检查和节点初始化；失败通常保持进程运行，报告 IDLE/FAILED |
| 会话运行／停止 | 在途任务收尾，写索引和摘要；清理或写入失败记 FAILED，并通过日志及 last_error 报告 |

消息类优先使用已安装包，无法解析时尝试从 ROS 包的 .msg 动态生成。所有配置 topic 均需可解析，即使当前 pipeline 不使用；启动 Master 探测约 5 秒。pipeline 的 topics/time_delay_ms 必须同时配置或同时省略：检查窗口内各 topic 至少新收到一条消息，计数发生在转换之前，不验证速度、时间戳或同步。

容量准入失败不创建会话目录；目录创建失败不写摘要。目录创建后的 setup 失败尝试写 setup_failed 摘要，不写 saved_samples.json。启动预检查可被 shutdown、SIGINT/SIGTERM 或外部 ROS 关闭取消，检查取消标记间隔至多 100 ms；正常取消写 STOPPED 摘要及退出原因，不写样本索引。取消不强行中断节点初始化或磁盘写入。

shutdown、信号和外部 ROS 关闭均进入同一控制队列。正常收尾 end_reason 分别为 external_shutdown、signal_<编号>、ros_shutdown。rosnode kill 或其他主机注册同名节点也触发退出；启动期间 ROS 已关闭则不启动初始 pipeline。进程退出释放本机锁并停止发布状态；该机制不检测 Master 丢失或自动重连。stop_timeout_sec 只限制部分线程等待，不是整体退出时限。

### 连续采集状态

raw pipeline 使用相同控制协议，samples_saved 为成功提交的完整相机／雷达组数；在线不验证位姿覆盖，导出可能排除已保存组。同步失败、源时间缺口／回退、车速过滤及手动暂停形成内部片段边界，不直接结束 session。`speed_source: null` 关闭车速门控；指定来源时，即使阈值为 0 也需要有效状态。

pause_until_empty 在队列满时排空并关闭片段，再恢复接收；该内部过程不改变 RUNNING/PAUSED，不覆盖手动 pause/stop/shutdown。input_recovery 默认开启，证实积压持续 500 ms 且没有新完整组后异步重建受影响订阅，最小重试间隔 2000 ms。恢复可持续重试并保持 RUNNING；last_error 的 input_recovery: 表示活动告警，下一完整组接纳时清除自身告警，累计 warnings 保留。

RUNNING 不保证样本持续增长，应同时检查 samples_saved、原因计数及日志。队列溢出的 stop 策略、写入失败或排空超时报告 FAILED。配置、周期隔离和完整计数规则见 [连续原始采集](architecture.md#连续原始采集)。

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

容量字段使用十进制 GB；`disk_free_gb` 和 `output_size_gb` 保留两位小数，配置门槛保留配置数值。`output_size_gb` 使用缓存，状态查询不扫描输出目录。容量检查规则见 [YAML 配置](architecture.md#2-yaml-配置)。

容量拒绝启动时保持 `IDLE`，最近结果为 `FAILED`，不创建该会话目录。运行中达到容量上限或检查失败时，停止新样本并收尾，进入 `IDLE` / `FAILED`。错误使用 `storage_limit_reached`、`insufficient_disk_space` 或 `storage_check_failed` 标识；运行中失败的摘要也记录对应 `end_reason`。释放空间后可显式 `start` 重试。

## 确认结果

发送 stop 前记录 current_session_id，等待 IDLE，再读取对应会话的 session_summary.json，检查 end_status、end_reason、last_error 和 save_outputs。正常停止的 saved_samples.json 顶层为 `{"items": [...]}`，setup 失败不生成；文件写入错误可能使其缺失。

IDLE 仅表示无活动会话，不保证输出写入成功。shutdown 或 ROS 关闭时也可能没有最终 IDLE 消息，须结合进程退出、日志及文件确认。Xtreme1 保存失败可留下部分帧，使用 dataset check 检查文件集合；raw 结果使用组索引及片段关闭信息。输出格式见 [运行参考](architecture.md#4-数据与文件)，诊断工具见 [工具指南](../tools/README.md)。
