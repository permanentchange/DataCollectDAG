# 仓库开发约定

## 事实来源与文档分工

以 `src/data_collect_dag/`、`tools/lib/`、`tools/nuscenes/`、已提交 demo YAML 和 `setup.cfg`／`pyproject.toml` 为行为依据。维护文档统一中文，只描述已实现接口和可执行示例，不包含设计提案、本地数据集或迁移历史。

- [README](README.md)：安装、初始化、CLI 和使用入口。安装以 GitHub 直装、发布 whl 安装、clone 后本地安装为主，Gitee 为可选镜像，依赖使用清华源。
- [运行参考](docs/architecture.md)：配置、节点、执行、存储和输出契约。
- [ROS 控制接口](docs/ros_external_system_architecture.md)：命令、状态、生命周期和外部结果确认。
- [工具指南](tools/README.md)：仓库工具参数及工作流。
- [ROS 工具使用说明](docs/ros_tools.md)：安装后的时间诊断及原始消息录包。

行为变更须同步相关参考，区分静态验证、应用启动和会话 setup，说明何时写入文件及失败残留。依据实际 demo 图描述行为，不从 pipeline 名称推断；每项规则尽量在一个文档完整说明，其他位置链接引用。

## 代码位置

| 子系统 | 入口／职责 |
| --- | --- |
| CLI | `cli.py` 解析、分发、前后台启动及离线操作；`app.py::build_parser` 导出同一解析器 |
| 进程互斥 | `instance_guard.py`，ROS1 按完整节点名，ROS2 按 DDS 域和包含 ROS_NAMESPACE 的完整节点名加锁 |
| 控制客户端 | `ros_control_client.py`，匿名 ROS 节点发送命令、查询一次状态 |
| 运行生命周期 | `app.py`、`session.py`、`dag.py` |
| 配置与类型 | `config.py`、`models.py`、`status.py`；`config_summary.py` 生成离线摘要 |
| 节点 | `nodes/`；新增类型注册到轻量 `node_registry.py::NODE_TYPES` |
| ROS | `ros_adapter.py`、`ros_messages.py`、`ros_env.py` |
| 已安装工具 | `ros_tools.py`、`session_stats.py`、`nuscenes_export.py`；ROS 诊断实现还包括 `ros_observe.py`、`timing_report.py`、`sync_report.py` |
| 标定与图像依赖 | `calibration.py` 共享双向外参及定位更新，`camera_calibration.py` 共享相机内参与畸变校验，`opencv_compat.py` 延迟加载 OpenCV |
| 连续采集 | `recording.py`、`recording_files.py`、`nodes/recording.py`、`raw_data.py`、`input_recovery.py` |
| 输出 | `storage.py` 容量及清理，`summary.py` 摘要 |
| 模板打包 | `config_templates.py`、`setup.py`、`MANIFEST.in` |
| 通用工具 | `tools/toolkit.py` 分发，`tools/lib/` 实现，`tools/lib/viewer.html` 模板 |
| Custom nuScenes | `data_collect_dag tools export` 调用 `nuscenes_export.py`；默认 `--mode raw` 支持 Session 全部 Recording 或单个 Recording，`--mode nus` 由 `nuscenes_delivery.py` 对已有交付重命名并硬链接输出；RAW 从关闭且无错误的原始片段生成完整有效 scene，默认至少 10 秒；`tools/nuscenes/export.py` 保留兼容入口；`viewer.py`、`preview.py` 生成离线查看器 |
| 测试 | `tests/unit/`、`tests/functional/`；`tests/helpers.py` 共享配置及有界进程辅助，`tests/unit/config_cases.py` 存配置错误用例 |

上述 Python 文件未标目录时均位于 `src/data_collect_dag/`。demo/cfg.yaml 提供 DAG 示例，车辆标定在 demo/calibration/<car-id>/cali.json；同一 cfg.yaml 的 `x2` 和 `x2_v2` 保存连续完整组和高频定位，`x2_v2_lidar_only` 仅保存五雷达完整组。批量标定脚本的默认转换车辆列表不等于已打包标定列表。

## 开发与验证

目标 Noetic/Ubuntu 20.04/Python 3.8 和 Humble/Ubuntu 22.04/Python 3.10（x86_64 / Jetson ARM64）。按 [README 的安装步骤](README.md#安装) 用系统 Python 创建可复用系统包的 `~/venvs/dcd`。本地安装、运行和验证均使用激活后的解释器。构建使用 `--no-build-isolation`，具体构建工具要求见 README。

```bash
source "$HOME/venvs/dcd/bin/activate"
python3 -m pip install --no-build-isolation --index-url https://pypi.tuna.tsinghua.edu.cn/simple -e '.[dev]'
PYTHONPATH=src python3 -m pytest tests/unit -q
PYTHONPATH=src python3 -m pytest tests/functional -q
source /opt/ros/humble/setup.bash
source "$HOME/venvs/dcd/bin/activate"
PYTHONPATH=src DCD_TEST_REAL_ROS=1 python3 -m pytest tests/functional/test_ros_cli_integration.py -q
```

真实 ROS 测试使用 Cyclone DDS、隔离 ROS 域和标准消息。线程断言放在测试线程，传播后台异常，关闭与 join 必须有界；优先聚焦单元用例及代表性真实 ROS 场景，不扩展为完整子进程参数笛卡尔积。

文档变更运行一致性检查并离线 inspect 受影响的 demo pipeline：

```bash
PYTHONPATH=src python3 -m pytest tests/unit/test_documentation_links.py -q
PYTHONPATH=src python3 -m data_collect_dag inspect --config demo/cfg.yaml --pipeline x2
```

一致性检查不能证明运行语义，失败路径和多输出行为须查看拥有该行为的实现。Custom nuScenes 文档还须检查已安装 export 子命令与 viewer 独立入口 --help，运行单 Recording、Session 多 Recording、短片段筛选、Viewer workers=1/并行顺序/单帧异常隔离及 test_nuscenes_viewer.py；工具工作流由 test_toolkit.py 等验证。

## 必须保持的契约

### 安装与资源

- 基础依赖为 NumPy、PyYAML、Pillow，Python 3.8 另含 rospkg，不安装或导入 torch、torchvision、Ultralytics、ONNX。OpenCV 延迟导入，缺失时给出安装提示；复用系统 cv2，pip-only opencv extra 为 opencv-python>=4.2,<4.12，YOLO 保留该约束。
- setup.bash 模式为 base、yolo、yolo-arm、dev、yolo-dev；dev 仅增加 pytest。脚本使用 PATH 上的 Python 3.8 或 3.10 `python`。
- Jetson yolo-arm 先解析两份本地 wheel，再卸载包，--no-deps 安装 torch/torchvision，后续依赖解析约束到精确本地文件。禁止远端 wheel 回退。psutil==6.1.1 用 --no-binary=psutil 源码编译，需要 C 编译器及 Python 开发头文件；远端 pip 安装须同时显式提供两份 wheel 及该参数，extra 不扫描目录或强制源码编译。
- init 的车辆 ID 不区分大小写，省略则导出全部标定、选择 SA4；标定及 demo 模型引用为绝对路径。force 保留无关文件、其他标定和权重。打包仅收录模板，不包含权重、bag、采集输出或仓库工具。同步修改 __version__ 和 setup.cfg 才能变更版本。
- 交付新的程序行为、demo pipeline、配置或标定模板时必须递增包版本，并同步 README 版本及 wheel 示例；仅提交模板文件不能保证同版本 VCS 安装替换旧资源。

### CLI、控制与会话

- run launch、inspect、clean 必须提供 --config；clean 另需 --keep-days。launch 创建进程并默认 init；run start NAME 控制已有进程，无实例时失败；裸 run 显示帮助返回 0。pause/resume/stop 位于 run，status/shutdown 位于根级。
- 参数置于叶子命令后。--background 和隐藏 --instance-lock-fd 仅用于 launch 且互斥；--pipeline 仅用于 launch/inspect。四个 pipeline 控制及 shutdown 接受 --control-topic/--timeout，status 接受 --status-topic/--timeout，超时默认 5 秒。保持已有 topic 和 JSON 协议。
- ROS1 按完整节点名、ROS2 按 DDS 域和完整节点名对应一个本机实例，包括 IDLE；构造运行时前加锁。后台以 python -m data_collect_dag run launch 继承锁描述符，仅关闭描述符，不显式解锁共享文件描述或删除锁文件。
- start 必须先验证名称再停止活动会话。ROS 关闭通知进入标准库命令队列，启动阶段关闭后不得再启动 pipeline。
- setup 失败与正常停止共用资源释放，但保持摘要语义不同。容量准入失败不创建会话目录；目录创建后 setup 失败尝试写 setup_failed 摘要，不写样本索引；正常停止尝试写两者，失败通过日志／状态报告。
- recent_session_status 保留最近结束结果，启动不清空；RUNNING 与先前 STOPPED 可并存。发布命令成功仅表示异步提交，IDLE 不保证输出写入成功。
- inspect 完整静态验证，不导入运行时／节点、不读取外部资源。应用启动必须加载 calibration.path，逐项验证所有相机：仅 equidistant、四个有限系数。所有 pipeline 均无 topic 输入预检查或连续历史预热，输入诊断由 tools ros timing/sync 承担；recording_gate 仅检查错误、排空和资源释放，精确同步及定位覆盖由实际 DAG 节点检查，不新增外部状态或命令。

### Demo 与输出

- demo 默认 SA4，仅保留 `init`、`x2`、`x2_v2`、`x2_v2_lidar_only`，均无推理依赖。`top_lidar` 固定 `/rslidar_points`，`top_lidar_scope` 固定 `/tanway/scope`，存储名都为 `top_lidar`；`init --car-id` 只适配检查 pipeline 的主雷达 key，不改采集 DAG。
- 两种五相机五雷达连续采集都要求有效车速（阈值为 0），定位独立保存并仅在导出验收；纯雷达只需要五路点云。`init` 无输入预检查且停车仍同步；自定义 Xtreme1、FPS 和 YOLO 节点仍保持支持。
- saved 计数按样本，不按保存节点。自定义多保存节点 DAG 的共享 save_result 保留最后成功节点的元数据；summary.save_outputs 汇总成功保存节点的相机 JSON、PCD 路径。

### 连续采集

- 连续采集使用普通 DAG 节点及现有调度器；recording_gate 为可选的 start 唯一后继，状态由 RecordingRuntime 维护，SessionRuntime 入队前检查同一状态，按序接纳仍须原子检查容量。保持同步窗口及源时间连续性，不复用媒体观测，不伪造缺帧；旧输入代次未接纳结果不得进入新片段。
- Session 可包含多个 Recording；target_sec 按首末已提交主帧源时间差验收，不是自动切段周期或绝对保证。门控与反压的已接纳组排空、缓存重置和恢复准入语义见 [连续原始采集](docs/architecture.md#连续原始采集)；自动门控关闭不等于手动 PAUSED。新配置变更同步连续采集参数参考表和一致性测试。
- 区分全部成功提交组与达标片段内组，保持格式版本 2、片段索引和关闭/错误标记语义。导出不修改原始数据，默认使用已关闭且无错误片段，`--meets-target-only` 才要求达标；无合格片段时失败，报告片段和候选组的排除情况。离线按观测独立标记有效性，保留部分有效 sample，全部无效或参考时间异常的 sample 排除后按原始索引连续范围生成 scene，不生成空 recording/scene；报告须区分无效观测、整帧排除及实际交付连续性。

### 工具

- ROS 时间诊断、录包、RAW Session 统计及 Custom nuScenes RAW 导出通过已安装 CLI 运行，其他工具通过源码仓库运行。根／组帮助保持轻量，叶子帮助也不加载可选 ROS、Plotly、Open3D、Ultralytics。
- 数据集导出仅硬链接，不静默复制；dry-run 完成索引／预检而不创建输出。保持两个 YOLO 分辨率预设、标定输出及脚本参数兼容。
- 点云 HTML 嵌入本地 Plotly；Custom nuScenes 使用原生 Canvas/JS/DecompressionStream，相对引用交付 JPEG，原图为不透明底层，不能描述为 Plotly 页面或包含复制图片的独立包。
- Custom nuScenes Viewer 默认 4 个线程按帧并行预处理，最多保持 workers 个在途帧；结果必须按原始顺序汇总，单帧异常不得中止其它帧。--workers 1 用于串行对照；更高并发会增加点云处理内存。投影按双方观测位姿对齐；CLI 范围／点径为 HTML 初始设置，可在页内调整，颜色和 BEV 为生成时预设。

## 编码与评审

使用四空格缩进、模块边界类型提示、snake_case、PascalCase 和 pathlib.Path，遵循邻近代码风格。ROS 回调保持轻量，处理放在节点或对应后台执行路径。

配置／节点变更增加聚焦单元覆盖，会话／控制变更增加功能覆盖，锁／后台变更增加进程覆盖；验证无推理包时示例采集和自定义基础 FPS 可构造。PR 说明受影响行为、配置／安装影响及验证结果。提交主题使用具体的 fix:、feat:、docs:、test: 或 build:。
