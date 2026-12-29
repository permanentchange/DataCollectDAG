# 仓库工具指南

本页包含源码工具和已安装 CLI 工具。按 [README 的安装步骤](../README.md#安装) 准备 `~/venvs/dcd`，并在运行源码工具前激活环境。已安装的 ROS 诊断、录包、RAW Session 统计和 RAW 导出命令可从任意目录运行；其他工具仍通过源码 checkout 使用。

```bash
source "$HOME/venvs/dcd/bin/activate"
python3 tools/toolkit.py --help
python3 tools/toolkit.py cloud --help
python3 tools/toolkit.py dataset split --help
```

通用源码入口为 `tools/toolkit.py`，共享实现位于 `tools/lib/`。Custom nuScenes 离线查看器使用独立入口；RAW Session 统计和导出分别使用已安装 CLI 的 `data_collect_dag tools stats`、`data_collect_dag tools export`。参数放在叶子命令之后。帮助按基础环境运行，ROS、Plotly、Open3D 和 Ultralytics 后端在使用时加载。`cloud view` 需要 Plotly，读取压缩 PCD 需要 Open3D，YOLO 需要推理环境及本地模型，ROS 工具需要加载 Humble，Jetson 采样需要 `tegrastats`。

在已激活的环境中，使用 `python3 -m pip install --index-url https://pypi.tuna.tsinghua.edu.cn/simple plotly` 按需安装点云 HTML 依赖。压缩 PCD 另装 `open3d`。Custom nuScenes 预览使用 NumPy、Pillow、OpenCV 及浏览器原生 Canvas，不需要 Plotly。

## 命令索引

| 通用命令 | 等价脚本（相对 tools/） | 用途 |
| --- | --- | --- |
| `cloud view` | `pcd_viewer.py` | 点云交互 HTML |
| `cloud bev` | `pcd2bev.py` | 最大高度 BEV |
| `cloud project` | `visualize_pointcloud_projection.py` | Xtreme1 点云投影 |
| `dataset check`、`dataset select` | `toolkit.py` | 校验、按目标数量筛选完整帧 |
| `dataset merge`、`dataset split` | `xtreme1/merge.py`、`xtreme1/split.py` | 合并、拆分 |
| `dataset archive` | `create_data_for_labeling.sh` | 标注 ZIP |
| `yolo filter`、`yolo frames` | `yolo_filter.py`、`xtreme1/yolo_filter2frame_list.py` | 检测筛选、汇总帧计数 |
| `calibration convert` | `cali_parser.py` | 单车标定转换 |
| `monitor jetson`、`monitor report` | `orin_monitor.py`、`toolkit.py` | 性能采样、离线汇总 |

共 13 个通用叶子命令。另有 `batch_cali_parser.sh` 批量转换，以及下文 Custom nuScenes 离线查看器。RAW 导出是安装后的 CLI 子命令，见下文。各入口支持 `--help`；Python 脚本与通用命令参数相同，shell 包装使用 PATH 上的 `python3`。

成功返回 0，参数错误通常返回 2，通用入口捕获的操作错误返回 1。下文大写路径和 `TIMESTAMP` 为占位符，后者为不含扩展名的帧文件名。

## RAW Session 统计

使用已安装的 CLI 从任意目录汇总某个 Session 下的所有 Recording；不需要源码 checkout、ROS 节点或采集配置：

```bash
data_collect_dag tools stats ~/DATA_COLLECT/SESSION_ID
data_collect_dag tools stats ~/DATA_COLLECT/SESSION_ID --frame-gap-ms 150 --pose-gap-ms 100
data_collect_dag tools stats ~/DATA_COLLECT/SESSION_ID --json session_stats.json
data_collect_dag tools stats ~/DATA_COLLECT/SESSION_ID --summary-only
```

位置参数可以是 Session 目录，也可以是其 `raw_recordings/` 目录。

| 参数 | 说明 |
| --- | --- |
| `source` | Session 目录或其 `raw_recordings` 目录 |
| `--frame-gap-ms MS` | 统计主帧相邻源时间间隔严格大于阈值的次数；不指定时只输出间隔分布 |
| `--pose-gap-ms MS` | 统计定位相邻源时间间隔严格大于阈值的次数；不指定时只输出间隔分布 |
| `--json PATH` | 写入完整 JSON 报告，包含逐段统计和警告；目标必须是新路径，且不能位于 `raw_recordings/` 内 |
| `--summary-only` | 省略逐 Recording 明细表 |

报告包括 Recording 数量、关闭／未完成／达标数量、结束原因分布、保存组与索引条数、定位 CSV 条数、累计连续录制时长、首末时间跨度、片段间空档、每段持续时间、主帧／定位平均频率，以及主帧和定位时间间隔的 min/mean/p50/p95/p99/max、重复和回退计数。各段分别计算间隔，不把片段边界当作帧间隔。保存计数与索引条数、定位计数与 CSV 行数不一致时会给出警告。

`continuous_sum` 是各 Recording 首末主帧时间差之和；`wall_span` 是整个 Session 最早起点到最晚终点的跨度，两者不同。间隔阈值由命令参数指定，只用于统计，不会读取或修改采集配置，也不代表自动判定数据质量。统计过程只读 manifest.json、recordings.jsonl、各 recording 的 recording_meta.json、index.jsonl 和 odom.csv。

## Custom nuScenes 导出

导出命令属于安装后的 CLI，可从任意工作目录运行，不需要源码 checkout，也不需要启动 ROS 节点。

`--mode {raw,nus}` 显式选择输入格式，默认 `raw`，不自动识别或回退。`raw` 从采集数据生成交付，`nus` 从已有交付目录重命名并输出新交付，见 [已有交付目录重新命名](#已有交付目录重新命名)。

使用 [统一模板](../demo/cfg.yaml) 的 `x2`、`x2_v2` 或 `x2_v2_lidar_only` pipeline 完成并停止会话后，`raw` 模式使用会话保存的 manifest 和标定导出，支持整个 Session 或单个 Recording：

```bash
# 从整个 Session 中已关闭且无错误的 Recording 筛选完整连续 scene
data_collect_dag tools export ~/DATA_COLLECT/SESSION_ID -o ~/DATA_COLLECT/SESSION_ID_nuscenes

# 只导出某一个 Recording
data_collect_dag tools export \
  ~/DATA_COLLECT/SESSION_ID/raw_recordings/RECORDING_ID \
  -o ~/DATA_COLLECT/SESSION_ID_RECORDING_ID_nuscenes

# 先检查，不创建交付目录
data_collect_dag tools export \
  ~/DATA_COLLECT/SESSION_ID/raw_recordings/RECORDING_ID \
  -o ~/DATA_COLLECT/SESSION_ID_RECORDING_ID_nuscenes --dry-run
```

也可以把 `raw_recordings/` 目录本身作为整个 Session 的输入。单个 Recording 的媒体、索引和定位文件位于该目录内，但导出器会自动从其父目录读取 Session 级的 `manifest.json` 和 `calibration.json`。

| 参数 | 说明 |
| --- | --- |
| `--mode {raw,nus}` | 默认 `raw`；`nus` 读取已有 Custom nuScenes 交付目录 |
| `source` | `raw`：Session、`raw_recordings/` 或单个 Recording；`nus`：包含七张 JSON 表及媒体的交付目录 |
| `-o`、`--output DIR` | 必填，新的交付目录；`raw` 须位于 `raw_recordings/` 之外，含相机时须与原图同一文件系统；`nus` 须位于源交付目录之外，且与全部媒体同一文件系统 |
| `--dry-run` | 完成当前模式的预检，不创建输出；`raw` 还执行匹配及点云处理 |
| `--meets-target-only` | 仅 `raw`：只导出 `meets_target: true` 的 Recording；默认候选为已关闭且无错误的 Recording，最终 scene 仍按连续性筛选 |
| `--camera-map OLD=NEW` | 可重复；`raw` 使用录制时的相机存储名称，`nus` 使用当前交付的相机 channel |
| `--lidar-name NAME` | 融合雷达目录及 channel 名；省略时 `raw` 使用 `LIDAR_FUSED`，`nus` 保留现有名称 |
| `--lidar-calibration PATH` | 仅 `raw`：使用指定 JSON 的全部录制雷达外参，默认读取采集快照 |
| `--lidar-calibration-map KEY=CALIBRATION_TOPIC` | 仅 `raw`，可重复：按逻辑雷达名映射到本次选用的标定 topic |
| `--min-scene-sec SEC` | `raw` 最小交付 scene 源时间跨度，默认 1；可设为 0 |
| `--max-scene-sec SEC` | `raw` 最大 scene 源时间跨度，默认 10，须大于 0 且不小于最小时长 |
| `--max-frame-gap-ms MS` | 相邻有效主帧源时间差超过此值时切段，默认 2000 毫秒，须大于 0 |
| `--max-pose-gap-ms MS` | 定位源时间连续性上限，默认 150，须大于 0 |
| `--pose-padding-ms MS` | 媒体源时间范围两侧需要的定位覆盖，默认 80，可设为 0 |

两个 CLI 导出入口默认向 stderr 输出阶段日志，每 2 秒输出一次当前状态，stdout 仍只有最终 JSON 摘要。日志示例：

```text
export event=progress stage=preflight elapsed_sec=42.0 stage_elapsed_sec=40.0 recording=RECORDING_ID recording_number=1/1 groups=53/1061 valid=50 excluded=3 frame_index=53 sensor=top_lidar operation=motion_compensation operation_elapsed_sec=1.2
```

`stage` 依次包括 prepare（来源及标定检查）、index（读取媒体索引）、preflight（完整预检及点云缓存）、select（连续 scene 筛选）、write（读取缓存并发布媒体及表）和 publish（清理缓存、发布目录及报告）。多 Recording 分别显示进度，正式输出不再读取 RAW 点云或重新补偿；dry-run 到 select 结束。`groups` 是当前 Recording 当前阶段已遍历组数／总数，索引尚未读完时总数显示 `?`；`valid`、`excluded` 为该阶段保留和排除的数量。preflight 的 valid 尚未应用最短 scene 时长筛选，最终交付数量以摘要 saved 为准。`frame_index` 为 RAW 原始帧索引；`sensor`、`operation` 和 operation_elapsed_sec 表示当前传感器、操作及其持续时间，单组处理较慢时仍输出心跳。

event=recording_completed 给出每个 Recording 在该阶段的最终计数，event=completed／failed／interrupted 分别表示正常完成、失败和主动中断。日志不估计剩余时间。`--mode nus` 显示重命名阶段及耗时，不提供逐组进度。Python 的 export_dataset／run_export 默认静默，可选 progress 回调接收状态增量字典（阶段、Recording、组数、传感器及操作），不包含点云或图像数组。

RAW 普通导出先验证来源、标定和目标位置，再在 `<OUTPUT>.partial/.prepared/` 创建本次独占缓存。预检对每组执行一次完整点云处理，写入二进制 PCD 和轻量帧元数据；不把整段点云保留在内存。`write_cached_pcd` 表示写入预检缓存，`publish_cached_pcd` 表示移动已筛选的缓存文件，`link_image` 表示硬链接原图。正式输出不重复计算点云，成功时删除未交付缓存并将 `.partial` 发布为最终目录。缓存不跨调用复用，缓存缺失或读写失败按导出错误处理，不作为坏帧跳过；失败或中断可能保留工作目录，最终目录和报告不会冒充成功结果。

dry-run 执行完整计算和筛选，不创建工作缓存、交付目录或报告，因此仍可能耗时较长。需要分别保存摘要和进度时：

```bash
data_collect_dag tools export RAW_SESSION -o DELIVERY_DIR > export_summary.json 2> export_progress.log
```

以下采集快照、融合和筛选说明均适用于 `raw` 模式。

采集在 `ros.topics.<key>` 下用 `topic` 指定 ROS 来源、`sensor_name` 指定存储名称；未填名称时使用 key。名称不推断安装方向，须与车辆接线及标定核对。当前格式的完整组位于 `<recording>/frames/<frame_token>/`，包含 `frame.json`、全部 `images/<sensor_name>.jpg` 和 `lidars/<sensor_name>.npz`，组索引为 `index.jsonl`，连续定位共享文件为 `raw_recordings/odom.csv`（旧数据仍读取各 Recording 的 `odom.csv`）。详细结构见 [运行参考](../docs/architecture.md#连续原始采集)。

支持零相机、五相机或七相机，均为五雷达。相机默认保留录制名称，融合点云使用 `samples/LIDAR_FUSED/`，`sensor.json` 中对应的 `channel` 为 `LIDAR_FUSED`。重命名同时作用于目录和 `sensor.json` 的 `channel`：

```bash
data_collect_dag tools export RAW_SESSION -o DELIVERY_DIR \
  --camera-map front_ext_camera=FRONT_CAMERA --lidar-name LIDAR_CUSTOM
```

未指定的相机保留原名；最终相机和融合雷达名称须唯一，且为非空单层目录名。录制快照保存媒体名称、topic、各组实际同步关系及标定，后续配置编辑不修改已录制组。导出按组读取已选媒体，不跨组重新匹配。

含相机或声明了 `pose_source` 时，五路点云通过位置插值、四元数 SLERP 补偿至参考源时刻的 `base_link`。逐点时间来自 `timestamp` 字段，识别秒／纳秒量级；缺失雷达媒体、点时间、位姿覆盖或跨位姿段会使融合观测无效，报告保留原因；不会输出少于五路的融合点云。非有限 XYZ 和无效点时间只从派生融合点云移除，原始 NPZ 不变；任一路无有效点也使融合观测无效。相机逐路独立检查，任一相机或融合观测无效时整组排除。在线媒体齐全不保证位姿足以导出。

零相机且未配置定位源时，导出器自动按五路雷达的 sensor-to-base 外参静态融合到 `base_link`，每组生成一个二进制 XYZ PCD；不要求 `odom.csv` 或逐点时间，不执行运动补偿。非有限 XYZ 从派生点云移除，任一路无有效点、文件缺失或损坏会排除该组。已经声明定位源的数据仍要求有效轨迹，不能因轨迹缺失自动回退到静态融合。

标定默认按录制 topic 查找。topic 改名但物理雷达和外参不变时，可重复指定 `--lidar-calibration-map KEY=CALIBRATION_TOPIC`，其中 KEY 为 manifest 中录制的逻辑雷达 key，而非存储目录名。`x2` 和旧版录制通常使用 `top_lidar`；新版 Scope 配置使用 `top_lidar_scope`，虽然 NPZ 存储名仍为 `top_lidar`。例如新 Scope 配置录制的同一物理雷达需要引用旧 topic 标定：

```bash
data_collect_dag tools export RAW_SESSION -o DELIVERY_DIR \
  --lidar-calibration-map top_lidar_scope=/rslidar_points
```

默认映射使用录制快照 `calibration.json` 中的外参；指定 `--lidar-calibration PATH` 时，映射使用该文件的外参，不修改快照或原始媒体，也不自动猜测不同 topic 对应的物理雷达。支持车型及新 RAW 快照的 `pointclouds.<topic>.sensor2base` 条目，也接受 `pointclouds.<topic>` 直接为 4×4 矩阵，只替换本次导出的雷达外参，相机标定仍读取原快照。相机条目须提供互逆的 `sensor2base` 和 `base2sensor`；缺失或无效时在创建交付目录前失败。指定文件须完整覆盖录制的全部雷达，缺失时不回退旧标定。重复或未知逻辑名、缺失目标标定、非有限或非 4×4 齐次矩阵均在创建输出前报错，并提示缺失项。`--camera-map` 仍只重命名相机输出，不改变标定匹配。

例如 SA15 的历史 RAW 点云可以使用核实适用于采集时物理安装的新版标定重新融合：

```bash
data_collect_dag tools export RAW_SESSION -o DELIVERY_DIR \
  --lidar-calibration ~/data_collect_config/calibration/sa15/cali.json
```

该参数同时适用于静态融合和运动补偿；不改变原始时间戳、位姿、相机参数或同步关系。若录制 topic 与新标定 topic 不同，可同时使用 `--lidar-calibration-map`。原 Session 标定快照仍须存在。

标定的双向矩阵字段仅用于采集标定及 RAW 快照；导出交付的表字段、媒体格式、目录结构及报告字段保持固定契约。交付包括七张 JSON 数组表：`recording`、`scene`、`sensor`、`calibrated_sensor`、`sample`、`sample_data`、`ego_pose`，以及 `samples/<channel>/` 媒体。相机保留自己的观测时间；融合点云为二进制 PCD，坐标为参考时刻 `base_link`。位姿对应各观测时刻，四元数为 wxyz；相机外参转换为 sensor-to-base，内参按保存分辨率缩放，单次观测宽高比不符时该观测无效。相机模型输出为 `pinhole`、`rational` 或 `fisheye`（`equidistant` 对应 `fisheye`）。原始雷达和连续 CSV 留在采集目录。

每个保留的 sample 对每个交付通道均有一条 sample_data，统一包含 `token`、`sample_token`、`sensor_token`、`calibrated_sensor_token`、`timestamp_ns`、`ego_pose_token`、`filename`、`valid` 和 `alignment_status`。无效观测使用 `valid: false`，不能获得的字段为 `null`，仍保留已知时间戳、可用标定、位姿及可用 JPEG 文件。融合点云的标定引用和对齐状态均为 `null`；相机对齐状态默认 `unknown`（未独立验证曝光时间和对齐），若相机与融合参考位姿跨连续段则为 `invalid`。只有全部观测无效或参考时间异常的 sample 才被排除。保持 RAW 帧索引不重编号，按实际保留的连续索引范围生成 scene（结束索引不包含在内）；整帧排除处切分，不生成空 scene 或空 recording。若所有候选均不可用，七张表为空数组并报告原因，不表示有效交付。

静态纯雷达交付保留这七张表，但 `calibrated_sensor.json` 和 `ego_pose.json` 为空数组；只有融合雷达的传感器与媒体记录，`ego_pose_token` 显式为 `null`，不生成相机目录或虚构位姿。

Session 模式检查全部 Recording，单段模式仅检查指定目录；输入须已正常关闭且无媒体写入错误。默认交付 1～10 秒的完整有效 scene，不交付部分有效样本。无合格区间时报错并输出排除详情，普通导出可能留下 `.partial` 缓存；dry-run 不落盘。输出及同名 `.partial`、`.report.json` 必须不存在。图片仅硬链接，要求与 RAW 同一文件系统，不静默复制。

| 导出报告字段 | 含义 |
| --- | --- |
| `camera_profile` | `lidar_only`、`five_camera_transition` 或 `seven` |
| `pointcloud_processing` | `static_fusion` 或 `motion_compensated` |
| `pointcloud_frame` | 融合点云坐标系 `base_link` |
| `lidar_calibration_map` | 各录制逻辑雷达名实际使用的标定 topic |
| `lidar_calibration_source` | `session_snapshot`（默认）或 `override`（指定外参文件） |
| `lidar_calibration_path` | 本次读取的雷达标定文件绝对路径 |
| `lidar_calibration_sha256` | 本次读取的雷达标定文件内容 SHA-256 |
| `source_mode` | `session` 表示整段 Session，`recording` 表示单个 Recording |
| `selected_recordings` | 本次选中的 Recording token |
| `meets_target_only` | 是否启用了目标时长筛选 |
| `excluded_recordings` | 被排除的片段及原因：`recording_error` 或 `recording_below_target`（仅启用目标筛选时）、`no_valid_samples`（无可用 sample） |
| `candidates` | 通过片段筛选后待处理的候选组数 |
| `saved` | 实际交付的完整有效 sample 数 |
| `partial_samples` | 兼容字段；当前完整有效 scene 导出为 0 |
| `skipped` | 整帧排除记录；终端显示数量，旁路报告保留明细 |
| `invalid_observations` | 兼容字段；当前无效观测导致整组排除，原因写入 skipped |
| `scenes` | 实际 scene 的索引范围、sample 数、全部观测有效的 sample 数、首末参考时间差（秒）及最大相邻参考时间间隔（毫秒）；终端显示数量 |

dry-run 执行相同的片段筛选和点云处理检查，不创建工作缓存、交付目录及旁路报告；没有满足 min_scene_sec 的 scene 时同样报错。采集片段达标不表示离线导出后仍满足同样的连续时长，转换不跨 Recording 拼接。整组排除后按相邻有效主帧的 max_frame_gap_ms 和定位连续性判断连续区间，再按 max_scene_sec 切分并按 min_scene_sec 筛选。交付前检查 skipped、scene 连续性及实际媒体。

### 已有交付目录重新命名

只有导出的交付目录时，显式使用 `--mode nus`，以当前 `sensor.json` 中的相机 channel 为映射源：

```bash
data_collect_dag tools export DELIVERY_DIR --mode nus -o RENAMED_DELIVERY \
  --camera-map FRONT_CAM=CAM_FRONT \
  --camera-map FRONT_WIDE_CAM=CAM_FRONT_WIDE \
  --lidar-name MY_LIDAR

data_collect_dag tools export DELIVERY_DIR --mode nus -o RENAMED_DELIVERY \
  --camera-map FRONT_CAM=CAM_FRONT --dry-run
```

省略的相机及雷达名称保持原值，可在新交付上再次运行。映射同时应用于所有 Recording，名称允许互换；每个 Recording 内的相机和融合雷达最终名称必须唯一，且为非空单层目录名。未知相机名报错并列出可用名称。`nus` 拒绝 `--meets-target-only`、`--lidar-calibration` 和 `--lidar-calibration-map`。

该模式读取七张 JSON 表，只修改 `sensor.json` 的 `channel` 和 `sample_data.json` 的 `filename`，媒体路径为 `samples/<新名称>/<原文件名>`。其他字段、token、标定、位姿、时间戳、有效性、scene 和行顺序保持不变；其他五张表保留原文件内容。JPEG 和 PCD 均硬链接，不解码、不重新融合，不要求 RAW Session、系统标定或旧旁路报告。重复媒体引用复用同一目标文件，不搬运未引用文件、旧 Viewer 或缓存；新目录可重新生成 Viewer。

写入前校验七表基础结构及引用、媒体路径和文件、名称及目标路径冲突。非空媒体路径必须指向源交付目录内的实际文件，包括无效观测仍保留的媒体；无效观测的空路径保持为空。输出不得与源目录相同、包含源目录或位于源目录内；输出、同名 `.partial` 及 `.report.json` 均须不存在。全部媒体必须与输出位于同一文件系统，硬链接失败不回退复制。

`--dry-run` 执行同样预检，不创建输出。实际操作先写 `.partial`，完成后发布新目录，再写旁路报告；失败可能保留临时目录，报告写入失败也可能留下已完成交付，源目录保持不变。新报告仅记录本次重命名：`source_mode: delivery`、`source_path`、实际 `camera_map`、实际 `lidar_map`、`saved`（sample 数）和 `media_files`（实际链接的媒体路径数）。不生成或复制 RAW 筛选、补偿及排除统计。

## Custom nuScenes 离线查看器

```bash
python3 tools/nuscenes/viewer.py DELIVERY_DIR -o DELIVERY_DIR_viewer --workers 4 --open
```

只需交付包的七张 JSON 表及媒体，不需要采集配置、原始 recording 或 ROS。兼容带 `opencv_` 前缀的旧相机模型名称及 V1.2 模型名称；无效观测不参与投影，对齐状态为 `invalid` 的相机可显示原图但不生成叠加，其他有效视图不受影响。生成后直接打开 `index.html`，使用支持 Canvas 和 `DecompressionStream` 的现代 Chrome／Edge，无需 HTTP 服务或网络。

| 参数 | 含义／默认值 |
| --- | --- |
| `dataset` | 交付目录 |
| `-o`、`--output PATH` | 新预览目录，默认交付目录旁的 `<dataset>_viewer` |
| `--bev-range XMIN XMAX YMIN YMAX` | BEV 平面范围，米；`-20 30 -20 20` |
| `--z-range ZMIN ZMAX` | 仅 BEV 高度过滤，米；`-2 3` |
| `--resolution METERS` | BEV 米／像素；`0.1`，最多 1600 万格 |
| `--pcd-range XMIN XMAX YMIN YMAX ZMIN ZMAX` | HTML 投影初始范围，米；`-50 50 -50 50 -3 5` |
| `--color-by x\|y\|z\|d` | 投影颜色维度，默认三维距离 `d` |
| `--color-range MIN MAX` | 颜色上下限，米；`0 70`，只影响颜色，不过滤点 |
| `--point-size PIXELS` | 初始点径，0.5–8 CSS 像素，默认 `1` |
| `--workers N` | 逐帧预处理线程数，默认 `4`；设为 `1` 使用串行模式。任务按帧并发、结果按原始顺序汇总；同时在途帧数不超过 Worker 数，较大值会增加内存占用 |
| `--open` | 完成后打开浏览器 |

逐帧生成 `assets/<sample-token>/bev.png` 和 gzip/base64 点数组脚本 `projection.js`，默认使用 4 个线程并行处理独立帧，最多仅提交 Worker 数量的在途任务以限制点云内存占用；完成结果按 Recording／帧索引顺序写入 `index.html`。单帧意外异常会显示在该帧错误信息中，不阻止其它帧完成；顶层表、配置或输出 I/O 错误仍会终止生成。拒绝已有输出，失败可能留下资产而没有入口。JPEG 仍通过相对路径引用交付目录，移动时必须保持两目录相对位置。

纯雷达交付只显示 BEV、序列和帧切换，不要求 OpenCV，隐藏相机区域与投影控件。含相机时，页面左侧 BEV、右侧所选相机，下方原图缩略图；支持 recording／帧切换、缩放和平移。原图始终为不透明底图，投影是独立透明 Canvas 层，初始不透明度 50%。XYZ 范围为融合 `base_link` 坐标的闭区间，点径保持 CSS 像素、不随缩放改变。无效范围保留上次有效设置；有效范围没有点时显示原图及零计数。

“全部可投影”统计范围过滤前的有效画内点，“当前范围”统计 XYZ 过滤后点数；两者均不等于缩放视口内可见点数。取消“显示点云投影”查看同一缩放下原图，“重置参数”恢复 CLI 初始范围、点径及 50% 不透明度。参数跨帧保留，刷新后重置，不写回文件。颜色和 BEV 是生成时预设，修改需生成到新目录。

初始范围不裁减存储数据，保留全部有效投影点且不随机抽样。浏览器按需加载，最多缓存两帧解码结果。预览体积及生成时间随点数增长。

每路投影使用自身内参、畸变、外参和观测时刻位姿，执行 `base_L -> odom -> base_C -> camera`。点云已包含扫描运动补偿；观测时间对齐不补偿物体自身运动。支持 `opencv_fisheye`（4 系数）、`opencv_pinhole`（4/5）、`opencv_rational`（8）。相机后方、非有限或原图范围外点被排除。

单路文件、标定、位姿或时间异常显示对应说明，其他可读视图保留；顶层表损坏或输出 I/O 错误终止生成。看不到原图时检查 JPEG 相对路径和页面错误；看不到点时检查范围、点数、开关、不透明度及位姿／标定消息。缺失原图时不单独显示投影；解压错误需检查浏览器支持。

## 点云工具

共享加载器支持 ASCII／二进制 PCD，以及 ASCII／小端二进制 PLY；压缩 PCD 需要 Open3D。加载时移除非有限 XYZ，输入计数为有限点数；不支持的格式和截断数据报错。采样只影响 HTML，不影响 BEV 和投影。

### cloud view

```bash
python3 tools/toolkit.py cloud view cloud.pcd --output-html preview.html --color-mode z
```

| 参数 | 含义／默认值 |
| --- | --- |
| `input` | 点云文件 |
| `--output-html PATH` | 默认同输入路径、后缀改为 `.html`，已有文件覆盖 |
| `--size N`、`--color NAME` | 正数点径 `2.0`，Plotly 色表 `Turbo` |
| `--color-mode x\|y\|z\|d` | 颜色维度，默认 `z` |
| `--xmin`、`--xmax`、`--ymin`、`--ymax` | X/Y 默认各 −50…50 米 |
| `--zmin`、`--zmax`、`--dmin`、`--dmax` | Z／距离边界，默认不限制 |
| `--max-points N`、`--seed N` | 过滤后最多 200000 点；0 为全部；随机种子 0 |
| `--open` | 打开生成页面 |

先过滤再确定性采样，过滤后为空时报错；页面嵌入本地 Plotly JS，离线支持旋转、缩放和坐标拾取，并显示输入／过滤／展示点数。

### cloud bev

```bash
python3 tools/toolkit.py cloud bev cloud.pcd bev.png --res 0.1
```

位置参数为 `input output`。单文件输出为图片；目录输入仅处理直接子级 `*.pcd`，输出 `<stem>_bev.png`。参数 `--xmin/--xmax` 默认 `-20/30`、`--ymin/--ymax` 为 `-20/20`、`--zmin/--zmax` 为 `-2/3` 米，`--res` 为正数 `0.1` 米／像素。每格取最高 Z 映射为灰度，空格为黑。已有图片覆盖；批处理继续处理剩余文件，有失败则返回非零。

### cloud project

```bash
python3 tools/toolkit.py cloud project DATASET_ROOT TIMESTAMP --suffix _check
```

读取 `camera_config/<stem>.json`、`lidar_point_cloud_0/<stem>.pcd` 和 `camera_image_N/<stem>.jpg`。`--pcd-range` 默认 `-10 10 -10 10 0.2 2` 米；`--color-by x|y|z|d` 默认 `d`；`--color-range MIN,MAX` 默认 `0.2,20`，负数写作 `--color-range=-2,3`；`--suffix` 默认空。

按保存内参、`rowMajor` 布局及畸变参数投影：无畸变元数据或 `pinhole` 使用针孔，`equidistant` 使用四个有限系数的鱼眼模型，其他模型报错。输出 `diagnostics/projection/<stem>/camera_N_projected<suffix>.jpg` 及 `projection_report<suffix>.json`；重跑覆盖同名结果。报告记录模型、矩阵、范围、裁剪后统计和缺失图像。保存契约见 [输出格式](../docs/architecture.md#4-数据与文件)。

## 数据集处理

以 `camera_config` 中的 stem 为完整帧索引，所有平面传感器目录的帧集合须一致；忽略 `diagnostics`。缺失／孤立帧、重复 stem、符号链接、嵌套数据目录和合并重名均报错。结构校验不解码图像、点云或标定 JSON。

选择、合并、拆分仅使用硬链接，要求同一文件系统，不复制回退；后续原地修改会影响共享内容。输入输出不能重叠，目标须不存在；拆分允许已有父目录，但目标 `partNN` 须不存在。`--dry-run` 完成索引及静态预检而不创建输出，不能保证实际链接权限；执行失败可能留下部分输出，不自动删除或续传。

| 命令 | 参数及行为 |
| --- | --- |
| `dataset check INPUT [--json PATH]` | 输出 `valid/frames/directories` 报告，失败含 error 并返回非零 |
| `dataset select INPUT OUTPUT --frames PATH [--min-count N] [--dry-run]` | 按非负整数目标数选择整帧，默认门槛 1；未知帧报错，未列出的帧即使门槛为 0 也不选 |
| `dataset merge PART ... -o OUTPUT [--log-interval SEC] [--dry-run]` | 输入目录集合须一致，路径不能重复，帧不能重名；日志间隔默认 5 秒且须为正 |
| `dataset split INPUT OUTPUT [--part-count N] [--workers N] [--dry-run]` | 默认 4 份／8 workers，均正整数；按排序 stem 连续分配，余数先分配，份数多于帧数可产生空份 |
| `dataset archive INPUT ... -o OUTPUT [--dry-run]` | 每个输入生成 `<目录名>.zip`，同名输入或已有 ZIP 拒绝；压缩等级 1，完成后发布，不依赖 7z |

```bash
python3 tools/toolkit.py dataset check DATASET_ROOT --json validation.json
python3 tools/toolkit.py dataset select DATASET_ROOT selected --frames counts.json --min-count 1 --dry-run
python3 tools/toolkit.py dataset select DATASET_ROOT selected --frames counts.json --min-count 1
python3 tools/toolkit.py dataset split selected parts --part-count 4 --workers 8
python3 tools/toolkit.py dataset merge parts/part01 parts/part02 -o merged
python3 tools/toolkit.py dataset archive parts/part01 parts/part02 -o archives
```

ZIP 根直接包含传感器目录，排除 diagnostics；预检不创建目录或归档。

## YOLO 筛选

```bash
python3 tools/toolkit.py yolo filter --model demo/models/yolo26m.pt \
  --input DATASET_ROOT/camera_image_0 --output detections.json --conf 0.3 --device cpu
python3 tools/toolkit.py yolo frames --input detections.json --output counts.json
```

`filter` 必填 `--model/--input/--output`，模型须本地存在；`--conf` 为 `[0,1]`，默认 0.3；`--device` 默认 cpu。递归扫描 jpg/jpeg/png/bmp/webp（忽略大小写），请选择实际相机目录，避免包含诊断图片。仅支持两种分辨率预设，宽／高／面积三个门槛均须通过：

| 类别 | 960×768 最小宽／高／面积 | 640×360 最小宽／高／面积 |
| --- | --- | --- |
| person | 9 / 30 / 270 | 3 / 10 / 30 |
| bicycle | 30 / 18 / 540 | 10 / 6 / 60 |
| motorcycle | 33 / 20 / 650 | 12 / 7 / 80 |
| car | 35 / 25 / 900 | 12 / 9 / 110 |
| bus、truck | 45 / 35 / 1500 | 16 / 12 / 190 |
| cat | 8 / 6 / 50 | 3 / 3 / 9 |
| dog | 12 / 10 / 120 | 4 / 4 / 16 |
| horse | 33 / 26 / 850 | 12 / 9 / 100 |

JSON 为图片记录列表，含 `image/width/height/passed/objects`，object 包含类别、置信度、框、尺寸、面积和 passed。表外类别剔除，无表内目标的图片不写记录；记录可包含未通过尺寸筛选的对象。终端区分 processed、unsupported、failed、qualifying；没有合格目标可成功，没有支持的图片或发生处理错误返回非零。

`frames` 的 `--input PATH [PATH ...]` 和 `--output PATH` 必填，按图片路径 stem 汇总 `objects[].passed`，输出如 `{"123456789": 2, "123456790": 0}`。有记录但无通过对象的帧保留零计数，未出现的帧不加入。输入须属于同一数据集；不同采集的时间戳 stem 不能作为全局身份。两种命令均覆盖已有结果 JSON。

## 标定转换

```bash
python3 tools/toolkit.py calibration convert VEHICLE_DIR -o calibration.json
bash tools/batch_cali_parser.sh --input-root /path/to/argus --output-root /tmp/calibration --python "$HOME/venvs/dcd/bin/python3" sa4 SA5
```

单车仅读取 `usr_param/lidar_extrinsic.json`、`usr_param/localization.yaml` 和可选的 `usr_param/camera/*.yaml`。两份雷达文件都必须存在且有效；不读取车辆根目录的相机目录或 freespace 配置。相机目录缺失或没有 YAML 时输出 `"images": {}`，并打印相机目录及数量；路径类型错误、相机 YAML 内容错误或 topic 重复时报错。

相机和雷达条目统一输出 `sensor2base`、`base2sensor` 两个互逆的 4×4 齐次矩阵，分别把传感器坐标变换到 `base_link` 及反方向。相机源 YAML 的 `base2camera` 用作 `base2sensor`，求逆得到 `sensor2base`；内参、四个畸变系数和分辨率保留，输出模型为 `dist_model: equidistant`。矩阵必须有限、末行为 `[0, 0, 0, 1]` 且可逆。

雷达 JSON 按 `lidars[].id == 0` 找参考雷达，不依赖数组顺序；每路保留实际 `topic`。辅助雷达的 `extrinsic_to_lidar0.t_xyz`（米）及 `q_wxyz` 构成到参考雷达的变换，并保存在输出的 `sensor2lidar0` 中。主雷达到车体的外参读取 `localization.yaml` 的 `extrinsics.sensors.lidar_main`：要求 `extrinsics.schema_version: 2`、`parent_frame: base_link`，`child_frame` 非空且不为 `base_link`；使用 `xyz_m`（米）和 `quaternion_xyzw`（顺序与 JSON 的 `q_wxyz` 不同）。四元数先归一化；主雷达直接使用该变换，辅助雷达按 `T_base_lidar = T_base_lidar0 @ T_lidar0_lidar` 组合，再计算反向矩阵。`child_frame` 为定位配置逻辑坐标系名，不要求等于 ROS `frame_id`。只读取 `lidar_main`，缺失时失败，不使用其它传感器位姿或默认单位矩阵。

JSON 的 `car_id` 用于来源校验：缺失、null 或空字符串时警告并使用车辆目录名；大小写、首尾空白及 SA 编号前导零不影响匹配。非空 ID 不匹配时默认报错；仅在核实标定归属后，可使用 `--allow-car-id-mismatch` 显式接受，仍打印警告并执行外参校验。

`-o/--output` 默认 `VEHICLE_DIR/cali.json`，`--indent` 默认 2；全部解析成功后创建父目录并覆盖 JSON，保留 `images/pointclouds` 结构，浮点保留八位小数。解析失败不创建输出目录、不修改已有输出；写入阶段失败可能留下目录或不完整 JSON。安装后的 `init --car-id CAR_ID --localization PATH` 使用同一定位解析规则重算内置模板的雷达外参，见 [配置初始化与检查](../README.md#配置初始化与检查)。

### 批量标定转换

| 参数 | 默认／行为 |
| --- | --- |
| `CAR_ID ...` | 大小写不敏感的 SA 加正整数，默认 SA1、SA3–SA16、SA20–SA29 |
| `-i`、`--input-root DIR` | checkout 的相邻 `argus` 目录 |
| `-o`、`--output-root DIR` | checkout 的 `demo/calibration` |
| `--python PATH` | python3 |
| `--allow-car-id-mismatch` | 仅在核实标定归属后显式允许新版 JSON 的非空车辆 ID 不匹配，仍打印警告 |
| `--dry-run` | 检查来源目录及两份新版雷达文件是否齐备，并打印命令；不运行 Python、不写输出，不校验 `car_id` 或外参内容 |

来源子目录使用大写车辆名，输出为 `<output-root>/<小写 car-id>/cali.json`；相对路径按调用者工作目录解析。默认车辆列表是转换目标，不代表随包已有标定。覆盖已有输出，保留无关文件；逐车失败继续，最终有失败返回 1，参数错误返回 2。预演不检查标定内容及依赖。

## ROS 工具

安装后使用 `data_collect_dag tools ros timing`、`sync` 和 `record`。参数、报告和 SA9 验收步骤见 [ROS 工具使用说明](../docs/ros_tools.md)。

### 模拟数据源

在单独终端启动模拟 ROS2 消息发布，用同一配置和 DDS 域启动采集。实车 demo 使用车辆自定义消息，运行前须加载车辆工作空间；如仅有标准 Humble 消息，可在测试配置中将 NMEA 改为 `nmea_msgs/msg/Sentence`（需安装 `ros-humble-nmea-msgs`）、定位改为 `nav_msgs/msg/Odometry`、车速改为 `nav_msgs/msg/Odometry`（`speed_field: twist.twist.linear.x`、`speed_unit: m/s`）。

```bash
source /opt/ros/humble/setup.bash
source "$HOME/venvs/dcd/bin/activate"
python3 tools/publish_demo.py --config CONFIG --pipeline x2 --full-size
```

Scope 车型使用 `--pipeline x2_v2` 或 `--pipeline x2_v2_lidar_only`，并确保采集端选择相同 pipeline 和匹配的车辆标定。

`--full-size` 使用当前标定分辨率、带纹理的模拟图像和约 8 万主雷达／4 万每路角雷达点。媒体和车速目标 10 Hz，定位目标 140 Hz；使用采集摘要确认实际接收频率。省略全尺寸选项可快速检查通信和保存。

## Jetson 性能监测

```bash
python3 tools/toolkit.py monitor jetson --duration 30s -o monitor.csv
python3 tools/toolkit.py monitor report monitor.csv --json monitor_summary.json
```

`jetson` 参数：`-i/--interval` 默认 1 秒且至少 0.02；`-d/--duration` 接受正数秒或 s/m/h/d 后缀，省略则直到 Ctrl+C；`-o/--output` 默认 `orin_monitor.csv`，重跑覆盖。`--disk`、`--net` 接受逗号分隔设备名，默认自动排除 loop/zram、lo/docker/veth 等；`--quiet` 关闭周期采样输出。

CSV 包含 CPU/GPU/EMC、内存、温度、功耗、磁盘及网络指标，单位以列名为准，缺值为空。生产者读取最多等待 5 秒或剩余运行时长；生产者失败、没有首样本返回非零，退出回收子进程。默认设备自动发现，吞吐量按所选设备汇总。

`report INPUT [--json PATH]` 不需要 Jetson；终端及可选文件输出 `samples/duration_s/metrics`。除 timestamp 外各列统计有限数值的 min/mean/nearest-rank P95/max 及缺值数，duration 为最大 elapsed_s。

## 验证

```bash
source "$HOME/venvs/dcd/bin/activate"
PYTHONPATH=src python3 -m pytest tests/unit/test_toolkit.py tests/unit/test_projection_diagnostics.py tests/unit/test_cali_parser.py -q
PYTHONPATH=src python3 -m pytest tests/unit/test_nuscenes_viewer.py tests/unit/test_raw_data.py tests/functional/test_nuscenes_collection.py -q
```

测试使用小型数据集、假推理结果、时间戳和模拟生产者，不执行实车相机重启或录包，也不证明 Jetson 硬件测量精度。完整测试方式见 [README](../README.md#工具与开发)。


## 双 ROS 环境

已安装的 timing、sync、record 命令依据配置的 ROS 消息类型选择后端。ROS1 使用 .bag 文件或包含 .bag 分片的目录，ROS2 使用含 metadata.yaml 的 bag 目录；bag 诊断需要相应 ROS Python 库。录包的 --output 均为新目录；ROS1 在其中写入 recording*.bag，ROS2 写入 rosbag2。--split-duration 为分片时长，--dry-run 只打印命令、不创建目录。实际运行创建目录后，失败或强制退出可能留下部分录包，工具不会删除残留。RAW Session 的 stats、export 和查看器不依赖采集端 ROS。


### RAW 导出的连续性参数

```bash
data_collect_dag tools export SESSION_DIR -o OUTPUT_DIR \
  --min-scene-sec 1 --max-scene-sec 10 --max-frame-gap-ms 2000 \
  --max-pose-gap-ms 150 --pose-padding-ms 80
```

| 参数 | 默认值 | 含义 |
| --- | ---: | --- |
| `--min-scene-sec` | 1 | 首末有效主帧源时间跨度下限；0 允许检查短段 |
| `--max-scene-sec` | 10 | 首末有效主帧源时间跨度上限，下一帧会严格超过时另起一段 |
| `--max-frame-gap-ms` | 2000 | 相邻有效主帧的最大源时间间隔，单位毫秒，严格超过才切段 |
| `--max-pose-gap-ms` | 150 | 定位插值允许跨越的最大相邻定位间隔 |
| `--pose-padding-ms` | 80 | 媒体源时间范围两侧的定位保护区 |

所有值须有限；最大时长和间隔阈值须为正数，最小时长和保护区可为零，最小时长不得大于最大时长。这些参数只作用于 RAW 导出，不改变采集或 `--mode nus` 重命名行为。

五相机及五雷达必须全部有效，动态观测和点云补偿都必须有定位覆盖；无效帧仅在报告中保留。剔除坏帧后，前后有效主帧仍可属于同一 scene，条件是间隔未超阈值且定位属于同一连续段。定位缺口、坏定位和时钟回退不可跨越，即使主帧间隔小于 2 秒。原始帧索引可缺号，报告的 samples 是实际保留数量。

每个连续区间按源时间顺序贪心切分：下一有效帧会让首末跨度超过 max_scene_sec 时，以该帧开始新 scene；等于上限仍属于当前 scene，边界帧不复用，不跨 Recording 或定位断点拼接。切分后不足 min_scene_sec 的段（包括尾段）排除，在 excluded_scenes 中记录 below_min_scene_sec；不向前均衡或合并尾段。时长按首末有效主帧计算，不按帧数或固定时钟网格推算。`--meets-target-only` 仍只是原始 Recording 的额外选择条件，不能代替最终 scene 验收。
