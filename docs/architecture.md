# 运行架构与配置参考

本文对应当前 `src/data_collect_dag/` 实现。安装和 CLI 示例见 [README](../README.md)；ROS 控制消息格式见 [外部接口](ros_external_system_architecture.md)。

仓库通用工具由 `python tools/toolkit.py` 调用，实现位于 `tools/lib/`；Custom nuScenes 导出和查看器使用 `tools/nuscenes/` 下的独立脚本入口。它们离线读写文件，不通过采集程序的控制队列执行。命令参数和输出约定见 [工具指南](../tools/README.md)。

## 1. 运行路径

```text
启动 CLI run launch --config
    -> InstanceGuard: 获取完整 ROS 节点名对应的本机锁
    -> AppRuntime: 加载配置、标定并绑定控制队列
    -> RosAdapter: 初始化 ROS，订阅 topic，发布状态
    -> 控制队列 -> SessionManager: 管理一个活动 session
    -> SessionRuntime: 容量检查、创建会话目录、topic 预检查、节点初始化
    -> 主帧队列 -> DagExecutor -> 处理节点 -> 会话文件

控制 CLI run start/pause/resume/stop 或根级 shutdown
    -> 匿名 CLI 节点 -> control_topic -> 采集程序的控制队列
查询 CLI status
    -> 匿名 CLI 节点 <- status_topic <- StatusSnapshot
离线 CLI init / inspect / clean
    -> 导出模板 / 静态配置检查 / 清理会话目录 -> 退出
```

### 实例与进程

`cli.py::build_parser` 使用嵌套 argparse 子解析器，分别保存根命令 `command` 和 `run` 组动作 `run_command`，每个叶子命令绑定处理函数；`app.py::build_parser` 继续导出同一解析器。

`run launch` 创建采集系统进程，要求 `--config`，省略 `--pipeline` 时使用 `init`；`run start NAME` 仅控制已有进程中的 pipeline，无目标实例时返回失败。单独执行 `run` 显示该命令组帮助，返回 0。`run pause`、`run resume` 和 `run stop` 控制当前 pipeline，`status` 和 `shutdown` 保留在根级。参数须放在叶子命令之后；`--config`、`--pipeline`、`--background` 属于 `run launch`。

启动时 CLI 先读取 `ros.node_name`：相对名称使用 `ROS_NAMESPACE`，绝对名称指定完整命名空间；未设置 `ROS_NAMESPACE` 时默认完整名称为 `/data_collect_dag`。初始化 ROS、加载标定和构造运行时之前，以完整名的 SHA256 获取非阻塞独占 `fcntl.flock`，锁路径为 `/tmp/data_collect_dag-<SHA256>.lock`。配置路径、输出路径及用户目录不影响锁的身份。

锁在 `IDLE`、`RUNNING` 和 `PAUSED` 时都被持有。重复启动返回非零并报告 `ROS node <完整名称> is already running.`。不同完整节点名可以并存；分别控制时须配置不同的 control/status topic。本机锁在进程退出后释放；保留锁文件以维持后续启动使用同一 inode。互斥范围为本机。

`run launch --background` 由父进程先获取锁，再用当前 Python 和 `Popen(pass_fds=...)` 执行 `python -m data_collect_dag run launch ... --instance-lock-fd FD` 创建独立进程。隐藏参数 `--instance-lock-fd` 属于 `launch`，与 `--background` 互斥。子进程继承锁，父进程仅关闭自己的描述符。PID 表示子进程已经创建；后续配置、标定和 ROS 初始化的结果通过日志诊断。子进程继承环境及工作目录，stdout/stderr 追加到 `<output.root_dir>/background.log`。

### 控制与会话

`AppRuntime.run()` 启动 ROS adapter 和控制线程，然后提交一次 `start`，默认 pipeline 为 `init`。ROS 回调将命令放入队列，控制线程串行执行 session 操作。`start` 先验证名称，再停止活动 session 并构造新 session；名称不存在时保留活动 session、暂停状态及计数，并写入 `last_error`。名称有效但新 session 初始化失败时，原 session 已停止，工具进入 `IDLE` 并报告错误。

`pause` 停止接收新帧及启动新样本；`resume` 恢复，活动时长不累计暂停时间。`stop` 结束 session，程序继续接受控制。`shutdown`、SIGINT 和 SIGTERM 通过控制队列收尾并退出整个程序。停止过程请求取消，等待工作线程和已提交的 DAG 任务，并写入会话索引及摘要。

退出请求入队时同时设置 topic 预检查取消标记；预检查每至多 100 ms 检查一次，因此缺少 topic 时也无需等待 `time_delay_ms` 到期。外部 ROS 关闭走同一路径。启动等待被取消后，控制线程先释放已创建的 session 资源，在会话目录写入 `STOPPED` 摘要，`end_reason` 使用退出原因（如 `signal_2`），不写 `saved_samples.json`，随后处理退出命令。取消本身不设置 `last_error`；清理或摘要写入失败仍报告 `FAILED`。该取消机制不强行中断已提交的磁盘写入或节点初始化。

`RosAdapter` 在 ROS 初始化前注册 `rospy.on_shutdown()`，将外部 ROS 关闭通知转入同一控制队列，主循环也检查 ROS 关闭状态。`rosnode kill` 或其他主机向同一 Master 注册同名节点触发关闭后，程序停止活动 session（`end_reason: ros_shutdown`）并退出释放本机锁。关闭回调不等待 session 清理；启动期间收到关闭请求会跳过初始 pipeline，重复请求不会重复收尾。Master 失联检测及自动重连不在此流程内。

命令使用标准库 `queue.Queue` 传递，控制线程串行执行。会话目录创建后的 setup 失败与正常停止共用资源释放及摘要构造方法：请求取消、停止存储监控、解绑 session、限时等待工作线程及持续时间监控线程、逆序节点 teardown，最后等待节点线程池退出。单步清理失败继续执行后续步骤并聚合错误。目录创建前的容量检查失败直接报告 `IDLE` / `FAILED`，不创建该会话目录；目录创建失败也不会写摘要。目录创建后的 setup 失败尝试写入原因为 `setup_failed` 的失败摘要，不写 `saved_samples.json`；正常停止尝试写入样本索引和摘要，清理失败时记录 `FAILED` 及对应原因。文件写入失败通过日志和 `last_error` 报告，不能保证索引或摘要存在。

状态中的 `tool_state` 表示当前工具状态，`recent_session_status` 保留最近结束的 session 结果，后续成功启动不会清空它；两者分别为 `RUNNING` 和 `STOPPED` 是有效组合。当前 session 标识在 `IDLE` 时清空，计数保留至下一次成功启动。

控制客户端按需导入 `ros_control_client.py`，使用匿名 ROS 节点，发送控制 JSON 或读取一次状态；它不创建采集运行时。Topic 覆盖、超时和消息格式见 [ROS 控制接口](ros_external_system_architecture.md)。导出和清理命令见 [README](../README.md)。

### 离线配置检查

`inspect --config CFG [--pipeline NAME]` 复用 `load_app_config`，先校验整个文件再生成摘要。输出包含程序版本、配置及输出路径、存储限制、标定路径、配置中的 ROS 节点名和控制/状态 topic、topic 数量及 pipeline 描述和主数据源；指定 pipeline 时增加预检查、ROS 接收队列/读缓冲、停止条件、节点和边；raw pipeline 还显示存储名称、车速门槛、完整组队列、输入恢复设置及逐路同步参考和窗口。省略的接口显示为未配置。

静态检查包括结构、引用、节点类型、起止节点、环路、可达性和已实现的节点参数约束。它不导入节点实现、不获取实例锁、不连接 ROS、不读取标定或模型、不创建目录或会话；成功时明确说明 topic 在线情况、消息包、标定/模型加载及 CUDA 未检查。配置错误或未知 pipeline 返回非零；其他 pipeline 的错误也不会被跳过。初始化与查看实现分别位于 `config_templates.py` 和 `config_summary.py`。

静态通过不等于所有节点已具备运行条件。例如，保存节点的相机绑定及标定是否齐全、点云节点的外参是否存在，要到 session 的节点 `setup()` 阶段检查。静态解析允许省略 `calibration.path`，但启动 `AppRuntime` 时必须提供并成功加载该文件。

### 数据执行

`RosAdapter` 订阅所有配置的 `ros.topics`。活动 session 绑定后，帧进入 `SessionInputCache`；暂停及停止状态不接收新帧。`main_source` 消息触发主帧事件，按配置延时处理。队列满时尝试丢弃最旧事件；`sample_workers` 消费主帧，`node_workers` 执行 DAG 节点。

缓存的 `max_age_sec` 以接收时间计算，仅在该 topic 收到新帧时清理旧缓存；查询本身不按接收时间淘汰帧。时间同步、车速筛选和运动补偿使用消息源时间戳，因此相关传感器需要一致的时间基准。

`DagExecutor` 只在前驱全部返回 `OK` 后提交后继。非 `OK` 结果停止该样本后续调度并请求取消；已提交任务等待返回。节点异常转为 `FAIL_SAMPLE`。数据、元信息和节点计时通过 `SampleContext` 传递。

## 2. YAML 配置

核心字段和解析行为定义于 `config.py::load_app_config`。

| 字段 | 行为 |
| --- | --- |
| `output.root_dir` | 会话输出目录，默认 `output` |
| `output.disk_storage_limit_GB` | root_dir 内普通文件总大小上限；达到上限拒绝启动，运行中达到上限则停止新样本 |
| `output.disk_storage_need_GB` | 每次新任务开始时要求所在文件系统的最小空闲空间；暂停恢复不复查 |
| `calibration.path` | 启动运行时必须存在的标定 JSON 文件路径 |
| `ros.node_name` | ROS 节点名，默认 `data_collect_dag`；相对名使用 `ROS_NAMESPACE`，绝对名指定完整命名空间；本机按完整名互斥 |
| `ros.control` | 可选 `control_topic`、`status_topic`、`start_service`、`stop_service`、`status_service`；省略的接口不注册 |
| `ros.topics.<key>` | 非空 topic 集合；每项定义 `topic`、`msg_type`、`role`；`sensor_name` 默认使用 key |
| `ros.topics.<key>.subscriber_queue_size` | 正整数，默认 50；ROS 接收消息队列容量，与媒体组写盘队列独立 |
| `ros.topics.<key>.subscriber_buff_size_bytes` | 正整数，默认 16777216（16 MiB）；ROS 接收读缓冲字节数 |
| `cache.defaults_by_role` / `cache.topic_overrides` | 按 role 定义每个 topic 的 `max_frames`、`max_age_sec`，再按 topic 覆盖 |
| `runtime` | 线程、队列、延时、超时配置 |
| `pipelines.<name>` | `main_source`、`nodes`、`edges`，以及可选 `description`、前置检查和结束条件 |

运行时默认值：

| `runtime` 参数 | 默认值 |
| --- | ---: |
| `debug` | `false` |
| `sample_workers` | `1` |
| `node_workers` | `4` |
| `main_frame_queue_size` | `20` |
| `main_frame_delay_ms` | `0` |
| `stop_timeout_sec` | `5.0` |

`sample_workers`、`node_workers`、`main_frame_queue_size` 必须大于等于 1，`stop_timeout_sec` 必须大于 0。此超时用于工作线程的部分等待；节点线程池退出仍会等待已提交任务，因此不是整个程序退出的总时限。

`demo/cfg.yaml` 使用 `debug: true`、`sample_workers: 1`、`node_workers: 2`、队列大小 `2`、主帧延时 `20` 毫秒和停止等待 `1.0` 秒。

两个容量参数使用十进制 GB（1,000,000,000 字节），接受有限的非负数；省略、`null` 或 `0` 关闭对应检查。比较使用未舍入的容量：目录大小大于等于 limit 拒绝启动，空闲空间小于 need 拒绝启动。检查在创建会话目录之前执行；root_dir 不存在时视为零大小，在最近存在的父目录查询空闲空间。

启用 limit 后，启动时扫描 root_dir，统计所有普通文件的逻辑大小（包括其他文件、诊断和日志），不跟随符号链接。写入增量与每帧检查使用容量缓存；会话 `debug.log` 和根目录 `background.log` 每秒更新，后台每 30 秒扫描校准外部改动。超限或容量查询失败后停止接收新帧及启动排队样本，等待在途样本结束，再经控制队列结束会话。允许在途数据及收尾文件造成少量超额；此限制不是磁盘配额。status 查询和 ROS 回调不扫描目录。

`clean --config CONFIG --keep-days N` 仅加载输出配置并清理后退出，不启动运行时；不提供配置会明确报错，不自动选择清理目录。只删除 root_dir 的直接普通会话子目录，完整格式为 `YYYYMMDD_HHMMSS_八位小写十六进制后缀`，按目录名中的有效本地日期判断。N=0 删除全部会话目录；N>0 删除早于今天减去 N−1 天的目录，未来日期保留。其他目录、文件及符号链接保留；root_dir 不存在时成功退出，删除失败返回非零。清理命令不接受 `--pipeline`。清理应在采集停止时执行。

最小配置示例：先准备标定文件、运行 ROS master，并发布相应 topic；通过 `run launch --config CONFIG --pipeline example` 启动。此 DAG 仅接收样本，不保存传感器文件。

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
      msg_type: sensor_msgs/Image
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
- 可选 `topics` 必须与正整数 `time_delay_ms` **同时提供**。每次启动 session 时，系统在该时间窗口内等待所有列出的 topic 各收到至少一条新消息；超时则本次启动失败。省略这对字段时不做 topic 前置检查。
- `stop_conditions.max_duration_sec` 和 `max_saved_samples` 都可省略；达到条件后结束当前 session，状态为 `COMPLETED`。持续时间不累计暂停时间。
- 缓存必须为每个 topic 提供 `max_frames` 与 `max_age_sec`，由 `defaults_by_role` 与 `topic_overrides` 合并；同名 override 覆盖对应默认字段。
- 可选 `raw_recording` 启用完整组采集路径，`nodes` 只保留 start/end 占位，不执行逐样本 DAG。`cameras`、`lidars` 必须非空、无重复且具有对应 role；`main_source` 可为其中的相机或雷达。`pose_source` 接受 localization/odometry，`speed_source` 指定 topic 时要求 vehicle_status，显式 `null` 关闭车速门控；该字段仍须提供。必填 `sync.reference_key` 必须与 `main_source` 相同，`sync.rules` 显式覆盖所有其他媒体 key。所选媒体使用 `sensor_name` 命名，省略时使用 topic key；名称必须是非空单层目录名，同类不能重复。旧 `raw_recording.channels` 字段被忽略。完整参数、窗口方向和输出格式见 [连续原始采集](#连续原始采集)。

### Demo pipeline

`demo/cfg.yaml` 的实际处理和输出如下。所有预检查窗口均为 600000 ms（10 分钟）；五个保存 pipeline 都以 1 FPS 为目标，先执行车速筛选。保存的图像均编码为 JPEG，原图指未去畸变的图像。

| Pipeline | 图像 | 点云 | 保存数据集 | 预检查 topic 数 | 活动时长上限 |
| --- | --- | --- | --- | ---: | ---: |
| `init` | 仅同步 | 仅同步 | 不保存 | 15 | 2 秒 |
| `fps` | 五路去畸变 | 运动补偿至 `base` 后合并 | `collect_demo` | 15 | 6,000 秒 |
| `fps_undist` | 五路原图，附源畸变参数 | 运动补偿至 `base` 后合并 | `collect_demo` | 15 | 6,000 秒 |
| `fps_undist_nomotion` | 五路原图，附源畸变参数 | 静态转换至 `base` 后合并 | `collect_demo` | 11 | 6,000 秒 |
| `fps_with_yolo` | 原图经 YOLO 筛选后，五路去畸变 | 运动补偿至 `base` 后合并 | `collect_demo` | 15 | 6,000 秒 |
| `compare_motion` | 五路去畸变 | 分别运动补偿与静态转换，各自合并 | `collect_demo`、`collect_demo_no_motion` | 15 | 6,000 秒 |

`fps_with_yolo` 对同步后的 `front_camera` 执行推理，需要 YOLO extra 和本地模型 `demo/models/yolo26m.pt`；其余 pipeline 不使用推理包。会话完成后程序保持可控制状态，不自动退出。

`fps_undist_nomotion` 保存五路原始图像，以五个 `pointcloud_transform` 节点将雷达点云按静态外参转换到 `base` 后合并，写入 `collect_demo`；不执行图像去畸变或自车运动补偿。它保留 `fps_undist` 的同步、相机顺序和保存参数，预检查包含五路相机、五路雷达与 `/iccp_status`，共 11 路，窗口为 600000 ms（10 分钟）。定位、IMU、里程计及 NMEA 无需发布消息，但全局 `ros.topics` 引用的消息类型仍需可解析，包括 `vcu_msgs/ICCPStatus`。`demo/cfg.yaml` 中所有 pipeline 均预检查车速 topic；`init` 不按速度过滤，因此停车时仍执行同步。运行中的程序不热加载配置；修改后须重新启动程序，使用导出配置时须单独更新或重新导出该 YAML。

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

`fps_guard` 根据主帧时间戳、同一 `gate_id` 的最近标记和正数 `max_fps` 决定是否通过；`fps_marker` 更新时间戳。demo 将 marker 接在保存节点之后。实现位于 `nodes/common.py`。

`time_sync` 通过 `inputs.reference_frame` 指定参考帧、`config.source` 指定 topic key，匹配结果写入 `outputs.matched_frame`。`multi_time_sync` 使用同一参考帧逐路匹配 `config.sources`，输出键由 `outputs.<source>` 指定，省略时使用 source 本身。两者默认 `strategy: nearest`、`max_time_diff_ms: 50`、`wait_timeout_ms: 0`、`required: false`。`nearest` 可等待缓存中的匹配帧；多路同步共用一个等待截止时间，不为每路重新计时。`latest_before` 只查询不晚于参考时间且年龄在限额内的最近缓存帧，不等待新消息。必选数据缺失时跳过样本，非必选数据缺失时继续并记录 warning，不写对应输出。

`pointcloud_motion_compensation` 需要点级时间戳、参考帧，以及覆盖点云时间范围和参考时刻的至少两帧定位数据；`pose_wait_timeout_ms` 默认 `0`，可配置等待覆盖，`localization_margin_ms` 默认 `200`，用于扩大定位查询范围。`required` 默认 `true`，缺少时间戳或定位覆盖时跳过样本；设为 `false` 时可返回 warning 并继续，但不会生成补偿后的输出。`use_base_frame` 默认 `false`；demo 显式设为 `true`，供保存节点使用。`pointcloud_transform` 只使用 `sensor_topic` 对应的静态外参转换到 `base`，不需要点级时间戳或定位数据。

`speed_gate` 要求 `inputs.reference_frame` 指向参考帧，`config.source` 引用 `role: vehicle_status` 的 topic。该 role 从 `vcu_msgs/ICCPStatus` 的 `Current_Speed` 提取 m/s 速度，使用正数 `header.stamp` 作为源时间戳，并保留原始消息。demo 的车速缓存保留 100 帧、2 秒。节点按源时间戳选取不晚于参考帧的最近状态，忽略到达顺序，不额外等待消息；两者必须使用同一时间基准。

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

`min_abs_speed_mps` 默认为 `0.01`，必须为非负、有限且不超出 float32 范围的数值；阈值以 float32 精度比较，绝对速度小于阈值时返回 `SKIP_SAMPLE`，等于阈值时通过。`max_age_ms` 默认为 `500`，必须为正的有限数值，年龄恰好达到上限仍有效。速度状态缺失、过期或只有未来消息时，跳过原因是 `<node_id>_speed_not_matched`；最近状态的速度为 `NaN/Inf` 时为 `<node_id>_invalid_speed`，不会回退使用较旧的有效速度；低速时为 `<node_id>_below_min_speed`。原因进入现有 `skip_reasons`，debug 日志包含速度、阈值、源时间戳和年龄。有效车速恢复后自动继续。五个采集 pipeline 将节点串在 `start` 与 `fps_guard` 之间；跳过的帧不会进入后续同步、推理、保存，也不会更新保存 FPS 标记。自定义配置通过显式添加节点启用过滤。

`xtreme1_structured_save.config.include_distortion_params` 是布尔值，默认 `false`；`fps_undist` 和 `fps_undist_nomotion` 设置为 `true`，在每个相机 JSON 的 `items[i]` 中增加与 `camera_internal` 同级的 `dist_model` 和 `dist_coeffs`。数值取自对应源标定，系数不随分辨率缩放；内参根据保存分辨率缩放。节点初始化时验证畸变参数；启用该模式但存在对应相机的去畸变元数据时拒绝保存该样本，避免参数与图像不匹配。`include_distortion_params: false` 时不写入这些字段。

`yolo_gate` 的 `config` 必须包含 `model_path`、`class_names`、`confidence_thresholds`、`min_area_ratios`、`predict_conf`，同时将图像输入映射为 `inputs.image`。三个列表非空、长度一致并按下标对齐，类别名不可重复，阈值为 0 到 1 的有限数值；`predict_conf` 不得大于最小的类别阈值；`failure_policy` 只接受 `skip_sample`。`device: cpu` 为默认设置；`gpu`、`cuda` 映射到设备 `0`，`gpu:N` 映射到 `N`；`device: auto` 对非 `.engine` 模型优先检查 CUDA；仅在自动选择了 CUDA 且推理失败时，才改用 CPU 重试当前及后续样本。明确指定 CUDA 且不可用则初始化失败；TensorRT `.engine` 不支持自动切换到 CPU。

`ultralytics` 和 `torch` 在 YOLO 初始化的相应路径中导入；非 YOLO pipeline 使用基础依赖。ONNX 模型也由 `yolo_gate` 通过 Ultralytics 加载。

## 4. 数据与文件

`ros_messages.py` 将 ROS 消息包装为图像、点云、定位、IMU、里程计、车辆状态或文本 frame。图像解码和点云解析可以在处理节点使用数据时延后进行。

`Image` 解码支持 `bgr8`、`rgb8`、`bgra8`、`rgba8`、`mono8` 和 `bayer_rggb8`；`PointCloud2` 要求 `x/y/z` 字段，`intensity` 和点级 `timestamp` 可选。点级时间戳仅识别秒或纳秒量级；缺少有效点级时间戳时，默认 `required: true` 的运动补偿节点会跳过样本。

标定 JSON 通过 `app.py::load_calibration` 读取，使用顶层 `images` 和 `pointclouds`；点云变换只选取包含 `sensor2base` 的条目。

采集运行时目前只接受相机标定 `dist_model: equidistant`，要求 `dist_coeffs` 含四个有限数值，顺序为 OpenCV fisheye 的 `[k1, k2, k3, k4]`。加载标定时会校验 `images` 中的每一项，即使选中的 pipeline 不去畸变也要通过此校验。`image_undistort` 使用 OpenCV fisheye 映射；输入与标定宽高比一致时缩放内参，宽高比不一致时跳过该样本。`write_debug_artifacts: true` 将诊断图像和参数写入会话的 `diagnostics/undistort/` 目录，默认值为 `false`。图像处理经 `opencv_compat.py` 按需导入 `cv2`，可复用系统 OpenCV；安装方式见 [README](../README.md#requirements)。

车型标定位于 `demo/calibration/<car-id>/cali.json`，仓库 YAML 默认指向 SA4。`python tools/toolkit.py calibration convert VEHICLE_DIR -o OUTPUT` 读取外部车型目录并生成标定 JSON，自动创建输出父目录；省略 `-o` 时写入输入车型目录内的 `cali.json`。原有 `tools/cali_parser.py` 入口仍可使用，二者委托相同实现。

`bash tools/batch_cali_parser.sh [OPTIONS] [CAR_ID ...]` 批量调用同一转换入口，将结果写入 `<output-root>/<小写 car-id>/cali.json`。其默认车辆列表是待转换目标，不代表这些车辆全部已有随包标定；`init` 可导出的车型以实际模板资源为准。输入来源、覆盖行为和预演参数见 [批量标定转换](../tools/README.md#batch-calibration-conversion)。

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

多个保存节点共用一个 `save_result`，后成功写入的节点覆盖之前的元数据，因此 `compare_motion` 的单条 `xtreme1_paths` 只对应其中一套数据集；并行执行时不能依赖它固定指向哪一套。`session_summary.json` 的 `save_outputs` 汇总各成功保存节点记录的相机 JSON 和 PCD 路径，不包含 JPEG 路径。需要读取两套数据时，应分别遍历两套数据集目录。

`session_summary.json` 记录 session id、pipeline、开始/结束时间、`STOPPED` / `COMPLETED` / `FAILED` 状态、原因、计数、输出路径和错误。setup 失败与正常停止的文件差异见 [控制与会话](#控制与会话)。指标和 ROS 状态字段见 [外部接口](ros_external_system_architecture.md)。

### 连续原始采集

`demo/custom_nuscenes.yaml` 预检查五相机、五雷达、定位和车速，共 12 个 topic；不加载推理依赖。静态 `inspect` 校验同步参考图和参数，不加载标定；应用启动加载并校验标定。session setup 创建 `raw_recordings/manifest.json`（`format_version: 2`）、`calibration.json` 和后台线程。manifest 保存同步规则及每路媒体的 ROS `topic` / `sensor_name` 快照；只有完整组准备保存时才创建 recording 目录。

主参考由 `main_source` 和相同的 `raw_recording.sync.reference_key` 显式指定，既可为相机也可为雷达。其他媒体各有一条规则；`reference_key` 指向本组另一条实际观测，全部规则必须无环并连接到主参考。key 均为 `ros.topics` 内部 key，存储名称及列表顺序不决定参考关系。示例同步链是主相机 → 顶部雷达 → 四角雷达，同时其他相机直接参考主相机；完整规则见 demo。

```yaml
raw_recording:
  min_abs_speed_mps: 0.0
  speed_max_age_ms: 500
  max_fps: null
  queue_size: 32
  overflow_policy: pause_until_empty
  input_recovery:
    enabled: true
    confirm_ms: 500
    retry_interval_ms: 2000
  sync:
    reference_key: front_ext_camera
    wait_timeout_ms: 400
    max_main_gap_ms: 150
    rules:
      front_camera:
        reference_key: front_ext_camera
        min_offset_ms: -30
        max_offset_ms: 10
      # 其他相机和雷达也必须逐路显式配置，参见 demo/custom_nuscenes.yaml。
```

偏移定义为 `(消息源时间 - 参考消息源时间) / 1e6`，单位 ms；合法范围为闭区间 `[min_offset_ms, max_offset_ms]`。负值表示更早，正值表示更晚，例如 `[-30, 10]` 允许早 30ms 或晚 10ms；`[-50, 0]` 只允许参考时刻及以前，`[0, 30]` 只允许参考时刻及以后，`[0, 0]` 要求精确相同。两端必须为有限数，最小值不能大于最大值。多级参考的偏移可以累加：顶雷达相对主参考 ±50ms、角雷达相对顶雷达 ±20ms，可使角雷达相对主参考达到 ±70ms。

组帧线程按参考拓扑检查一致的缓存快照，每路选择当前合法候选中绝对偏移最小者；等距选较早源时间，再以接收时间决定同源时间的候选。消息到达后重算未完成组；齐全即冻结，不额外等待可能更近的未来消息，也不做组合回溯。全组共享从主参考进入候选队列开始的单调时钟等待期限（含候选排队时间），默认 `wait_timeout_ms: 400`，不是每路各等待 400ms。停止时只匹配现有缓存，不再等待新数据。

`speed_source: null` 显式关闭车速门控，不等待车速消息，不检查速度门槛或车速新鲜度；`min_abs_speed_mps` 此时不生效。指定 vehicle_status 来源时保留原行为，包括阈值为 0 仍需有效状态。关闭门控后媒体同步、源时钟周期跟踪、写入队列和定位记录继续工作；输入恢复不再使用车速流参与周期和双控制流判定，`speed_max_age_ms` 仍作为输入新鲜度判断的时间参数。manifest 保留这个 null 设置，交付格式不变。

[回放测试配置](../demo/custom_nuscenes_test.yaml) 只声明五相机、五雷达和 `/localization`，关闭车速门控，预检查窗口为 5000 ms，输出到 `~/DATA_COLLECT_TEST`；其相机映射、同步窗口、标定及存储限制沿用正式 custom 配置。使用时需提供 ROS Noetic 和 `igv_msgs/location` 消息定义，不读取 bag 文件或修改 ROS 消息环境。

`max_fps` 默认 `null`，跟随输入频率；正有限值限制选中的媒体组频率，限频只依据主参考源时间和上一已接纳组的时间间隔。`min_abs_speed_mps` 默认 0.01，要求非负有限且可用 float32 表示；相等时通过。示例选择 0，停车也可采集。车速选择主参考源时间之前最近的消息，所选状态与主参考的源时间差须在 `speed_max_age_ms`（默认 500，正有限数）内，同时主参考到达前后该时限内须收到车速流消息；所选历史状态的接收时间不单独限制，以支持延迟相机和慢速回放；缺失状态允许等到组帧期限，低速/非有限速度直接跳过。媒体与车速须使用同一源时钟。

主参考时间缺口超过 `max_main_gap_ms`（默认 150，正有限数，适用于本例 10Hz）时切段；这是限频前的间隔，主动降采样不触发切段。同周期重复主时间跳过。每路输入分别记录源时钟周期：最先回退的一路推进全局周期、清空缓存并切段，其他路随后回退时加入该周期，不再次清空已收到的新周期车速/定位。旧周期消息不参与组帧或定位写入，计入 `drop_reasons.raw_old_epoch`；重建订阅的路从当前周期开始重新跟踪。循环回放的相同源时间仍生成新的 UUID，可继续增加数据。同步超时、车速无效、手动 pause、停止也形成边界。新完整组才开启新段，不产生正常关闭的空 recording。元数据记录 `end_reason`、`end_timestamp_ns`，日志包含缺失 key、源时间和同步规则。输入假定单路源时间单调，定位轨迹的空间跳变未做自动识别。

ROS 回调只维护有界缓存和主参考候选，不做编码或阻塞等待。`runtime.main_frame_queue_size` 限制候选数量（示例 32），媒体缓存仍受配置的 `max_frames/max_age_sec` 约束。`raw_recording.queue_size` 默认 **32 个完整组，含正在写入的组**，必须为正整数；不再以单条消息/媒体任务计数。写盘协调线程按组提交，`runtime.node_workers` 个媒体线程处理一组内的图像和雷达（示例 4），不跨组堆积线程池任务。

ROS 接收参数在每路 `ros.topics.<key>` 配置，适用于所有 pipeline；省略时保留 50 条消息、16 MiB 读缓冲的默认值。custom 示例的全部相机/雷达选择 `subscriber_queue_size: 1`、`subscriber_buff_size_bytes: 67108864`（64 MiB）；定位/车速保留默认值。读缓冲应容纳单条大消息。消息队列只能裁减已读入的完整消息，不能单独消除 TCP 已积压的数据。

`input_recovery.enabled` 默认 true（布尔值），`confirm_ms` 默认 500、`retry_interval_ms` 默认 2000，后两者为正有限毫秒数。开启后，若新鲜输入缓存的最早源时间已超过候选允许的最晚时间，或车速历史已整体越过主参考，立即跳过这个不可能匹配的候选，计入 `skip_reasons.raw_input_expired` 并以 `input_expired` 切段。判定使用保留历史而不是仅比较最新帧，正常乱序到达仍可等待共享组帧期限。

独立监测线程检查最新输入头和各级参考的累计窗口，只有输入仍在新鲜接收、源时间证明存在滞后，而且持续达到 `confirm_ms` 且同期无新完整组接纳时，才以 `input_lag` 结束片段并停止接纳。低速过滤或写队列排空期间跳过积压监测；主动限频产生的正常间隔本身不构成源时间滞后的证据。全部已接纳组及定位写完后，内部命令通过原有应用命令队列提交；独立 ROS 管理线程仅重建受影响的输入订阅。同一实际 ROS topic 的所有内部 key 一起重建，清理这些 key 的缓存，保留其他路的新周期缓存。回调代次检查拒绝旧连接迟到的数据，订阅管理不阻塞控制线程或持有录制锁执行 ROS 操作。

恢复任务最多一个在途；失败或再次证实积压时，按 `retry_interval_ms` 的最小间隔持续重试，不因次数耗尽而结束 session。状态保持 RUNNING，日志记录受影响 key、源时间、接收年龄和周期；`last_error` 以 `input_recovery:` 报警，warnings 计数累加，session 的 warnings 列表仅保留最新一条尚未解除的恢复报警。接纳下一完整组时，从列表移除恢复报警，并仅在 last_error 仍为该报警时清空它；其他错误和累计 warning 计数保留。手动 pause 取消待恢复请求；stop、session 替换和 shutdown 使旧请求失效，进行中的订阅操作不会恢复已暂停/停止的采集。永久时钟偏移或上游持续过慢可能保持 RUNNING 并反复报警，需检查计数和日志；该机制不保证无缺帧。`enabled: false` 关闭提前过期跳过和自动重建，保留正常同步等待及周期隔离。

定位使用独立线程和有界队列（容量取定位缓存 `max_frames`，示例 400），按实际频率写 CSV，每 200 条刷新。首组接纳时尽量补入主参考前 200ms 起的缓存定位；片段内定位不随媒体降采样。在线不检查定位覆盖或扫描雷达逐点时间，因此媒体齐全仍可能在导出时因定位不足被排除。

`overflow_policy` 默认 `stop`，任一队列满报告 FAILED；示例使用 `pause_until_empty`。后一策略暂停新组/消息接收，保留已接纳组和定位，等待全部媒体、组索引、定位写入与片段关闭完成，再允许新完整组开启新段（启用车速门控时还要求有效车速）。单纯队列为空不会提前恢复。暂停不改 session 的 RUNNING/PAUSED 状态，不替用户执行 resume；手动 pause/stop/shutdown 优先。未接收消息通过 `cache_dropped_messages`、`drop_reasons.raw_backpressure_paused` 统计，触发组队列满的候选通过 `skip_reasons.raw_queue_full` 统计。暂停期间有真实采集缺口。

```text
raw_recordings/
├── manifest.json
├── calibration.json
└── <recording_token>/
    ├── recording_meta.json
    ├── index.jsonl
    ├── odom.csv
    ├── .pending/<frame_token>/          # 尚未发布的临时组
    └── frames/<frame_token>/
        ├── frame.json
        ├── images/<sensor_name>.jpg
        └── lidars/<sensor_name>.npz
```

每个正式帧目录包含全部相机、雷达。媒体和 `frame.json` 全部成功后，临时组目录重命名为正式目录，再追加组索引并增加一次 `samples_saved`。`index.jsonl` 每行保存组 token、`frame_index`、`reference_timestamp_ns` 和 `frame.json` 的相对路径；`frame.json` 包含主参考 key/时间及 `observations` 映射，每路含独立 token、topic key、源/接收时间、frame_id、相对当前帧目录的文件路径、图像尺寸，以及非主参考的实际参考 key/偏移。组编号在片段内从 0 开始，真实缺口以片段边界和时间戳保留。

JPEG 质量为 95，保留源尺寸、方向和畸变。NPZ 的 `data` 为原始 PointCloud2 字节，`metadata` 保存 fields、width/height、point_step/row_step、is_bigendian、is_dense；读取使用 `allow_pickle=False`。未保存组外媒体，降低媒体组频率也同步降低原始雷达频率。`sensor_name` 不参与同步或坐标推断。

定位 CSV 列为 `timestamp_ns,x,y,z,qw,qx,qy,qz,pose_segment`，以片段首个有效位姿建立固定局部系；`map_from_odom` 保存到地图的变换。要求片段内定位源时间严格递增、位姿有限、四元数非零；`pose_segment` 默认 0，可离线编辑。输入假定为后轴中心 base_link 位姿。

正常 stop 停止接收，处理可由已有缓存组成的组，排空并关闭片段；只在写盘和关闭成功后写 `closed: true`。写盘失败报告 FAILED，不虚增成功组计数；清理本组临时文件并尽可能释放资源。线程超过 `stop_timeout_sec` 未退出也报告失败，片段不标记成功关闭。异常退出可留下临时组、完整但尚未进入索引的组、未关闭片段；无逐文件 fsync、断电持久化保证或自动修复。

v2 的 `samples_saved` 是完整媒体组数，不保证该组定位足够支持交付；v1 旧录制计数的是单路主相机观测。`saved_samples.json` 仍为 `{"items": []}`，summary 的 `save_outputs` 指向各片段组索引和定位 CSV。独立 `tools/nuscenes/export.py` 同时支持 v1/v2，v2 不重新匹配媒体。`tools/nuscenes/viewer.py` 只读取交付包，生成引用原图的静态多相机/BEV/投影预览；投影使用每路内外参、畸变和观测时刻位姿。命令参数见 [工具指南](../tools/README.md#custom-nuscenes-export)。

## 5. 资源与打包

ROS 安装、Master、自定义消息包、传感器 topic、标定源文件和模型权重由运行环境提供。节点类型使用源码中的固定注册表。

构建后端在 wheel 中生成 `data_collect_dag/_demo.zip`，收录 demo YAML 和 `calibration/` 下的 JSON；源码包通过 `MANIFEST.in` 收录同一组模板。模型权重、ROS bag 和采集输出不打包。`init` 会创建 `models/` 目录并将配置中的模型路径改为其中的绝对路径，但不会提供模型权重；运行 `fps_with_yolo` 前需自行放入兼容的 `yolo26m.pt`。`init` 从可编辑 checkout 或安装包资源导出模板；安装及升级不修改已导出的配置。

`tools/` 需要源码 checkout，不属于安装包入口或配置模板。通用点云 `cloud view` 把本地 Plotly JavaScript 嵌入 HTML；Custom nuScenes 查看器使用浏览器原生 Canvas 和 gzip 解压，不依赖 Plotly。压缩 PCD 与 YOLO 分别按需加载 Open3D 和 Ultralytics，不增加基础安装的推理依赖。Xtreme1 投影工具支持 pinhole/equidistant；Custom nuScenes 查看器按交付参数支持 opencv_pinhole、opencv_rational、opencv_fisheye。

模板读取和导出实现在 `config_templates.py`。Python 接口为 `export_config_templates(destination: Path, force: bool = False, car_id: Optional[str] = None) -> Path`，返回展开用户目录并解析后的目标路径。不指定车辆时导出全部标定并选择 SA4；指定车辆时只导出对应标定，配置和模型引用改为绝对路径。覆盖前检查目标路径，每个模板文件以原子替换方式更新；无关文件、未选择车辆的标定及模型权重保留。CLI 初始化成功后使用实际导出的配置显示路径、车辆和 pipeline 名称。

### 离线交付与交互预览

采集目录、交付目录和预览目录是三类独立输出。导出读取已关闭的 raw recording，将图像硬链接至交付目录，生成参考时刻的融合点云及七张 JSON 表；导出报告位于交付目录旁。源 session 或其 `raw_recordings` 根目录均可作为输入，单个内部 recording 目录不是导出入口。输入版本匹配、命名和同文件系统要求见 [导出说明](../tools/README.md#custom-nuscenes-export)。

查看器只读取交付包，按 `sample_token` 关联媒体。Python 计算每路相机的有效投影像素和源点索引，使用相机各自的内参、畸变、传感器到 base 外参及观测时刻位姿：`base_L -> odom -> base_C -> camera`。点云坐标已经补偿至 L 时刻，不再重复扫描补偿；物体自身运动仍可能造成错位。跨 recording、位姿段不一致、缺失位姿或标定时不生成对应投影，保留可读原图和错误说明。

预览逐帧生成静态 BEV 图与 gzip 压缩的点数组脚本，最后写入带帧索引和绘制代码的 `index.html`。图像仍以相对路径引用交付 JPEG，移动时需保持两个目录的相对位置。全量点数据会增加预览体积；浏览器按需载入并最多缓存两帧解码结果，迟到数据不会画到其他帧。文件输出失败可留下已写入资产，未保证生成完整入口；已有输出目录拒绝覆盖。

HTML 以原图为完全不透明的底图，投影点使用独立透明 Canvas 层。XYZ 范围及屏幕像素点径在网页中调整，BEV 独立保持生成时的范围与高度过滤；缩放时投影位置跟随原图，点径保持所设 CSS 像素。参数调整不写回交付包或预览文件，刷新页面恢复初始值。直接打开页面需要支持 Canvas 和 `DecompressionStream` 的浏览器，无需 ROS、HTTP 服务或联网。默认值、控件操作和故障排查见 [查看器指南](../tools/README.md#custom-nuscenes-offline-viewer)。
