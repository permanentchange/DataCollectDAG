# DataCollectDAG

当前版本：`0.9.4`。

支持 ROS1 Noetic/Python 3.8 和 ROS2 Humble/Python 3.10 的传感器采集程序：用 YAML 定义 DAG，完成消息同步、筛选、处理和文件保存。每个实例同时运行一个 pipeline，支持前后台启动和 ROS 控制。

## 环境要求

- ROS1：Ubuntu 20.04、Noetic、Python 3.8；ROS2：Ubuntu 22.04、Humble、Python 3.10。支持 x86_64 和 Jetson ARM64。使用 `venv` 创建 `~/venvs/dcd`，安装和运行均使用该环境。
- 启动及控制需要先 source 对应 ROS 环境，程序依据 ROS_VERSION 和 ROS_DISTRO 选择后端，并校验 Python 版本。应用启动加载配置中所有 topic 的消息类型，自定义消息须先构建并加载工作空间。ROS2 实车 `demo/cfg.yaml` 需要 `bdstar/msg/String`、`vcu_msgs/msg/ICCPStatus` 和 `igv_msgs/msg/Location`；请加载车辆工作空间。
- 基础 pip 依赖为 NumPy、PyYAML、Pillow；Python 3.8 另安装 rospkg。图像处理可复用系统 OpenCV 4.2 或更新版本。缺少 `cv2` 时可通过 apt 安装 `python3-opencv`，也可选择 `opencv` extra。
- 源码安装和构建使用 `--no-build-isolation`，复用已有的 `setuptools>=45.2.0` 和 `wheel>=0.34.2`。采用 PEP 660 的 pip 可编辑安装需要 setuptools 64 或更高版本。

`init`、`inspect`、`clean` 可以离线运行。模型权重、bag 和车辆标定源目录由使用者提供。

## 安装

### 创建并激活 dcd 环境

首次安装时使用对应 ROS 发行版的系统 Python 创建环境：Noetic 为 3.8，Humble 为 3.10。若系统缺少 `venv` 模块，先运行 `sudo apt install python3-venv`。环境已创建时，直接激活即可。

```bash
/usr/bin/python3 --version
/usr/bin/python3 -m venv --system-site-packages "$HOME/venvs/dcd"
source "$HOME/venvs/dcd/bin/activate"
python3 -m pip --version
```

`--system-site-packages` 让虚拟环境复用系统已装的库。满足版本要求的 NumPy、PyYAML、Pillow 可直接使用。缺失或版本不符的依赖由 pip 安装到 `~/venvs/dcd`，系统包仍由系统管理。图像处理也可直接导入系统 `cv2`。基础安装仅解析运行所需的依赖，其他依赖按需选用。

确认 pip 路径位于 `~/venvs/dcd` 后，从以下三种方式任选其一。命令在激活后的环境中运行，使用清华 PyPI 源解析依赖，Git 源码从仓库下载。

### 1. 直接从 GitHub 安装

需要 Git，无需手动 clone：

```bash
python3 -m pip install --no-build-isolation \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple \
  'git+https://github.com/permanentchange/DataCollectDAG.git@feat/ros1-ros2-py38-py310'
```

可选 Gitee 镜像：将 URL 替换为 `git+https://gitee.com/jiangsu-zhongke-zhichi_1/DataCollectDAG.git@feat/ros1-ros2-py38-py310`。需要固定代码时，将 `feat/ros1-ros2-py38-py310` 替换为对应版本标签或提交号。

### 2. 安装 whl

使用从本分支构建的 whl，或从 [GitHub Releases](https://github.com/permanentchange/DataCollectDAG/releases) 下载支持上述两组环境的发行附件。下例的路径和版本须与实际文件一致。

```bash
python3 -m pip install --no-build-isolation \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple \
  /path/to/data_collect_dag-0.9.4-py3-none-any.whl
```

whl 包含采集程序、ROS 工具命令、demo YAML 和车辆标定模板。ROS、模型权重、采集数据和源码工具由各自环境提供。安装 whl 本身不编译项目源码，但其依赖仍需满足；这不是包含全部依赖的离线安装包。

### 3. git clone 后本地安装

```bash
git clone --branch feat/ros1-ros2-py38-py310 https://github.com/permanentchange/DataCollectDAG.git
cd DataCollectDAG
python3 -m pip install --no-build-isolation \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple .
```

开发时把末尾 `.` 换成 `-e '.[dev]'`，可编辑安装直接使用 checkout 中的代码和模板。也可在已激活的 `dcd` 环境中运行安装脚本。脚本使用 PATH 上的 `python`，下面的 PyPI 源仅供本次命令使用。

```bash
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple bash setup.bash base
```

### 可选依赖

| extra / 安装模式 | 内容 |
| --- | --- |
| 不选 extra 或 `base` | 基础运行；`setup.bash` 默认模式 |
| `opencv` | `opencv-python>=4.2,<4.12`；仅 pip extra |
| `dev` | 基础运行和 pytest |
| `yolo` | Ultralytics、pip OpenCV 及其推理依赖 |
| `yolo-arm` | Jetson YOLO，使用指定的本地 PyTorch wheels，固定 `psutil==6.1.1` |
| `yolo-dev` | YOLO 和 pytest |

本地使用 `python3 -m pip install --no-build-isolation -e '.[yolo]'`；GitHub 使用 `'data-collect-dag[yolo] @ git+https://github.com/permanentchange/DataCollectDAG.git@feat/ros1-ros2-py38-py310'`；whl 使用 `'/path/to/data_collect_dag-0.9.4-py3-none-any.whl[yolo]'`。其他 extra 同理。YOLO extra 使用 pip OpenCV；模型权重与模型导出所需依赖另行准备。

Jetson 可在已激活的 `dcd` 环境中从 checkout 执行。

```bash
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple bash setup.bash yolo-arm
```

先准备与设备 Python、JetPack、CUDA 匹配的 `torch` 和 `torchvision` wheels，放入 `~/wheels`。脚本先校验两份 wheel 的 Python、ABI 及平台标签，再卸载现有包，以 `--no-deps` 安装本地 wheels，并用精确文件约束后续解析，不回退下载远端 torch/torchvision。目录中存在多种构建时，设置 `DCD_WHEEL_DIR`、`DCD_TORCH_WHEEL`、`DCD_TORCHVISION_WHEEL` 明确选择。

psutil 在同一次依赖安装中通过 `--no-binary=psutil` 编译，需要 C 编译器和 Python 开发头文件（Ubuntu 可安装 `gcc python3-dev`）。不使用脚本时，必须同时提供两份本地 wheel 和该参数；extra 不自动扫描 wheel 目录。下面假定每个包只有一个匹配文件：

```bash
python3 -m pip install --no-build-isolation \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple --no-binary=psutil \
  "$HOME"/wheels/torch-*.whl "$HOME"/wheels/torchvision-*.whl \
  'data-collect-dag[yolo-arm] @ git+https://github.com/permanentchange/DataCollectDAG.git@feat/ros1-ros2-py38-py310'
```

### 验证与更新

```bash
source "$HOME/venvs/dcd/bin/activate"
data_collect_dag --version
data_collect_dag --help
data_collect_dag init ~/data_collect_config --car-id sa9
data_collect_dag inspect --config ~/data_collect_config/cfg.yaml
```

升级时在 `dcd` 环境中重新运行所选 pip 安装命令，并添加 `--upgrade --upgrade-strategy only-if-needed`。同版本的新提交可能不会触发 VCS 重装。确认依赖已满足后，可用 `--force-reinstall --no-deps` 仅重装项目；日志须出现成功安装记录，仅有 `Successfully built` 不表示已替换安装包。升级后重启采集进程。已导出的配置需单独维护。

若 `init --car-id` 报未知车辆，或初始化后缺少新 pipeline，以当前安装包内的模板为准。先在运行采集程序的同一 Python 环境核验版本和安装位置：

```bash
python3 -m data_collect_dag --version
python3 -m pip show data-collect-dag
```

确认已有依赖满足要求后，可仅更新项目包，再在新目录验证所需车型：

```bash
python3 -m pip install --upgrade --no-deps --no-build-isolation \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple \
  'git+https://github.com/permanentchange/DataCollectDAG.git@feat/ros1-ros2-py38-py310'
python3 -m data_collect_dag --version
python3 -m data_collect_dag init ~/data_collect_config_sa15 --car-id sa15
python3 -m data_collect_dag inspect --config ~/data_collect_config_sa15/cfg.yaml
```

车辆标定模板的增删和更新随新版本交付；已安装的旧包不会因仓库更新自动获得新标定。

### 构建与手动发布 whl

在准备发布的 checkout 中，同步修改 `setup.cfg` 和 `src/data_collect_dag/__init__.py` 的版本号，使用未发布过的版本及对应标签，再构建：

```bash
source "$HOME/venvs/dcd/bin/activate"
python3 -m pip wheel --no-deps --no-build-isolation --wheel-dir dist .
```

分别在 Python 3.8 和 Python 3.10 环境安装生成的 whl，验证 `--version`、`init`、`inspect` 和模板完整性后，手动在 GitHub Releases 选择对应版本标签、填写简短说明并上传该 whl。下载后按方式 2 安装。发布不应覆盖已有版本或移动已有标签；构建不会自动上传附件。

## 配置初始化与检查

`init DIR [--car-id CAR_ID] [--ros-version {1,2}] [--localization PATH] [--force]` 导出所有 demo YAML、所选车辆标定及空 `models/` 目录。车辆 ID 不区分大小写；省略时导出全部可用标定并选择 SA4，未知 ID 在写入前报错，列出可选值、当前模板版本及安装更新提示。

```bash
data_collect_dag init ~/data_collect_config --car-id sa9
data_collect_dag inspect --config ~/data_collect_config/cfg.yaml --pipeline x2
```

当前模板中 SA4、SA9 等车辆提供五路相机和五路雷达，可选择 `x2`。SA8、SA10、SA12、SA13、SA15 的相机标定为空，可正常导出空 `images` 和雷达标定，但不能开始五相机采集。SA15 等 Scope 车辆可使用 `x2_v2_lidar_only`；`x2_v2` 需要另行提供匹配的五相机和 Scope 五雷达标定。主雷达通过辅助雷达的 `sensor2lidar0` 标记识别；初始化只适配检查用 `init` pipeline，不修改采集 DAG 或两种主雷达 topic。完整输出契约及采集 setup 检查见 [运行参考](docs/architecture.md#4-数据与文件)。

指定 `--localization PATH` 时必须同时指定 `--car-id`，使用文件中的主雷达到车体外参，结合模板的辅助雷达相对外参，重算该车全部雷达的 `sensor2base` 和 `base2sensor`；相机标定保持不变。省略参数时直接导出内置标定，不读取系统车辆目录。文件缺失、内容错误或模板相对外参不足时，在创建目标目录及覆盖文件前失败。

```bash
data_collect_dag init ~/data_collect_config_sa9 --car-id SA9 --localization /opt/igv/configs/usr_param/localization.yaml
```

定位文件要求及矩阵组合规则见 [标定转换](tools/README.md#标定转换)。更新已有目录仍使用 `--force`，覆盖范围与普通初始化相同；程序启动后不热加载配置或标定，更新后需要重启。

初始化时可用 `--ros-version 1` 或 `--ros-version 2` 显式选择目标配置。省略时优先依据已 source 的 ROS 环境，无 ROS 环境时按 Python 3.8 选择 ROS1、Python 3.10 选择 ROS2。初始化不导入 ROS，允许在任一受支持解释器中为另一环境生成模板。

```bash
source /opt/ros/noetic/setup.bash
python3 -m data_collect_dag init ~/data_collect_config --car-id sa15 --ros-version 1
```

ROS2 使用 `/opt/ros/humble/setup.bash` 和 `--ros-version 2`。运行前还须 source 自定义消息工作空间。ROS1 使用 `package/Type`，ROS2 使用 `package/msg/Type`；不同消息定义的大小写必须与工作空间一致。

标定和 demo 模型引用转换为绝对路径，输出设置保留原值。模板重名时须加 `--force`，它覆盖模板文件，保留无关文件、其他车辆标定和权重。覆盖前自行保留配置改动；移动导出目录后需更新绝对引用。

`inspect` 静态验证整个配置，再显示总览或指定 pipeline 的节点、边和参数；未选 pipeline 的配置错误也会失败。它不导入运行时、不读取标定或模型、不连接 ROS、不创建输出；通过检查不代表 topic、消息包、标定、模型或 CUDA 已就绪。

## 启动与控制

每个启动或控制终端都先加载 Humble 及所需消息工作空间，再激活 `dcd`。终端之间使用相同的 `ROS_DOMAIN_ID`。

```bash
source /opt/ros/humble/setup.bash
# 使用自定义消息时，先加载对应的工作空间
# source /path/to/ros2_ws/install/setup.bash
source "$HOME/venvs/dcd/bin/activate"
```

以下使用导出的配置。

```bash
# 前台启动，默认 pipeline 为 init：
data_collect_dag run launch --config ~/data_collect_config/cfg.yaml
# 或后台采集：
data_collect_dag run launch --config ~/data_collect_config/cfg.yaml --pipeline x2 --background
# 在另一个终端控制已有实例：
data_collect_dag run start x2
data_collect_dag run pause
data_collect_dag run resume
data_collect_dag run stop
data_collect_dag status
data_collect_dag shutdown
```

`run launch` 创建进程，`run start NAME` 切换已有进程的 pipeline；没有实例时控制命令失败。`stop` 结束会话并保留控制接口，`shutdown` 收尾后退出。参数放在叶子命令之后；完整形式如下：

```text
data_collect_dag init DIR [--car-id CAR_ID] [--force]
data_collect_dag inspect --config CFG [--pipeline NAME]
data_collect_dag run launch --config CFG [--pipeline NAME] [--background]
data_collect_dag run start NAME [--control-topic TOPIC] [--timeout SEC]
data_collect_dag run {pause,resume,stop} [--control-topic TOPIC] [--timeout SEC]
data_collect_dag status [--status-topic TOPIC] [--timeout SEC]
data_collect_dag shutdown [--control-topic TOPIC] [--timeout SEC]
data_collect_dag clean --config CFG --keep-days N
```

也可使用 `python3 -m data_collect_dag`。裸 `run` 显示组帮助并返回 0；成功命令返回 0，操作失败返回 1，参数错误返回 2。

控制客户端无需配置文件，默认使用 `/data_collect/control` 和 `/data_collect/status`，超时默认 5 秒。自定义 topic 时通过上述参数覆盖。命令发送成功表示异步提交，须查询状态及会话摘要确认执行结果，见 [ROS 控制接口](docs/ros_external_system_architecture.md)。

`data_collect_dag status` 显示采集进程的版本、配置和标定文件绝对路径、输出根目录、当前会话目录、最近结束会话信息，以及计数、容量和错误摘要。停止后当前会话字段显示 `N/A`，最近会话目录仍可用于定位数据。信息由采集进程报告，客户端不读取配置或扫描目录；旧进程未提供的新字段显示 `N/A`。路径只表示会话位置，不保证已经保存样本或输出成功；字段及失败路径说明见 [状态消息](docs/ros_external_system_architecture.md#状态消息)。

本机每个 DDS 域内，同一完整 ROS 节点名只允许一个实例，`IDLE` 时仍持锁；相对名称使用 `ROS_NAMESPACE`。多实例须使用不同节点名和独立的控制／状态 topic。后台日志追加至 `<output.root_dir>/background.log`，PID 只表示进程已创建，初始化结果须查日志及状态。SIGINT、SIGTERM 和外部 ROS 关闭均触发收尾；已接纳的写入可能延迟退出。

### Demo pipeline

| `demo/cfg.yaml` 中的 pipeline | 行为 | 推理依赖 |
| --- | --- | --- |
| `init` | 预检查、同步，活动 2 秒，不保存 | 无 |
| `x2` | 五路原图、五路原始点云（`/rslidar_points`）及高频定位 | 无 |
| `x2_v2` | 同 `x2`，主雷达使用 `/tanway/scope` | 无 |
| `x2_v2_lidar_only` | `/tanway/scope` 触发，连续保存五路同步原始点云 | 无 |

预检查窗口为 600000 ms；`x2` 和 `x2_v2` 检查五相机、五雷达、定位和车速共 12 路，`x2_v2_lidar_only` 只检查五路雷达，`init` 检查 15 路且不按速度筛选。采集 pipeline 不限 FPS、不执行去畸变、融合或运动补偿，均不需要推理依赖。demo 的车速与定位使用 `vcu_msgs/msg/ICCPStatus` 的 `current_speed` 和 `igv_msgs/msg/Location`；运行时仍支持标准 Odometry。用仓库中的 [模拟数据源](tools/README.md#模拟数据源) 可运行示例。

默认标定为 `demo/calibration/sa4/cali.json`，采集 Scope 雷达前须选择实际车辆标定（例如 SA15）。配置不会热加载；修改后重启。仓库内相对路径以当前工作目录为准，通常从仓库根目录启动。通用 Xtreme1、去畸变、运动补偿及 YOLO 节点仍支持自定义 DAG。

### 纯雷达采集

选择 `x2_v2_lidar_only`，以 `top_lidar_scope`（`/tanway/scope`）为主帧，四个角雷达在主帧 ±20 ms 内同步；只要求这五路雷达消息流，不需要相机、定位或车速消息，也不按速度门控。输出原始字段和写入时机见 [纯雷达连续采集](docs/architecture.md#纯雷达连续采集)。

```bash
data_collect_dag init data_collect_config_sa15 --car-id sa15
data_collect_dag run launch --config data_collect_config_sa15/cfg.yaml --pipeline x2_v2_lidar_only
```

仓库 `demo/cfg.yaml` 使用 ROS2 消息类型；Noetic 应先用 `init DIR --ros-version 1 --car-id sa15` 导出配置。应用启动仍解析全局 `ros.topics` 的全部消息类型，所引用的自定义消息包须可加载。

### 连续采集与 Custom nuScenes

在 [统一模板](demo/cfg.yaml) 中根据主雷达选择 `x2` 或 `x2_v2`。两者使用相同的普通 DAG：`recording_gate` 控制连续采集周期，`speed_gate` 检查有效车速，多路 `time_sync` 依次匹配相机、主雷达和角雷达，`record_group` 生成完整媒体组及定位覆盖，按序交给异步保存。车速阈值为 0，停车时仍采集，但必须有有效车速和定位。实车配置和验收步骤见 [SA9 部署和验证](docs/architecture.md#sa9-部署和验证)。

```bash
data_collect_dag inspect --config data_collect_config/cfg.yaml --pipeline x2
data_collect_dag run launch --config data_collect_config/cfg.yaml --pipeline x2
# 在另一终端暂停、恢复或停止
data_collect_dag run pause
data_collect_dag run resume
data_collect_dag run stop
data_collect_dag status
```

一次采集任务为一个 Session，可包含多个 Recording。开始及恢复时，门控等待必要输入的连续缓存历史；同步失败、数据断层或队列反压等可结束当前片段，排空已接纳组并重新预热。门控关闭不改变外部 RUNNING 状态。片段时长按首末已提交主帧的源时间计算，`continuity.target_sec` 是验收目标（demo 为 10 秒），不是定时切段周期或无条件保证的最短时长。

正常停止后检查 `session_summary.json` 和 `raw_recordings/recordings.jsonl`：`samples_saved` 包含短片段内成功提交的组；正式交付还需检查每段 `closed`、`meets_target`、`error`、`duration_sec` 和实际索引。参数、门控行为及性能指标见 [运行参考](docs/architecture.md#连续原始采集)。

一键汇总某个 Session 的全部 Recording、连续时长、片段间空档、主帧／定位间隔和计数一致性：

```bash
data_collect_dag tools stats ~/DATA_COLLECT/SESSION_ID
data_collect_dag tools stats ~/DATA_COLLECT/SESSION_ID --frame-gap-ms 150 --pose-gap-ms 100 --json session_stats.json
```

默认逐段输出；`--summary-only` 只显示汇总。统计只读 RAW 索引和定位 CSV，不修改采集数据。

RAW 会话停止后，可直接使用已安装 CLI 导出 Custom nuScenes 交付。输入可以是整个 Session，也可以是其中一个 Recording 目录。默认导出所有已关闭且无错误的 Recording，包括短片段；可用 `--meets-target-only` 仅导出达到 `continuity.target_sec` 的片段。离线导出逐通道标记无效观测，整帧不可用时排除并重新切分 scene；交付前检查旁路报告中的部分有效样本、无效观测和实际 scene 连续性。交付目录必须位于 `raw_recordings/` 之外。含相机时硬链接 JPEG，要求与原图位于同一文件系统，并生成运动补偿融合点云。`x2_v2_lidar_only` 没有定位源时按外参静态融合到 `base_link`，无需图像、轨迹或逐点时间，不执行运动补偿，也没有同文件系统限制。

```bash
# 导出整个 Session 的全部可用 Recording
data_collect_dag tools export RAW_SESSION -o DELIVERY_DIR

# 只导出一个 Recording
data_collect_dag tools export RAW_SESSION/raw_recordings/RECORDING_ID -o RECORDING_DELIVERY

# 先检查而不创建交付目录
data_collect_dag tools export RAW_SESSION -o DELIVERY_DIR --dry-run

# 仅当确认是同一台物理雷达且外参不变时，按录制逻辑 key 显式映射标定 topic
# 例如新 Scope 配置录制的 top_lidar_scope 对应标定中的旧 topic
data_collect_dag tools export RAW_SESSION -o DELIVERY_DIR --lidar-calibration-map top_lidar_scope=/rslidar_points

# 使用核实属于采集车辆的新雷达标定重新融合，不修改原始数据
data_collect_dag tools export RAW_SESSION -o DELIVERY_DIR \
  --lidar-calibration ~/data_collect_config/calibration/sa15/cali.json

# 可选：只导出达到 target_sec 的 Recording
data_collect_dag tools export RAW_SESSION -o DELIVERY_DIR --meets-target-only

python3 tools/nuscenes/viewer.py DELIVERY_DIR -o DELIVERY_DIR_viewer --open
```

默认使用采集时的标定快照；`--lidar-calibration PATH` 可显式覆盖全部录制雷达外参，支持车辆模板和 RAW 快照 JSON，不覆盖历史相机标定。须确认新外参适用于录制时的物理安装和车体坐标系，可与 `--lidar-calibration-map` 同时使用；缺失或无效外参直接报错，不回退旧标定。报告记录雷达标定来源、绝对路径及文件 SHA-256。

`tools export` 默认 `--mode raw`。仅保留交付目录时，可用 `--mode nus` 修改当前相机 channel 和融合雷达名称，并硬链接媒体输出到新目录，无需原始采集数据：

```bash
data_collect_dag tools export DELIVERY_DIR --mode nus -o RENAMED_DELIVERY \
  --camera-map FRONT_CAM=CAM_FRONT --lidar-name MY_LIDAR
```

参数、重命名预检及失败残留说明见 [工具指南](tools/README.md#custom-nuscenes-导出)。

## 输出与清理

会话目录为 `<output.root_dir>/<session_id>/`，正常停止写入 `saved_samples.json` 和 `session_summary.json`。Xtreme1 保存节点输出 JPEG、PCD、相机 JSON；连续采集输出完整媒体组、索引及定位 CSV。setup 失败、异常退出或写入错误可能留下不完整结果，文件格式和计数语义见 [数据与文件](docs/architecture.md#4-数据与文件)。

`output.disk_storage_limit_GB` 限制输出目录普通文件逻辑大小，`disk_storage_need_GB` 限制会话启动时最低空闲空间，均为十进制 GB；省略、`null` 或 0 关闭对应检查。运行中达到容量上限会收尾为 `FAILED`，在途写入可能造成超额。

停止采集后清理：

```bash
data_collect_dag clean --config ~/data_collect_config/cfg.yaml --keep-days 2
```

按会话目录名的本地日期保留天数：0 删除全部合法会话目录，1 保留今天，2 保留今天及昨天；正数保留未来日期。无关目录、文件和符号链接保留，删除失败返回非零。

## 工具与开发

pip 安装后可直接运行 ROS 时间诊断、录包、RAW Session 统计和 Custom nuScenes 导出。按 [ROS 工具使用说明](docs/ros_tools.md) 查看在线、离线和 SA9 排查示例。

```bash
data_collect_dag tools ros timing --config ~/data_collect_config/cfg.yaml --pipeline x2 --duration 30
data_collect_dag tools ros sync --config ~/data_collect_config/cfg.yaml --pipeline x2 --duration 30
data_collect_dag tools ros record --config ~/data_collect_config/cfg.yaml --pipeline x2 --output sa9_test
```

点云查看、投影、数据集处理、标定转换、Jetson 监测及 Custom nuScenes 离线查看器通过源码仓库的现有入口运行。RAW Session 统计和 Custom nuScenes 导出已集成到安装后的 `data_collect_dag tools stats/export`。参数见 [仓库工具指南](tools/README.md)。

```bash
source "$HOME/venvs/dcd/bin/activate"
python3 tools/toolkit.py --help
python3 tools/toolkit.py dataset check DATASET_ROOT
PYTHONPATH=src python3 -m pytest tests/unit -q
PYTHONPATH=src python3 -m pytest tests/functional -q
```

测试需要 `dev` extra；部分工具测试另需 Plotly、tqdm。真实 ROS 集成测试使用 Humble、`ros-humble-rmw-cyclonedds-cpp`、`ros-humble-rosbag2`、隔离 DDS 域和标准消息。

```bash
source /opt/ros/humble/setup.bash
source "$HOME/venvs/dcd/bin/activate"
PYTHONPATH=src DCD_TEST_REAL_ROS=1 python3 -m pytest tests/functional/test_ros_cli_integration.py -q
```

开发约束见 [AGENTS.md](AGENTS.md)，配置与节点参考见 [运行架构](docs/architecture.md)。
