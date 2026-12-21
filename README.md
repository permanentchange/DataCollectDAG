# DataCollectDAG

当前版本：`0.6.1`。

基于 Python 3.8 / ROS1 Noetic 的传感器采集程序：用 YAML 定义 DAG，完成消息同步、筛选、处理和文件保存。每个实例同时运行一个 pipeline，支持前后台启动和 ROS 控制。

## 环境要求

- Linux、Python `>=3.8,<3.9`；安装和运行使用同一解释器。下文使用系统 `python3`，请先确认其版本为 3.8。
- 启动及控制需要 ROS1 Noetic、可连接的 ROS Master，以及配置中所有 topic 的消息定义。自定义消息须先构建并 source 对应 catkin 工作空间。
- 基础 pip 依赖为 NumPy、PyYAML、Pillow、rospkg，不安装推理包。图像处理使用系统 OpenCV 4.2 或更新版本；没有 `cv2` 时可安装 Ubuntu 的 `python3-opencv` 或选择 `opencv` extra。
- 源码安装和构建复用已有 `setuptools>=45.2.0`、`wheel>=0.34.2`，使用 `--no-build-isolation`，无需升级构建工具。可用虚拟环境时，使用 `--system-site-packages` 复用系统 ROS/OpenCV。

```bash
python3 --version
python3 -m pip --version
source /opt/ros/noetic/setup.bash
# 使用自定义消息时补充实际工作空间：
source /path/to/catkin_ws/devel/setup.bash
python3 -c "import cv2; print(cv2.__version__, cv2.__file__)"
python3 -c "from importlib.metadata import version; print(version('setuptools'), version('wheel'))"
```

离线 `init`、`inspect`、`clean` 不需要 ROS Master。模型权重、bag 和车辆标定源目录由使用者提供。

## 安装

以下三种方式任选其一。命令使用清华 PyPI 源解析缺失或不兼容的依赖，复用已满足要求的依赖；Git 源码仍从仓库下载。

### 1. 直接从 GitHub 安装

需要 Git，无需手动 clone：

```bash
python3 -m pip install --no-build-isolation \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple \
  'git+https://github.com/permanentchange/DataCollectDAG.git@master'
```

可选 Gitee 镜像：将 URL 替换为 `git+https://gitee.com/jiangsu-zhongke-zhichi_1/DataCollectDAG.git@master`。需要固定代码时，将 `master` 替换为对应版本标签或提交号。

### 2. 安装发布的 whl

从 [GitHub Releases](https://github.com/permanentchange/DataCollectDAG/releases) 下载所需版本实际提供的 `.whl` 附件；下例以 `0.6.1` 为例，路径和版本须与实际下载文件一致；附件由维护者发布后提供：

```bash
python3 -m pip install --no-build-isolation \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple \
  /path/to/data_collect_dag-0.6.1-py3-none-any.whl
```

whl 包含程序、demo YAML 和车辆标定模板，不包含 ROS、模型权重、采集数据或仓库工具。安装 whl 本身不编译项目源码，但其依赖仍需满足；这不是包含全部依赖的离线安装包。

### 3. git clone 后本地安装

```bash
git clone --branch master https://github.com/permanentchange/DataCollectDAG.git
cd DataCollectDAG
python3 -m pip install --no-build-isolation \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple .
```

开发时把末尾 `.` 换成 `-e '.[dev]'`，可编辑安装直接使用 checkout 中的代码和模板。也可运行 `bash setup.bash base`；脚本使用 PATH 上的 `python`，须为 Python 3.8，并继承 pip 源设置：

```bash
python3 -m pip config --user set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple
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

本地使用 `python3 -m pip install --no-build-isolation -e '.[yolo]'`；GitHub 使用 `'data-collect-dag[yolo] @ git+https://github.com/permanentchange/DataCollectDAG.git@master'`；whl 使用 `'/path/to/data_collect_dag-0.6.1-py3-none-any.whl[yolo]'`。其他 extra 同理。YOLO extra 使用 pip OpenCV；模型权重与模型导出所需依赖另行准备。

Jetson 推荐从 checkout 执行：

```bash
bash setup.bash yolo-arm
```

先准备与设备 Python、JetPack、CUDA 匹配的 `torch` 和 `torchvision` wheels，放入 `~/wheels`。脚本先解析两份文件，再卸载现有包，以 `--no-deps` 安装本地 wheels，并用精确文件约束后续解析，不回退下载远端 torch/torchvision。目录中存在多种构建时，设置 `DCD_WHEEL_DIR`、`DCD_TORCH_WHEEL`、`DCD_TORCHVISION_WHEEL` 明确选择。

psutil 在同一次依赖安装中通过 `--no-binary=psutil` 编译，需要 C 编译器和 Python 开发头文件（Ubuntu 可安装 `gcc python3-dev`）。不使用脚本时，必须同时提供两份本地 wheel 和该参数；extra 不自动扫描 wheel 目录。下面假定每个包只有一个匹配文件：

```bash
python3 -m pip install --no-build-isolation \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple --no-binary=psutil \
  "$HOME"/wheels/torch-*.whl "$HOME"/wheels/torchvision-*.whl \
  'data-collect-dag[yolo-arm] @ git+https://github.com/permanentchange/DataCollectDAG.git@master'
```

### 验证与更新

```bash
data_collect_dag --version
data_collect_dag --help
data_collect_dag init ~/data_collect_config --car-id sa4
data_collect_dag inspect --config ~/data_collect_config/cfg.yaml
```

升级时重新运行所选安装命令并添加 `--upgrade --upgrade-strategy only-if-needed`。同版本的新提交可能不会触发 VCS 重装；确认依赖已满足后，可用 `--force-reinstall --no-deps` 仅重装项目。升级后重启采集进程；已导出的配置需单独维护。

若 `init --car-id` 报未知车辆，以当前安装包内的模板列表为准。先在运行采集程序的同一 Python 环境核验版本和安装位置：

```bash
python3 -m data_collect_dag --version
python3 -m pip show data-collect-dag
```

确认已有依赖满足要求后，可仅更新项目包，再在新目录验证所需车型：

```bash
python3 -m pip install --upgrade --no-deps --no-build-isolation \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple \
  'git+https://github.com/permanentchange/DataCollectDAG.git@master'
python3 -m data_collect_dag --version
python3 -m data_collect_dag init ~/data_collect_config_sa15 --car-id sa15
python3 -m data_collect_dag inspect --config ~/data_collect_config_sa15/cfg.yaml
```

车辆标定模板的增删和更新随新版本交付；已安装的旧包不会因仓库更新自动获得新标定。

### 构建与手动发布 whl

在准备发布的 master checkout 中，同步修改 `setup.cfg` 和 `src/data_collect_dag/__init__.py` 的版本号，使用未发布过的版本及对应标签，再构建：

```bash
python3 -m pip wheel --no-deps --no-build-isolation --wheel-dir dist .
```

在独立的 Python 3.8 环境安装生成的 whl，验证 `--version`、`init`、`inspect` 和模板完整性后，手动在 GitHub Releases 选择对应版本标签、填写简短说明并上传该 whl。下载后按方式 2 安装。发布不应覆盖已有版本或移动已有标签；构建不会自动上传附件。

## 配置初始化与检查

`init DIR [--car-id CAR_ID] [--force]` 导出所有 demo YAML、所选车辆标定及空 `models/` 目录。车辆 ID 不区分大小写；省略时导出全部可用标定并选择 SA4，未知 ID 在写入前报错，列出可选值、当前模板版本及安装更新提示。

```bash
data_collect_dag init ~/data_collect_config --car-id sa4
data_collect_dag inspect --config ~/data_collect_config/cfg.yaml --pipeline fps_undist_nomotion
```

无相机车辆可正常导出空 `images` 和雷达标定。选择车型只切换标定引用，demo pipeline 仍按原模板导出，须按实际硬件调整 topic、主帧、同步及保存节点；初始化和静态检查通过不代表相机采集流程能在无相机车辆运行。

标定和 demo 模型引用转换为绝对路径，输出设置保留原值。模板重名时须加 `--force`，它覆盖模板文件，保留无关文件、其他车辆标定和权重。覆盖前自行保留配置改动；移动导出目录后需更新绝对引用。

`inspect` 静态验证整个配置，再显示总览或指定 pipeline 的节点、边和参数；未选 pipeline 的配置错误也会失败。它不导入运行时、不读取标定或模型、不连接 ROS、不创建输出；通过检查不代表 topic、消息包、标定、模型或 CUDA 已就绪。

## 启动与控制

先运行 ROS Master，并在启动和控制终端 source ROS 及自定义消息工作空间。以下使用导出的配置：

```bash
# 前台启动，默认 pipeline 为 init：
data_collect_dag run launch --config ~/data_collect_config/cfg.yaml
# 或后台采集：
data_collect_dag run launch --config ~/data_collect_config/cfg.yaml --pipeline fps_undist_nomotion --background
# 在另一个终端控制已有实例：
data_collect_dag run start fps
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

本机同一完整 ROS 节点名只允许一个实例，`IDLE` 时仍持锁；相对名称使用 `ROS_NAMESPACE`。多实例须使用不同节点名和独立的控制／状态 topic。后台日志追加至 `<output.root_dir>/background.log`，PID 只表示进程已创建，初始化结果须查日志及状态。SIGINT、SIGTERM 和外部 ROS 关闭均触发收尾；已接纳的写入可能延迟退出。

### Demo pipeline

| `demo/cfg.yaml` 中的 pipeline | 行为 | 推理依赖 |
| --- | --- | --- |
| `init` | 预检查、同步，活动 2 秒，不保存 | 无 |
| `fps` | 1 FPS，五路去畸变图像、运动补偿点云 | 无 |
| `fps_undist` | 1 FPS，五路原图、运动补偿点云 | 无 |
| `fps_undist_nomotion` | 1 FPS，五路原图、静态变换点云 | 无 |
| `fps_with_yolo` | YOLO 筛选后保存去畸变图像及运动补偿点云 | YOLO |
| `compare_motion` | 去畸变图像，补偿／未补偿点云分别写入两个数据集 | 无 |

五个保存 pipeline 的活动时长上限为 6000 秒，均先按车速筛选再限频：绝对速度低于 0.01 m/s，或主帧前 500 ms 内无有效状态时跳过。`init` 预检查车速 topic，但停车仍同步。预检查窗口为 600000 ms；`fps_undist_nomotion` 检查五相机、五雷达和 `/iccp_status`，其他 pipeline 共检查 15 路。全局配置的消息类型均须可解析，包括 `vcu_msgs/ICCPStatus`。

默认标定为 `demo/calibration/sa4/cali.json`。`fps_with_yolo` 另需 `demo/models/yolo26m.pt` 和 YOLO extra，示例 `device: gpu` 需要 CUDA。配置不会热加载；修改后重启。仓库内相对路径以当前工作目录为准，通常从仓库根目录启动。

### 连续采集与 Custom nuScenes

[正式模板](demo/custom_nuscenes.yaml) 在线采集完整的五相机／五雷达组和连续定位，保存原始图像及雷达字段，离线导出时进行运动补偿与融合。其速度阈值为 0，允许停车，但仍需要有效车速。

[回放模板](demo/custom_nuscenes_test.yaml) 使用 `speed_source: null` 关闭车速门控，只要求五相机、五雷达和 `/localization`，预检查 5 秒，输出到 `~/DATA_COLLECT_TEST`；仍保留 100 GB 容量上限和最低空闲空间要求。先启动 bag 播放，再运行采集。以下导出和查看命令需源码 checkout：

```bash
data_collect_dag run launch --config demo/custom_nuscenes_test.yaml --pipeline custom_nuscenes_raw
# 另一个终端提交停止请求：
data_collect_dag run stop
# 确认会话成功结束后，将 RAW_SESSION 替换为实际会话目录：
python3 tools/nuscenes/export.py RAW_SESSION --config demo/custom_nuscenes_test.yaml -o DELIVERY_DIR
python3 tools/nuscenes/viewer.py DELIVERY_DIR -o DELIVERY_DIR_viewer --open
```

导出要求已关闭片段及新输出路径；图像仅硬链接，须与原始数据位于同一文件系统。预览直接打开 HTML，JPEG 通过相对路径引用，移动时保持交付与预览目录的相对位置。配置、同步和队列见 [运行参考](docs/architecture.md#连续原始采集)，导出和查看参数见 [工具指南](tools/README.md)。

## 输出与清理

会话目录为 `<output.root_dir>/<session_id>/`，正常停止写入 `saved_samples.json` 和 `session_summary.json`。Xtreme1 保存节点输出 JPEG、PCD、相机 JSON；连续采集输出完整媒体组、索引及定位 CSV。setup 失败、异常退出或写入错误可能留下不完整结果，文件格式和计数语义见 [数据与文件](docs/architecture.md#4-数据与文件)。

`output.disk_storage_limit_GB` 限制输出目录普通文件逻辑大小，`disk_storage_need_GB` 限制会话启动时最低空闲空间，均为十进制 GB；省略、`null` 或 0 关闭对应检查。运行中达到容量上限会收尾为 `FAILED`，在途写入可能造成超额。

停止采集后清理：

```bash
data_collect_dag clean --config ~/data_collect_config/cfg.yaml --keep-days 2
```

按会话目录名的本地日期保留天数：0 删除全部合法会话目录，1 保留今天，2 保留今天及昨天；正数保留未来日期。无关目录、文件和符号链接保留，删除失败返回非零。

## 工具与开发

[工具指南](tools/README.md) 维护仓库专用的点云查看、投影、数据集处理、标定转换、ROS 诊断、Jetson 监测及 Custom nuScenes 工具；它们不属于安装后的 CLI，也不由 `init` 导出。

```bash
python3 tools/toolkit.py --help
python3 tools/toolkit.py dataset check DATASET_ROOT
PYTHONPATH=src /usr/bin/python3 -m pytest tests/unit -q
PYTHONPATH=src /usr/bin/python3 -m pytest tests/functional -q
```

测试需要 `dev` extra；部分工具测试另需 Plotly、tqdm。真实 ROS 集成测试使用隔离 Master 和标准消息：

```bash
source /opt/ros/noetic/setup.bash
PYTHONPATH=src DCD_TEST_REAL_ROS=1 /usr/bin/python3 -m pytest tests/functional/test_ros_cli_integration.py -q
```

TCPROS 还需系统 ROS Python 依赖（含 `netifaces`）。开发约束见 [AGENTS.md](AGENTS.md)，配置与节点参考见 [运行架构](docs/architecture.md)。
