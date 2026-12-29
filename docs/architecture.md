# 运行架构与配置参考

本文对应当前 `src/data_collect_dag/` 实现。安装和 CLI 示例见 [README](../README.md)；ROS 控制消息格式见 [外部接口](ros_external_system_architecture.md)。

仓库通用工具由 `python3 tools/toolkit.py` 调用，实现位于 `tools/lib/`；RAW Session 统计和 Custom nuScenes 导出通过已安装的 `data_collect_dag tools stats/export` CLI 运行，离线查看器仍使用 `tools/nuscenes/viewer.py`。这些离线工具读取会话或交付文件，不通过采集程序的控制队列执行。`tools export` 默认 `--mode raw`，可显式用 `--mode nus` 重命名已有交付并硬链接输出到新目录；参数、校验和失败残留见 [工具指南](../tools/README.md#custom-nuscenes-导出)。

## 1. 运行路径

```text
启动 CLI run launch --config
    -> InstanceGuard: 获取完整 ROS 节点名对应的本机锁
    -> AppRuntime: 加载配置、标定并绑定控制队列
    -> RosAdapter: 初始化 ROS，订阅 topic，发布状态
    -> 控制队列 -> SessionManager: 管理一个活动 session
    -> SessionRuntime: 容量检查、创建会话目录、节点初始化
    -> 输入缓存 -> 主帧接纳/队列 -> DagExecutor -> 处理节点
        -> 普通保存节点 -> 会话文件
        -> 连续采集 record_group -> 按序接纳 -> RecordingRuntime -> 片段文件

控制 CLI run start/pause/resume/stop 或根级 shutdown
    -> 匿名 CLI 节点 -> control_topic -> 采集程序的控制队列
查询 CLI status
    -> 匿名 CLI 节点 <- status_topic <- StatusSnapshot
离线 CLI init / inspect / clean
    -> 导出模板 / 静态配置检查 / 清理会话目录 -> 退出
独立 CLI tools ros timing / sync / record
    -> 时间诊断或 rosbag2 录包（不启动采集 Session）
```

### 实例与进程

`run launch` 创建采集系统进程，要求 `--config`，省略 `--pipeline` 时使用 `init`；`run start NAME` 仅控制已有进程中的 pipeline，无目标实例时返回失败。单独执行 `run` 显示该命令组帮助，返回 0。`run pause`、`run resume` 和 `run stop` 控制当前 pipeline，`status` 和 `shutdown` 保留在根级。参数须放在叶子命令之后；`--config`、`--pipeline`、`--background` 属于 `run launch`。

启动时 CLI 先读取 `ros.node_name`：相对名称使用 `ROS_NAMESPACE`，绝对名称指定完整命名空间；未设置 `ROS_NAMESPACE` 时默认完整名称为 `/data_collect_dag`。初始化 ROS、加载标定和构造运行时之前，以 `ROS_DOMAIN_ID`（默认 0）和完整名的 SHA256 获取非阻塞独占 `fcntl.flock`，锁路径为 `/tmp/data_collect_dag-<SHA256>.lock`。配置路径、输出路径及用户目录不影响锁的身份。

锁在 `IDLE`、`RUNNING` 和 `PAUSED` 时都被持有。重复启动返回非零并报告 `ROS node <完整名称> is already running.`。不同完整节点名可以并存；分别控制时须配置不同的 control/status topic。本机锁在进程退出后释放；保留锁文件以维持后续启动使用同一 inode。互斥范围为本机。

`run launch --background` 由父进程先获取锁，再用当前 Python 和 `Popen(pass_fds=...)` 执行 `python -m data_collect_dag run launch ... --instance-lock-fd FD` 创建独立进程。隐藏参数 `--instance-lock-fd` 属于 `launch`，与 `--background` 互斥。子进程继承锁，父进程仅关闭自己的描述符。PID 表示子进程已经创建；后续配置、标定和 ROS 初始化的结果通过日志诊断。子进程继承环境及工作目录，stdout/stderr 追加到 `<output.root_dir>/background.log`。

### 控制与会话

`AppRuntime.run()` 启动 ROS adapter 和控制线程，然后提交一次 `start`，默认 pipeline 为 `init`。ROS 回调将命令放入队列，控制线程串行执行 session 操作。`start` 先验证名称，再停止活动 session 并构造新 session；名称不存在时保留活动 session、暂停状态及计数，并写入 `last_error`。名称有效但新 session 初始化失败时，原 session 已停止，工具进入 `IDLE` 并报告错误。

`pause` 停止接收新帧及启动新样本；`resume` 恢复，活动时长不累计手动暂停时间。普通 Pipeline 的在途任务可继续；连续采集的手动暂停结束当前 Recording、重置输入代次，未接纳的旧代次结果不再保存，已接纳的任务继续写入。`stop` 结束 session，程序继续接受控制。`shutdown`、SIGINT 和 SIGTERM 通过控制队列收尾并退出整个程序。普通 Pipeline 停止时请求取消，连续采集停止时先停止接收并尝试排空主帧任务及已接纳的异步保存，再写入索引和摘要；两者均受停止超时约束。

退出请求入队时同时取消正在创建的 session：SessionManager 在 `session.start()` 完成前公开 `starting_session`，SIGINT、SIGTERM、shutdown 和外部 ROS 关闭可直接设置其启动取消事件。启动容量扫描使用同一取消事件，文件遍历在目录项之间检查取消；取消不会跳过正常启动时的全量容量扫描或磁盘上限检查。启动日志按阶段输出 `session startup stage=<name> state=started/completed/failed/cancelled` 和耗时，阶段包括 `storage_reconcile`、`storage_limit_check`、`disk_free_check`、`session_directory_create`、`nodes_setup`、`session_bind`、`sample_workers_start` 和 `monitor_threads_start`。如果在创建会话目录前取消，状态记为 `STOPPED`，不创建空会话目录；目录创建后取消则释放已创建资源并写入 `STOPPED` 摘要。取消本身不设置 `last_error`；清理或摘要写入失败仍报告 `FAILED`。取消是协作式的，可在目录项之间中断扫描，但不能强制打断单次阻塞的文件系统系统调用、节点初始化或已提交的磁盘写入。

ROS2 adapter 使用进程独立的 Context。主节点承载媒体、其他输入和控制接口；配置中存在 `localization` 或 `odometry` 角色时，在同一 namespace、DDS 域和 Context 内创建 `<主节点名>_pose` 辅助节点，仅承载这两种角色的普通 DAG 订阅，由独立线程和单线程 Executor 调度。连续采集的 `record_group.pose_source` 则使用 [连续原始采集](#连续原始采集) 所述的 Session 专属进程；仅用于记录的定位源在主进程中取消订阅，Session 解绑时恢复。辅助节点不提供控制接口，进程互斥仍按主节点完整名加锁。主进程订阅恢复在所属 Executor 上执行，一批恢复只报告一次完成结果。

应用处理信号，Context 关闭或任一 Executor 失败进入应用控制队列（`end_reason: ros_shutdown`）。会话收尾后通知两个 Executor 退出，线程共用最多 5 秒的 join 预算，各 Executor shutdown 最多等待 1 秒，再销毁已退出的节点和 Context。单个退出步骤失败仍尝试清理另一路，超时通过错误报告。应用启动阶段创建 ROS 资源失败也执行相同清理，此时尚未创建采集 Session 或媒体文件。同名 ROS2 节点可在图中并存，采集进程互斥由本机锁保证。

命令使用标准库 `queue.Queue` 传递，控制线程串行执行。会话目录创建后的 setup 失败与正常停止共用资源释放及摘要构造方法：请求取消、停止存储监控、解绑 session、限时等待工作线程及持续时间监控线程、逆序节点 teardown，最后等待节点线程池退出。单步清理失败继续执行后续步骤并聚合错误。目录创建前的容量检查失败直接报告 `IDLE` / `FAILED`，不创建该会话目录；目录创建失败也不会写摘要。目录创建后的 setup 失败尝试写入原因为 `setup_failed` 的失败摘要，不写 `saved_samples.json`；正常停止尝试写入样本索引和摘要，清理失败时记录 `FAILED` 及对应原因。文件写入失败通过日志和 `last_error` 报告，不能保证索引或摘要存在。

状态中的 `tool_state` 表示当前工具状态，`recent_session_status` 保留最近结束的 session 结果，后续成功启动不会清空它；两者分别为 `RUNNING` 和 `STOPPED` 是有效组合。当前 session 标识在 `IDLE` 时清空，计数保留至下一次成功启动。

控制客户端按需导入 `ros_control_client.py`，使用匿名 ROS 节点，发送控制 JSON 或读取一次状态；它不创建采集运行时。Topic 覆盖、超时和消息格式见 [ROS 控制接口](ros_external_system_architecture.md)。导出和清理命令见 [README](../README.md)。

### 离线配置检查

`inspect --config CFG [--pipeline NAME]` 复用 `load_app_config`，先校验整个文件再生成摘要。输出包含程序版本、配置及输出路径、存储限制、标定路径、配置中的 ROS 节点名和控制/状态 topic、topic 数量及 pipeline 描述和主数据源；指定 pipeline 时增加输入清单、QoS、停止条件、节点和边，以及适用的连续性和运行参数。省略的接口显示为未配置。

静态检查包括结构、引用、节点类型、起止节点、环路、可达性和已实现的节点参数约束。它不导入节点实现、不获取实例锁、不连接 ROS、不读取标定或模型、不创建目录或会话；成功时明确说明 topic 在线情况、消息包、标定/模型加载及 CUDA 未检查。配置错误或未知 pipeline 返回非零；其他 pipeline 的错误也不会被跳过。初始化与查看实现分别位于 `config_templates.py` 和 `config_summary.py`。

静态通过不等于所有节点已具备运行条件。例如，保存节点的相机绑定及标定是否齐全、点云节点的外参是否存在，要到 session 的节点 `setup()` 阶段检查。静态解析允许省略 `calibration.path`，但启动 `AppRuntime` 时必须提供并成功加载该文件。

### 数据执行

`RosAdapter` 订阅所有配置的 `ros.topics`。活动 session 绑定后，符合该会话接纳条件的帧进入 `SessionInputCache`；手动暂停及停止时不接收新帧，连续采集排空或输入恢复期间不接纳缓存帧。`main_source` 消息触发主帧事件，按配置延时处理；配置 `recording_gate` 时先由会话查询统一门控状态，未就绪不入队。普通队列满时尝试丢弃最旧事件；连续采集按反压策略排空；`sample_workers` 消费主帧，`node_workers` 执行 DAG 节点。

缓存的 `max_age_sec` 以接收时间计算，在该 topic 收到新帧时清理旧缓存；普通匹配查询不主动按接收时间淘汰帧。时间同步、车速筛选和运动补偿使用消息源时间戳，因此相关传感器需要一致的时间基准。`main_frame_delay_ms` 从主帧被会话接收时起计算，不是源时间修正，也不等于消息 AGE。

`DagExecutor` 只在前驱全部返回 `OK` 后提交后继。非 `OK` 结果停止该样本后续调度并请求取消；已提交任务等待返回。节点异常转为 `FAIL_SAMPLE`。数据、元信息和节点计时通过 `SampleContext` 传递。

## 2. YAML 配置

核心字段和解析行为定义于 `config.py::load_app_config`。

| 字段 | 行为 |
| --- | --- |
| `output.root_dir` | 会话输出目录，默认 `output` |
| `output.disk_storage_limit_GB` | root_dir 内普通文件总大小上限；达到上限拒绝启动，运行中达到上限则停止新样本 |
| `output.disk_storage_need_GB` | 每次新任务开始时要求所在文件系统的最小空闲空间；暂停恢复不复查 |
| `calibration.path` | 启动运行时必须存在的标定 JSON 文件路径 |
| `ros.node_name` | ROS 节点名，默认 `data_collect_dag`；相对名使用 `ROS_NAMESPACE`，绝对名指定完整命名空间；本机按 DDS 域和完整名互斥 |
| `ros.control` | 可选 `control_topic`、`status_topic`、`start_service`、`stop_service`、`status_service`；省略的接口不注册 |
| `ros.topics.<key>` | 非空 topic 集合；每项定义 `topic`、`msg_type`（`包/msg/类型`）、`role`；`sensor_name` 默认使用 key |
| `ros.topics.<key>.qos` | 固定 `keep_last`，`depth` 默认 50，`reliability` 为 `best_effort`（默认）或 `reliable`，`durability` 为 `volatile`（默认）或 `transient_local` |
| `ros.topics.<key>.speed_field` / `speed_unit` | `vehicle_status` 必填。点分隔字段路径，单位为 `m/s` 或 `km/h` |
| `cache.defaults_by_role` / `cache.topic_overrides` | 按 role 定义每个 topic 的 `max_frames`、`max_age_sec`，再按 topic 覆盖 |
| `runtime` | 线程、队列、延时、超时配置 |
| `pipelines.<name>` | `main_source`、`nodes`、`edges`，以及可选 `description`、`topics`、兼容字段 `time_delay_ms`、`runtime`、`continuity` 和 `stop_conditions` |

`data_collect_dag status` 的运行摘要包含采集进程版本、已加载配置及标定的绝对路径、输出根目录和当前／最近会话目录；路径随会话生命周期更新，容量准入失败不报告未创建的会话目录。字段、兼容性及失败语义见 [ROS 状态消息](ros_external_system_architecture.md#状态消息)。查询不读取配置或扫描数据目录。

运行时默认值：

| `runtime` 参数 | 默认值 |
| --- | ---: |
| `debug` | `false` |
| `sample_workers` | `1` |
| `node_workers` | `4` |
| `main_frame_queue_size` | `20` |
| `main_frame_delay_ms` | `0` |
| `stop_timeout_sec` | `5.0` |

`sample_workers`、`node_workers`、`main_frame_queue_size` 必须大于等于 1，`stop_timeout_sec` 必须大于 0。此超时用于会话样本和保存工作线程的共同排空期限。超时后会话报告失败，仍在系统调用中的 I/O 无法由 Python 取消。

`demo/cfg.yaml` 的全局 runtime 使用 `debug: true`、`sample_workers: 1`、`node_workers: 2`、队列大小 `2`、主帧延时 `20` 毫秒和停止等待 `1.0` 秒；`x2`、`x2_v2` 和 `x2_v2_lidar_only` 覆盖这些值，实际参数见 [连续原始采集](#连续原始采集)。

两个容量参数使用十进制 GB（1,000,000,000 字节），接受有限的非负数；省略、`null` 或 `0` 关闭对应检查。比较使用未舍入的容量：目录大小大于等于 limit 拒绝启动，空闲空间小于 need 拒绝启动。检查在创建会话目录之前执行；root_dir 不存在时视为零大小，在最近存在的父目录查询空闲空间。

启用 limit 后，启动时扫描 root_dir，统计所有普通文件的逻辑大小（包括其他文件、诊断和日志），不跟随符号链接。写入增量与每帧检查使用容量缓存；会话 `debug.log` 和根目录 `background.log` 每秒更新，后台每 30 秒扫描校准外部改动。超限或容量查询失败后停止接收新帧，经控制队列结束会话；连续采集会尝试排空已接纳数据。允许在途数据及收尾文件造成少量超额；此限制不是磁盘配额。status 查询和 ROS 回调不扫描目录。

`clean --config CONFIG --keep-days N` 仅加载输出配置并清理后退出，不启动运行时；不提供配置会明确报错，不自动选择清理目录。只删除 root_dir 的直接普通会话子目录，完整格式为 `YYYYMMDD_HHMMSS_八位小写十六进制后缀`，按目录名中的有效本地日期判断。N=0 删除全部会话目录；N>0 删除早于今天减去 N−1 天的目录，未来日期保留。其他目录、文件及符号链接保留；root_dir 不存在时成功退出，删除失败返回非零。清理命令不接受 `--pipeline`。清理应在采集停止时执行。

最小配置示例：先准备标定文件、加载 Humble，并发布相应 topic；通过 `run launch --config CONFIG --pipeline example` 启动。此 DAG 仅接收样本，不保存传感器文件。

```yaml
output:
  root_dir: ~/DATA_COLLECT
calibration:
  path: /absolute/path/calibration.json
ros:
  node_name: data_collect_dag
  control:
    control_topic: /data_collect/control
    status_topic: /data_collect/status
  topics:
    camera:
      topic: /camera/image_raw
      msg_type: sensor_msgs/msg/Image
      role: image
cache:
  defaults_by_role:
    image:
      max_frames: 10
      max_age_sec: 1.0
pipelines:
  example:
    main_source: camera
    nodes:
      - node_id: start
        type: start
      - node_id: end
        type: end
    edges:
      - [start, end]
```

**路径规则：** `output.root_dir`、`calibration.path` 在解析 YAML 时使用 `Path.expanduser().resolve()`；YOLO 节点在初始化时展开 `model_path` 的用户目录并检查文件存在。相对路径均以进程当前工作目录为基准，不以 YAML 文件所在目录为基准。仓库示例从仓库根目录启动；`init` 导出的标定和模型路径已经是绝对路径，可从任意工作目录启动。

### Pipeline 规则

- `description` 是可选字符串，省略时为空字符串；解析后保存在 `PipelineDefinition.description`，供 `inspect` 展示。
- `main_source` 必须是 `ros.topics` 中已定义的 topic key。
- `nodes` 中必须恰有一个 `type: start` 和一个 `type: end`；`edges` 引用的节点必须存在；图必须无环，且每个节点都可从 start 到达并可到达 end。
- 每个节点要求 `node_id` 和 `type`，可配置 `inputs`、`outputs` 和 `config`；`inputs` / `outputs` 的值是样本上下文中的键名。
- 可选 `topics` 为输入清单，可独立配置；`time_delay_ms` 兼容读取并静态校验，不触发输入预检查。
- `stop_conditions.max_duration_sec` 和 `max_saved_samples` 都可省略；达到条件后结束当前 session，状态为 `COMPLETED`。持续时间不累计暂停时间。
- 缓存必须为每个 topic 提供 `max_frames` 与 `max_age_sec`，由 `defaults_by_role` 与 `topic_overrides` 合并；同名 override 覆盖对应默认字段。
- 可选 `runtime` 逐字段覆盖全局运行参数。可选 `continuity` 配合图中的唯一 `record_group` 节点启用分段、异步保存和输入恢复；`recording_gate` 为可选节点，其结构和配置约束见 [连续原始采集](#连续原始采集)。

### Demo pipeline

`demo/cfg.yaml` 的实际处理和输出如下。所有 pipeline 均无输入预检查或预热；连续采集不做 FPS 限频，原图指未去畸变、以 JPEG 编码保存的图像。

| Pipeline | 图像 | 点云 | 保存数据集 | 输入清单 topic 数 | 活动时长上限 |
| --- | --- | --- | --- | ---: | ---: |
| `init` | 仅同步 | 仅同步 | 不保存 | 15 | 2 秒 |
| `x2` | 五路原图 | 五路 PointCloud2 原始字段（`/rslidar_points`） | 完整组及独立定位 | 12 | 无 |
| `x2_v2` | 五路原图 | 五路 PointCloud2 原始字段（`/tanway/scope`） | 完整组及独立定位 | 12 | 无 |
| `x2_v2_lidar_only` | 无 | 五路 PointCloud2 原始字段（`/tanway/scope`） | 纯雷达完整组 | 5 | 无 |

四个示例均不使用推理包。自定义 DAG 仍可使用 Xtreme1、图像去畸变、点云变换及 YOLO 等内置节点。会话完成后程序保持可控制状态，不自动退出。

`x2` 与 `x2_v2` 只在主雷达 key、topic 及相应同步和保存引用上不同；其他配置相同。两套配置分别使用 `top_lidar` 和 `top_lidar_scope`，存储名均为 `top_lidar`。`x2_v2_lidar_only` 不要求相机、定位或车速在线；全局 `ros.topics` 的消息类型仍须可解析。`init` 不按速度筛选，也不等待输入就绪。配置不热加载，修改后须重新启动。

## 3. 内置节点

节点名称与模块、类加载信息统一定义于轻量注册表 `node_registry.py::NODE_TYPES`，配置解析拒绝未知类型，运行时按需加载节点实现：

| 类别 | 节点类型 | 功能 |
| --- | --- | --- |
| 图结构 | `start`、`end` | 样本 DAG 的入口和出口 |
| 采样频率 | `fps_guard`、`fps_marker` | 根据主帧时间戳限频并更新 gate 标记 |
| 速度筛选 | `speed_gate` | 按主帧时间匹配车速，跳过低速或速度不可用的样本 |
| 同步 | `time_sync`、`multi_time_sync` | 依据时间戳匹配缓存帧；支持 `nearest`、`latest_before` |
| 区域筛选 | `localization_range`、`pointcloud_radius_crop`、`pointcloud_roi_crop` | 按定位范围或空间范围筛选 |
| 点云 | `pointcloud_motion_compensation`、`pointcloud_transform`、`aggregate_pointclouds` | 运动补偿、坐标变换、聚合 |
| 图像 | `image_undistort` | 根据标定文件去畸变 |
| 推理 | `yolo_gate` | 用 Ultralytics 加载本地模型，按类别/置信度/面积筛选 |
| 保存 | `xtreme1_structured_save` | 保存 Xtreme1 风格的图片、PCD 和标定配置 |
| 门控 | `recording_gate` | 可选连续采集周期门控，紧接 start，不阻塞 DAG 线程 |
| 保存提交 | `record_group` | 将 DAG 的完整媒体组，定位独立保存交给异步保存 |

`fps_guard` 根据主帧时间戳、同一 `gate_id` 的最近标记和正数 `max_fps` 决定是否通过；`fps_marker` 更新时间戳。demo 将 marker 接在保存节点之后。实现位于 `nodes/common.py`。

`time_sync` 通过 `inputs.reference_frame` 指定参考帧、`config.source` 指定 topic key，匹配结果写入 `outputs.matched_frame`。`multi_time_sync` 使用同一参考帧逐路匹配 `config.sources`，输出键由 `outputs.<source>` 指定，省略时使用 source 本身。两者默认 `strategy: nearest`、`max_time_diff_ms: 50`、`wait_timeout_ms: 0`、`required: false`。`nearest` 可等待缓存中的匹配帧；多路同步共用一个等待截止时间，不为每路重新计时。`latest_before` 只查询不晚于参考时间且年龄在限额内的最近缓存帧，不等待新消息。必选数据缺失时跳过样本，非必选数据缺失时继续并记录 warning，不写对应输出。

`pointcloud_motion_compensation` 需要点级时间戳、参考帧，以及覆盖点云时间范围和参考时刻的至少两帧定位数据；`pose_wait_timeout_ms` 默认 `0`，可配置等待覆盖，`localization_margin_ms` 默认 `200`，用于扩大定位查询范围。`required` 默认 `true`，缺少时间戳或定位覆盖时跳过样本；设为 `false` 时可返回 warning 并继续，但不会生成补偿后的输出。`use_base_frame` 默认 `false`；demo 显式设为 `true`，供保存节点使用。`pointcloud_transform` 只使用 `sensor_topic` 对应的静态外参转换到 `base`，不需要点级时间戳或定位数据。

`speed_gate` 要求 `inputs.reference_frame` 指向参考帧，`config.source` 引用 `role: vehicle_status` 的 topic。该 role 按 `speed_field` 从消息读取数值，按 `speed_unit` 转为 m/s，并使用正数 `header.stamp`。实车 demo 使用 `vcu_msgs/msg/ICCPStatus` 的 `current_speed`（m/s）。定位 role 支持 `igv_msgs/msg/Location` 的 `car_pose`、`vel`、`gyr`、`status`、`state` 和 `timestamp`（沿用 ROS1 的 epoch 秒／毫秒／微秒／纳秒量级转换），也支持标准 `Odometry` 结构及其 `header.stamp`；位姿须对应采集使用的父子坐标系。demo 的车速缓存保留 100 帧、2 秒。节点按源时间戳选取不晚于参考帧的最近状态，忽略到达顺序；默认不等待，设置 `wait_timeout_ms` 可从主帧入队起等待缺失的车速。两者必须使用同一时间基准。

```yaml
- node_id: speed_gate
  type: speed_gate
  inputs:
    reference_frame: main_frame
  config:
    source: iccp_status
    min_abs_speed_mps: 0.01
    max_age_ms: 500
```

`min_abs_speed_mps` 默认为 `0.01`，必须为非负、有限且不超出 float32 范围的数值；阈值以 float32 精度比较，绝对速度小于阈值时返回 `SKIP_SAMPLE`，等于阈值时通过。`max_age_ms` 默认为 `500`，必须为正的有限数值，年龄恰好达到上限仍有效。速度状态缺失、过期或只有未来消息时，跳过原因是 `<node_id>_speed_not_matched`；最近状态的速度为 `NaN/Inf` 时为 `<node_id>_invalid_speed`，不会回退使用较旧的有效速度；低速时为 `<node_id>_below_min_speed`。原因进入现有 `skip_reasons`，debug 日志包含速度、阈值、源时间戳和年龄。有效车速恢复后普通 Pipeline 可继续，连续采集还受门控及分段策略约束。自定义限频 DAG 可将节点串在 `start` 与 `fps_guard` 之间；`x2` 和 `x2_v2` 将其接在 `recording_gate` 之后，跳过的帧不会进入后续同步、推理、保存，也不会更新保存 FPS 标记。自定义配置通过显式添加节点启用过滤。

`xtreme1_structured_save.config.include_distortion_params` 是布尔值，默认 `false`；设置为 `true` 时，在每个相机 JSON 的 `items[i]` 中增加与 `camera_internal` 同级的 `dist_model` 和 `dist_coeffs`。数值取自对应源标定，系数不随分辨率缩放；内参根据保存分辨率缩放。节点初始化时验证畸变参数；启用该模式但存在对应相机的去畸变元数据时拒绝保存该样本，避免参数与图像不匹配。`include_distortion_params: false` 时不写入这些字段。

`yolo_gate` 的 `config` 必须包含 `model_path`、`class_names`、`confidence_thresholds`、`min_area_ratios`、`predict_conf`，同时将图像输入映射为 `inputs.image`。三个列表非空、长度一致并按下标对齐，类别名不可重复，阈值为 0 到 1 的有限数值；`predict_conf` 不得大于最小的类别阈值；`failure_policy` 只接受 `skip_sample`。`device: cpu` 为默认设置；`gpu`、`cuda` 映射到设备 `0`，`gpu:N` 映射到 `N`；`device: auto` 对非 `.engine` 模型优先检查 CUDA；仅在自动选择了 CUDA 且推理失败时，才改用 CPU 重试当前及后续样本。明确指定 CUDA 且不可用则初始化失败；TensorRT `.engine` 不支持自动切换到 CPU。

`ultralytics` 和 `torch` 在 YOLO 初始化的相应路径中导入；非 YOLO pipeline 使用基础依赖。ONNX 模型也由 `yolo_gate` 通过 Ultralytics 加载。

## 4. 数据与文件

`ros_messages.py` 将 ROS 消息包装为图像、点云、定位、IMU、里程计、车辆状态或文本 frame。图像解码和点云解析可以在处理节点使用数据时延后进行。

`Image` 解码支持 `bgr8`、`rgb8`、`bgra8`、`rgba8`、`mono8` 和 `bayer_rggb8`；`PointCloud2` 要求 `x/y/z` 字段，`intensity` 和点级 `timestamp` 可选。点级时间戳仅识别秒或纳秒量级；缺少有效点级时间戳时，默认 `required: true` 的运动补偿节点会跳过样本。

标定 JSON 通过 `app.py::load_calibration` 读取，使用顶层 `images` 和 `pointclouds`。标定文件的相机、雷达条目提供 `sensor2base` 和 `base2sensor` 双向矩阵；相机加载时校验两者有限、可逆且互逆，必须使用这两个相机外参字段。内部点云计算将雷达条目归一化为 `sensor2base` 单矩阵；写入新 RAW `calibration.json` 时恢复双向矩阵条目。RAW manifest 保持格式版本 2，媒体、索引及轨迹文件格式不变。

采集运行时目前只接受相机标定 `dist_model: equidistant`，要求 `dist_coeffs` 含四个有限数值，顺序为 OpenCV fisheye 的 `[k1, k2, k3, k4]`。加载标定时会校验 `images` 中的每一项，即使选中的 pipeline 不去畸变也要通过此校验。`image_undistort` 使用 OpenCV fisheye 映射；输入与标定宽高比一致时缩放内参，宽高比不一致时跳过该样本。`write_debug_artifacts: true` 将诊断图像和参数写入会话的 `diagnostics/undistort/` 目录，默认值为 `false`。图像处理经 `opencv_compat.py` 按需导入 `cv2`，可复用系统 OpenCV；安装方式见 [README](../README.md#环境要求)。

车型标定位于 `demo/calibration/<car-id>/cali.json`，仓库 YAML 默认指向 SA4。`init` 按所选车辆标定识别唯一参考雷达：包含 `sensor2base` 且不含辅助雷达字段 `sensor2lidar0` 的条目。保持 `top_lidar`（`/rslidar_points`）和 `top_lidar_scope`（`/tanway/scope`）的独立定义及三个采集 DAG 不变，只将检查用 `init` pipeline 的主雷达输入清单和同步 source 选择为与标定匹配的 key；无法唯一识别或不匹配模板则导出前失败。`python3 tools/toolkit.py calibration convert VEHICLE_DIR -o OUTPUT` 读取外部车型目录并生成标定 JSON，来源及双向矩阵规则见 [标定转换](../tools/README.md#标定转换)。全部解析成功后自动创建输出父目录；省略 `-o` 时写入输入车型目录内的 `cali.json`。`tools/cali_parser.py` 委托同一实现。

`bash tools/batch_cali_parser.sh [OPTIONS] [CAR_ID ...]` 批量调用同一转换入口，将结果写入 `<output-root>/<小写 car-id>/cali.json`。其默认车辆列表是待转换目标，不代表这些车辆全部已有随包标定；`init` 可导出的车型以实际模板资源为准。输入来源、覆盖行为和预演参数见 [批量标定转换](../tools/README.md#批量标定转换)。

一次 session 的根目录是：

```text
<output.root_dir>/<session_id>/
  debug.log
  saved_samples.json
  session_summary.json
  xtreme1/<dataset_name>/
    camera_config/<timestamp_ns>.json
    lidar_point_cloud_0/<timestamp_ns>.pcd
    camera_image_0/<timestamp_ns>.jpg
    camera_image_1/<timestamp_ns>.jpg
    ...
```

`xtreme1_structured_save` 需要已经在 `base` 坐标系下的点云、配置指定的相机图像，以及这些相机的标定数据。节点需要 `inputs.pointcloud` 和非空 `config.cameras`，每个相机绑定包含 `input_name` 与 `topic_key`。绑定顺序决定 `camera_image_N` 和相机 JSON 的 `items[N]` 顺序；文件名取第一路绑定相机的源时间戳（纳秒）。`dataset_name` 默认 `collect_demo`。

JPEG 质量为 95。ASCII PCD 字段为 `x y z intensity has_intensity`：有效 intensity 须为 0 到 255 的整数，缺失值写为 0 并以 `has_intensity: 0` 标识。相机 JSON 顶层为 `{"items": [...]}`，每项包括缩放后的 `camera_internal`、`width`、`height`、按列展开的 `camera_external` 及 `rowMajor: false`；启用 `include_distortion_params` 时包含源畸变参数。

保存节点在 setup 时创建数据集子目录，在处理样本时依次写入图像、PCD 和相机 JSON；整组帧文件不作为一个事务提交，失败可能留下部分文件。是否成功保存以节点写入的 `save_result.saved` 元数据为依据。

`saved_samples.json` 的顶层格式为 `{"items": [...]}`，在正常停止流程中一次性写入保存记录；仅同步的 session 对应空列表。每条记录包含样本及主帧时间戳、相机 topic、处理标记、`xtreme1_paths` 和节点计时。一个样本只要有成功保存的元数据，`samples_saved` 就增加一次，不因多个保存节点而增加多次，也不要求该样本最终 DAG 结果为 `OK`。

多个保存节点共用一个 `save_result`，后成功写入的节点覆盖之前的元数据，因此自定义多保存节点 DAG 的单条 `xtreme1_paths` 只对应最后成功写入的一套数据集；并行执行时不能依赖它固定指向哪一套。`session_summary.json` 的 `save_outputs` 汇总各成功保存节点记录的相机 JSON 和 PCD 路径，不包含 JPEG 路径。需要读取两套数据时，应分别遍历两套数据集目录。

`session_summary.json` 记录 session id、pipeline、开始/结束时间、`STOPPED` / `COMPLETED` / `FAILED` 状态、原因、计数、输出路径和错误。setup 失败与正常停止的文件差异见 [控制与会话](#控制与会话)。指标和 ROS 状态字段见 [外部接口](ros_external_system_architecture.md)。

所有 pipeline 的 `topics` 是输入清单，可独立配置。`time_delay_ms` 可兼容读取并静态校验，但不触发输入等待。应用仍加载配置中的消息类型和标定；会话仍检查存储并初始化节点。无输入也正常创建会话目录及 RAW 元数据，正常停止写入零样本索引和会话摘要，不因缺少消息而记为 setup_failed。

### 连续原始采集

一次成功启动的采集任务为一个 Session；一次以主帧触发的 DAG 执行为一个 Sample；Session 中每段由按序提交的完整媒体组组成的数据称为 Recording。Recording 的时长按首末成功提交主帧的源时间差计算，不含排空或片段间隔。正常关闭、无保存错误且达到 `continuity.target_sec` 的片段标记 `meets_target: true`。目标时长不是定时切段周期，也不保证在缺帧、用户停止或资源限制时每段都达标。

`recording_gate` 是可选的普通 DAG 节点，复用 BaseNode、节点注册表及 DagExecutor；状态和资源管理属于 RecordingRuntime，SessionRuntime 在主帧入队前查询同一门控，节点执行时再次检查输入代次及门控状态，最终由按序接纳逻辑原子检查容量。未配置该节点的自定义连续 Pipeline 保留原有分段行为。配置门控时必须有 `continuity` 和唯一的 `record_group`，门控最多一个且为 start 的唯一后继（其唯一前驱为 start）；主数据源、全部保存媒体及指定的定位源必须列入 Pipeline 的 `topics`。节点不声明 inputs/outputs。`config.warmup_ms` 可兼容读取并静态校验，但不参与运行；新模板省略该字段。

```yaml
- node_id: recording_gate
  type: recording_gate
```

门控只检查错误、排空和旧保存任务是否释放，不检查输入连续历史、源时间相对落后量、接收新鲜度或定位保护区。首个主帧即可尝试执行 DAG；媒体同步、车速年龄由实际节点在配置的有界预算内检查；定位覆盖仅在导出时检查。无主帧时不会产生 Sample，会话保持 RUNNING，仍遵循停止条件；数据到达后继续处理。输入诊断由用户按需运行 [timing 和 sync](ros_tools.md)。排空期间不接纳新样本，外部状态仍为 RUNNING。

[统一配置](../demo/cfg.yaml) 中的 `x2` 与 `x2_v2` 输入清单包含五相机、五雷达、定位和车速。DAG 由 start → recording_gate → speed_gate → 分层 time_sync → record_group → end 组成。其他相机与主相机匹配，主雷达与主相机匹配，角雷达与已匹配的主雷达匹配，具体窗口见下表。通过边与上下文键声明依赖。主雷达没匹配时，依赖它的角雷达未执行，诊断区分同步失败及上游阻塞。两者的车速阈值为 0，仍需有效车速；缺少定位时不能完成 RAW 录制。录包缺少车速时，可从图和输入清单移除车速，连接 recording_gate 到原车速节点的各后继。

`time_sync.config.min_offset_ms` 和 `max_offset_ms` 为闭区间，表示消息源时间减参考时间。可用负值、正值或不对称区间。两者的窗口匹配在当前缓存中有合格候选时立即返回最近候选，等距取较早者；无候选且最新源时间到达窗口上界时可提前报告缺失。各节点的等待截止时间从主帧进入会话计算，含主帧延迟、排队和上游依赖耗时，不逐节点叠加。该规则对应两者的有界 time_sync、speed_gate 和 record_group；普通 nearest 节点仍使用各自的等待实现。

`record_group.inputs` 与 `config.sources` 一一对应，保存完整媒体组；setup 继续校验所有相机、雷达标定。`pose_source` 指定 Session 独立定位流，不参与组匹配。`pose_padding_ms`、`pose_max_gap_ms` 和该节点的 `wait_timeout_ms` 为兼容配置，不在采集时等待定位；导出连续性以 export 参数为准。定位通过独立有界队列写入 `raw_recordings/odom.csv`，接收时刻和源时钟段一并保留。`pose_meta.json` 保存共享坐标原点、写入数和错误。manifest 的 `recording.pose_file` 引用该共享文件。

ROS2 实时连续采集在 Session setup 内使用 `spawn` 创建定位进程，采用独立 Context、节点 `<主节点名>_pose_recording` 和单线程 Executor，沿用配置 QoS、DDS 域和 namespace。定位订阅、转换和写入都在该进程内完成，高频消息不经过主进程 IPC 或媒体锁。setup 最多等待 5 秒确认订阅及定位文件建立，不等待首条消息或连续历史；此时会话目录已创建，失败可能保留 RAW 元数据、定位 CSV 表头及失败摘要。自定义 DAG 若同时消费该定位源，主进程保留独立副本供缓存查询，不重复写入定位文件。ROS1、非连续 DAG 及离线帧注入保留进程内写入路径。

定位进程每秒回传累计统计，统计队列最多一份待取快照，父进程缓慢时不阻塞定位接收；父进程合并增量并刷新定位文件容量。ROS2 连续定位在手动暂停和媒体反压期间仍持续保存。停止先停止媒体准入并排空已接纳媒体，再通知定位进程停止接收、排空定位队列并返回最终统计。定位进程忽略终端 SIGINT，由主进程协调关闭；父进程控制通道关闭后自行收尾。正常等待共用 `stop_timeout_sec` 预算，超时后 terminate、kill 和监控线程回收各最多追加 0.5 秒。运行期定位进程或写入失败更新日志和 `last_error`，媒体继续采集，最终 Session 报告 FAILED，不自动重启或覆盖定位文件；无消息或时间缺口由导出验收，不触发停采。

普通同步失败和观测复用只跳过当前组，不清空其他排队媒体，也不按源时间缺口切段。保存容量反压仍会暂停媒体准入并排空，但不关闭当前 Recording；定位队列独立继续写入。定位不参与媒体时钟代次和断流重建。人工暂停、媒体时钟重置和停止可形成存储边界；最终交付 scene 在导出时划分。定位队列满和坏数据计数；公共存储故障仍触发会话保护。

#### 纯雷达连续采集

`x2_v2_lidar_only` 复用连续采集机制，以 `top_lidar_scope`（`/tanway/scope`）为主帧，四路角雷达分别在主帧 ±20 ms 内匹配；每路匹配最多等待 1000 ms，缺少任一路便不保存该组。只接纳五路雷达输入，无速度门控、FPS 限频、相机或定位依赖，不执行坐标变换、融合或运动补偿。连续性间隔、目标时长、反压与输入恢复沿用 `x2` 和 `x2_v2` 的配置和语义。

会话 setup 创建 RAW 元数据；成功提交完整组时，将五路 PointCloud2 原始数据及字段描述分别写入 `raw_recordings/<recording>/frames/<frame>/lidars/<sensor_name>.npz`，并写组索引；不写 JPEG 或轨迹 CSV。正常停止关闭片段并写会话摘要，失败残留遵循本节连续采集契约。目标 10 秒用于片段达标判断，不是定时切段或自动停止。此纯雷达输出保留原始点云，可通过 [Custom nuScenes 导出](../tools/README.md#custom-nuscenes-导出) 按外参静态融合为 `base_link` 点云，不执行运动补偿。导出不修改采集文件；topic 改名可通过 `--lidar-calibration-map` 显式映射。可用 `--lidar-calibration PATH` 指定新的雷达外参文件（车辆模板或 RAW 快照 JSON）重新计算静态融合或运动补偿，原始相机标定和采集数据保持不变。指定文件必须覆盖全部录制雷达，校验失败不回退旧外参；导出报告记录实际来源、绝对路径及 SHA-256。

#### 队列、写入和观测

| 配置 | x2 / x2_v2 示例 | 限制 |
| --- | ---: | --- |
| `ros.topics.*.qos.depth` | 媒体 8，定位 128，车速 32 | DDS 历史深度，每路独立 |
| `cache.*.max_frames/max_age_sec` | 相机 10/1.0，雷达 20/2.0，定位 400/2.0，车速 100/2.0 | 各路匹配历史；帧数及接收年龄（秒）共同限制 |
| `runtime.sample_workers / node_workers` | 4 / 12 | Sample 工作线程和共享 DAG 节点线程 |
| `runtime.main_frame_queue_size` | 24 | 待执行主帧；在途 DAG 受 sample_workers 限制 |
| `runtime.main_frame_delay_ms` | 50 | 主帧接收后最早启动 DAG 的延时，毫秒 |
| `runtime.stop_timeout_sec` | 60 | 停止排空期限，秒 |
| `time_sync.config.min_offset_ms / max_offset_ms` | [-20, 20] / [-50, 50] / [-20, 20] | 其他相机/主雷达/角雷达分别相对其参考源的闭区间，毫秒 |
| `speed_gate / time_sync.config.wait_timeout_ms` | 1000 | 从主帧接收起算的共用等待预算，毫秒 |
| `continuity.pose_queue_size` | 4096 | 独立定位待写入行数上限 |
| `continuity.save_queue_size` | 128 | 已接纳、尚未写完索引的完整组 |
| `continuity.save_buffer_mib` | 4096 | 上述组引用的媒体缓冲字节，单位 MiB |
| `continuity.media_workers` | 6 | 跨组并行编码及写盘线程 |
| `continuity.max_gap_ms / target_sec` | 150 / 10 | 主帧及各路已选媒体的切段间隔与验收目标 |
| `continuity.recover_after_sec / recovery_interval_sec` | 2 / 5 | 单路不再推进的确认时间与重试间隔，前者 0 关闭自动重建 |

ROS 回调读取所需字段、更新输入时钟和缓存、检查门控及入队，不执行媒体编码或磁盘写入。标准 Image 和 PointCloud2 订阅直接使用 CDR 字节缓冲，媒体数据作为视图传给处理及写入节点；其他类型使用 ROS 类型支持。DAG 并行处理，结果按主帧入队顺序交给保存队列。ROS2 连续定位采用独立进程，其他定位写入使用独立线程；索引只按序发布已完成 JPEG、NPZ 及组元数据的组；定位单独提交。主帧队列、在途完整组数、媒体缓冲字节数和定位保存队列分别限制资源使用；反压原因分别为 `main_frame_queue_full`、`save_queue_full`、`save_buffer_full`、`pose_queue_full`。单组超过媒体硬预算时报告失败，定位队列溢出单独计数。反压排空已接纳任务及片段元数据后恢复。已接纳组不会因后续溢出被替换。

源时间明显回退时切段并清缓存，其他流回退前仍属于旧周期。小幅乱序和重复源时间计数后丢弃。时钟新鲜但落在窗口外、缓存淘汰、DAG 等待超时和写盘反压各自计数。自动恢复只在有其他输入持续推进、至少一路持续静默或源时间不再推进时请求重建订阅，资源排空时不会重建；全部媒体静默时等待源恢复，定位不参与此判断。

示例在 setup 创建 manifest 和标定快照；每段第一次写数据时创建其目录。

```text
raw_recordings/
├── manifest.json
├── calibration.json
├── recordings.jsonl
├── odom.csv
├── pose_meta.json
└── <recording_token>/
    ├── recording_meta.json
    ├── index.jsonl
    ├── .pending/<frame_token>/
    └── frames/<frame_token>/
        ├── frame.json
        ├── images/<sensor_name>.jpg
        └── lidars/<sensor_name>.npz
```

组内 `frame.json` 保存源与接收时间、ROS frame ID、实际参考 key 和偏移、相对媒体路径、图像尺寸。相机保留输入几何并编码为质量 95 的 JPEG，雷达 NPZ 保留 PointCloud2 原字节、字段和布局。共享定位 CSV 用 `timestamp_ns,x,y,z,qw,qx,qy,qz,pose_segment,receive_timestamp_ns`，`pose_meta.json` 中的 `map_from_odom` 保存共享定位局部系到地图的变换。Recording 元数据中的同名字段仅保存收尾时已知的原点；进程统计尚未回传或没有有效定位时可为 null，不等待原点即可正常关闭媒体 Recording，最终共享原点以 `pose_meta.json` 为准。媒体和组元数据写好后重命名临时目录并追加 `index.jsonl`，此时才增加 `samples_saved`。停止时停止接收，排空后写 `closed: true`。失败或超时会报告 FAILED，可能留下未关闭目录和临时文件。索引使用文件系统缓存，无断电持久性承诺。

RAW manifest 保持 `format_version: 2`。`recordings.jsonl` 仍记录原始媒体保存状态与跨度，`samples_saved` 只表示成功提交的媒体组，不表示定位已通过导出验收。共享定位按 Session 统计一次；旧的每 Recording `odom.csv` 仍可读取。无媒体时也可保存定位；正常停止关闭定位文件和元数据。导出只接收关闭且无媒体写入错误的 Recording，保留原始帧索引但允许缺号。合格 scene 按实际有效帧数、源时间跨度和定位连续性判定，详见 [工具指南](../tools/README.md#custom-nuscenes-导出)。

`session_summary.json` 的 `metrics.performance` 提供每路接收频率、DAG 和保存速率、队列当前值与峰值、JPEG 编码和写入用时、点云写入和索引提交用时、定位计数、排空耗时。`index_commit` 是组提交总耗时，并拆分为 `frame_json_write`、`frame_directory_publish` 和 `index_append`，用于区分元数据序列化、目录发布和索引追加。elapsed_sec 从指标记录器创建到生成报告，包含 setup、排空等时间；saved_per_sec 是成功组数除以此时长，不是单独的磁盘写入速率。dag_queue_wait 包括配置的主帧延迟和排队等到 DAG 开始的时间。timings 保存 count、total_sec、max_sec，跨线程用时可重叠。StorageTracker 的 `storage_lock_wait` / `storage_lock_hold` 统计状态锁等待与持有时间；`storage_stat`、`storage_rename`、`storage_scan` 和 `storage_reconcile_apply` 分别统计文件元数据查询、目录发布、全量扫描及扫描结果合并。容量状态最多每秒发布一次，但每次受跟踪文件写入完成后仍检查硬容量上限。所有 Pipeline（包括自定义 DAG）均增加 DAG 节点性能统计，不需要额外配置或 debug 模式。新增指标位于 `metrics.performance.timings`，仍使用 `count`、`total_sec`、`max_sec`（秒），均值可由 total_sec/count 计算：

| 指标 | 含义 |
| --- | --- |
| `node_queue_wait` / `node_queue_wait/<node_id>` | 节点提交至线程池后到实际开始执行的等待 |
| `node_execution` / `node_execution/<node_id>` | 节点 run 的实际墙钟耗时，包括节点内部同步等待，异常退出也统计 |
| `sync_wait` / `sync_wait/<node_id>` | 访问输入缓存的节点在缓存条件变量中等待数据的累计墙钟耗时；即时查询为 0，不含缓存扫描 |
| `ordered_commit_wait` | 连续采集的 DAG 结果等待按主帧序号提交（含获取条件锁及等待取消/代次变化）的耗时，不包括实际接纳及落盘 |
| `storage_lock_wait / storage_lock_hold` | StorageTracker 共享状态锁的等待时间与持有时间 |
| `storage_stat / storage_rename` | 单文件大小查询与暂存目录发布的墙钟耗时 |
| `storage_scan / storage_reconcile_apply` | 全量文件扫描与扫描结果合并耗时；扫描本身不持有 StorageTracker 状态锁 |
| `frame_json_write / frame_directory_publish / index_append` | `index_commit` 内的组元数据写入、目录发布及索引追加分阶段耗时 |

无斜杠的前三项汇总所有对应节点观测，带节点 ID 的键分别聚合；节点之间可并行，不能将总耗时直接视为单次 DAG 时长。sync_wait 已包含在 node_execution 中，不应重复相加；未访问缓存的节点没有 sync_wait 观测。统计使用单调时钟，按会话聚合，不保留无限增长的逐样本历史；原有 `node_timings_ms` 和 ROS 状态接口不变。

容量统计在会话准入时扫描输出根目录，并在运行期间每 30 秒校正一次。跟踪写入的文件大小通过增量更新维护；单文件 `lstat` 和暂存目录重命名在共享状态锁外执行，并用路径版本及进行中标记合并并发写入、重命名和扫描结果。全量遍历及大小汇总在锁外完成，扫描结果只覆盖扫描期间未变化的路径。后台扫描在目录项之间检查停止事件；停止时先请求取消并短暂等待，若底层文件系统调用仍未返回则脱离监控线程，不让容量扫描占满采集停止期限。该取消是协作式的，不能中断正在阻塞的单次文件系统系统调用。

以下常用分类位于 performance.counts，按事件出现时累加，未发生的键可省略：

| 指标 | 含义 |
| --- | --- |
| `recording_gate_opened / recording_gate_closed` | 门控状态转换次数；一次开启不保证创建片段，正常结束也不要求两者相等 |
| `recording_gate_wait_main_frames` | 主帧进入缓存后因准备门控未通过而未入队的次数，不含排空期间已被丢弃的所有主帧 |
| `groups_matched / save_admitted` | 按序处理的完整匹配组数和实际接纳保存组数 |
| `dag_results_discarded` | 代次已失效或取消后被丢弃的在途 DAG 结果 |
| `recordings / recordings_meeting_target` | 写入片段结束记录的数量及达标数量 |
| `recordings_below_target / recordings_incomplete` | 已关闭但未达标、以及未正常关闭的片段结束记录数量 |
| `source_gap/<topic_key> / media_gap/<topic_key>` | 接收源时间间隔超限及按序选中媒体间隔超限的计数 |
| `sync_miss/<topic_key>/<reason>` | 已记录的按序处理同步缺失细分，如 outside_window、history_evicted、stream_behind |

常规缓存淘汰是缓存窗口的回收计数，不等于源端丢帧。admission_paused 表示排空或输入恢复时丢弃接收帧，计入 drop_reasons；它不等于 samples_skipped。支持该事件的 RMW 另提供 `dds_message_lost/<topic_key>`；DDS 前发生的缺帧和发布端停发需结合发布端计数或录包判断。

ROS2 的 `performance.timings` 还按 topic 汇总 `ros_callback/<topic_key>` 和 `ros_dispatch_lock_wait/<topic_key>`，均为秒，包含 count、total_sec 和 max_sec。前者从输入回调开始转换到分发完成；主进程回调包含后者及 Session 接纳等待，独立定位进程回调只包含转换和写入队列入队，不等待媒体分发锁。后者仅计主进程会话和订阅代次检查所用分发锁的等待。ROS 类型支持在回调之前的反序列化、DDS 排队及未进入回调的消息不包含在内。自定义 DAG 额外接收的定位副本使用 `ros_callback/dag_pose/<topic_key>`、`ros_dispatch_lock_wait/dag_pose/<topic_key>` 及计数 `pose_dag_received/<topic_key>`，不重复累计文件写入流的 received_messages。

定位进程的 `pose_messages_received/<topic_key>` 计数包含无效消息，received_messages 只计转换成功的消息；`poses_written`、`pose_queue_full`、`pose_write_errors` 和队列 poses 分别反映成功写入、溢出、写入错误及队列峰值。`pose_source_interval/<topic_key>` 汇总正向源时间间隔，`pose_source_gap_gt_150ms/<topic_key>` 仅作诊断计数，不是采集门控；最终连续性仍使用 export 阈值。`pose_process_errors` 计数进程或写入失败。运行期统计约每秒更新一次，正常停止合并最终快照；强制终止可能只有最近一次统计，pose_meta.json 标记错误。接收数等于写入数不能证明上游每条消息均被接收。

#### SA9 部署和验证

1. 用系统 Python 3.10 的 venv 安装，加载 Humble 及车辆消息工作空间，再执行 `data_collect_dag init data_collect_config --car-id SA9`。根据 `ros2 topic list -t`、`ros2 topic info -v TOPIC`、`ros2 interface show TYPE` 核对模板的实车相机接线、雷达和消息 QoS、车速字段及单位。核对定位和雷达所用时钟基准、点时间单位、坐标系、标定 topic 与相机方向；尤其检查 `image4` 至 `image7` 的物理位置。
2. 将 `output.root_dir` 设到实际采集盘，按可用磁盘调整容量参数。ROS QoS 以发布端为准，使用 `inspect --config CONFIG --pipeline x2` 校验配置；测试时用真实录包或 [全尺寸模拟数据源](../tools/README.md#模拟数据源) 运行独立 DDS 域。
3. 运行 `x2`，用 [Jetson 性能监测](../tools/README.md#jetson-性能监测) 同时记录 CPU、内存与磁盘。先确认全部必需输入正常，再持续采集数分钟并测试暂停、恢复和停止。正常连续输入且资源充足时预期一个持续增长的 Recording；仅写入吞吐不足时观察反压、排空、恢复接纳的周期。对照每段 `closed`、`meets_target`、`duration_sec` 和 `end_reason`，检查 `index.jsonl` 的首末跨度、每路相邻媒体时间、观测不复用、十路文件和 CSV 覆盖。分别计算全部成功提交组、达标片段内提交组占测试窗口实际输入主帧数的比例；停止时尾段不足目标仍保留诊断。
   需要排查定位断层或同步偏差时，使用 [ROS 时间诊断与录包](ros_tools.md#退出码与-sa9-排查)，分别观察空载及实际采集负载。
4. 以实测单组媒体字节、磁盘余量和 Jetson 可用内存选取保存预算。以首末源时间差为准，稳定 10 Hz 下从空队列开始、完全没有组提交进展时，要达到 10 秒至少需容纳 101 组，还须满足字节和定位队列预算。按四张 1920×1080、一张 1920×1536 的 BGR8 及约 4.8 MB 点云举例，101 组约 3.6 GiB；实车输入编码不同，实际组字节不能用解码后 BGR8 大小直接代替。为 DDS、同步缓存、编码、系统和同机任务另留余量。先用队列峰值、同步失败和编码／写入计时定位瓶颈，再改 DDS 深度、DAG／媒体线程或磁盘，保持同步和连续阈值。
5. 停止并确认状态收尾，运行 [离线导出的 dry-run](../tools/README.md#custom-nuscenes-导出) 验证逐点时间与定位覆盖，通过后再导出并查看标定投影。

## 5. 资源与打包

ROS2 安装、自定义消息包、传感器 topic、标定源文件和模型权重由运行环境提供。节点类型使用源码中的固定注册表。

构建后端在 wheel 中生成 `data_collect_dag/_demo.zip`，收录 demo YAML 和 `calibration/` 下的 JSON；源码包通过 `MANIFEST.in` 收录同一组模板。模型权重、ROS bag 和采集输出不打包。`init` 会创建 `models/` 目录并将配置中的模型路径改为其中的绝对路径，但不会提供模型权重；自定义 YOLO DAG 需自行提供兼容模型。`init` 从可编辑 checkout 或安装包资源导出模板；安装及升级不修改已导出的配置。

采集相关的 ROS 工具、RAW Session 统计和 Custom nuScenes 导出随 Python 包安装。仓库 `tools/` 下的其他工具通过源码 checkout 使用。通用点云 `cloud view` 把本地 Plotly JavaScript 嵌入 HTML；Custom nuScenes 查看器使用浏览器原生 Canvas 和 gzip 解压，不依赖 Plotly。压缩 PCD 与 YOLO 分别按需加载 Open3D 和 Ultralytics，不增加基础安装的推理依赖。Xtreme1 投影工具支持 pinhole/equidistant；Custom nuScenes 查看器支持 pinhole、rational、fisheye 及旧格式的 opencv_ 前缀名称，跳过无效观测和明确无效的相机对齐投影。

模板读取和导出实现在 `config_templates.py`。Python 接口为 `export_config_templates(destination: Path, force: bool = False, car_id: Optional[str] = None, ros_version: Optional[int] = None, localization: Optional[Path] = None) -> Path`，返回展开用户目录并解析后的目标路径。车辆选择、ROS 版本选择、定位文件更新雷达外参和覆盖范围见 [配置初始化与检查](../README.md#配置初始化与检查)。车型选择只适配检查用 `init` pipeline 的主雷达 key，采集 DAG 及两种主雷达 topic 保持不变；相机标定允许为空，省略 `localization` 时按原内容导出内置标定。

导出前检查车辆、定位文件、配置和目标路径，检查失败不创建目标目录或覆盖文件。检查通过后创建目录，逐个模板文件以原子替换方式写入；写入途中失败不回滚此前已写入的文件。未知车型错误列出当前安装资源支持的车型、模板版本及更新提示。CLI 初始化成功后使用实际导出的配置显示路径、车辆和 pipeline 名称。


## ROS1 与 ROS2 运行选择

同一安装包支持 Noetic/Python 3.8 和 Humble/Python 3.10。配置可填写 `ros.version: 1` 或 `2`；省略时按所有 topic 的消息类型格式推断，不允许混用格式。静态检查不读取 ROS 环境或导入 ROS；应用启动在加载 ROS 资源和创建采集输出前检查配置、ROS_VERSION、ROS_DISTRO 与解释器是否匹配；实例锁仍在构造运行时前获取。无效组合在创建输出前失败。

ROS1 topic 使用 `package/Type`，支持 `subscriber_queue_size`（默认 50）和 `subscriber_buff_size_bytes`（默认 16777216）；ROS2 topic 使用 `package/msg/Type` 和原有 QoS。两种传输配置不互相转换。ROS1 ICCPStatus 省略速度字段时使用 `Current_Speed`、m/s；新导出模板显式填写速度字段。两种时间戳都转为整数纳秒；后续同步、处理、RAW 格式版本 2、统计及导出使用同一实现。连续采集配置须使用普通 DAG、record_group 和可选 recording_gate。

ROS1 后端使用 rospy，ROS2 后端使用 rclpy；仅启动选中的中间件。ROS1 实例锁保持完整节点名身份，ROS2 保持 DDS 域和完整节点名身份。ROS1 锁和旧 Noetic 程序兼容。ROS2 的 DDS QoS 和丢包事件不作为 ROS1 指标展示。
