# 仓库工具指南

工具从源码 checkout 运行，使用 Python 3.8 和项目基础依赖；安装步骤见 [README](../README.md#安装)。工具入口不随 whl 安装，也不由 `data_collect_dag init` 导出。

```bash
python3 tools/toolkit.py --help
python3 tools/toolkit.py cloud --help
python3 tools/toolkit.py dataset split --help
```

通用入口为 `tools/toolkit.py`，共享实现位于 `tools/lib/`；Custom nuScenes 使用独立入口。参数放在叶子命令之后。帮助不加载 ROS、Plotly、Open3D 或 Ultralytics 后端；运行时按需加载：`cloud view` 需要 Plotly，压缩 PCD 需要 Open3D，YOLO 需要推理环境及本地模型，ROS 工具需要 source Noetic，Jetson 采样需要 `tegrastats`。基础安装不增加这些依赖。

可在选定解释器中用 `python3 -m pip install plotly` 安装点云 HTML 依赖，压缩 PCD 另装 `open3d`；使用适合 Python 3.8 和目标平台的发行包。Custom nuScenes 预览使用 NumPy、Pillow、OpenCV 及浏览器原生 Canvas，不需要 Plotly。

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
| `ros sync`、`ros record` | `sync_check.py`、`rosrecord_topic_needed.sh` | 时间戳检查、录包 |
| `ros camera-reset` | `reset_camera.sh` | 重启相机节点 |
| `monitor jetson`、`monitor report` | `orin_monitor.py`、`toolkit.py` | 性能采样、离线汇总 |

共 16 个通用叶子命令。另有 `batch_cali_parser.sh` 批量转换，以及下文两个 Custom nuScenes 入口。各入口支持 `--help`；Python 脚本与通用命令参数相同，shell 包装使用 PATH 上的 `python3`。

成功返回 0，参数错误通常返回 2，通用入口捕获的操作错误返回 1；`ros record` 透传录包子进程结果。下文大写路径和 `TIMESTAMP` 为占位符，后者为不含扩展名的帧文件名。

## Custom nuScenes 导出

使用 [采集模板](../demo/custom_nuscenes.yaml) 或 [回放模板](../demo/custom_nuscenes_test.yaml) 完成并停止会话后，单独执行：

```bash
python3 tools/nuscenes/export.py RAW_SESSION --config demo/custom_nuscenes.yaml -o DELIVERY_DIR
python3 tools/nuscenes/export.py RAW_SESSION --config demo/custom_nuscenes.yaml -o DELIVERY_DIR --dry-run
```

| 参数 | 说明 |
| --- | --- |
| `source` | 会话目录或其 `raw_recordings` 目录，不是单个内部 recording |
| `--config PATH` | 必填，须包含录制时的 raw pipeline；回放数据可使用回放模板 |
| `-o`、`--output DIR` | 必填，新的交付目录 |
| `--dry-run` | 读取、匹配并执行补偿检查，不创建输出 |
| `--camera-map OLD=NEW` | 可重复，按录制时的相机存储名称重命名 |
| `--lidar-name NAME` | 融合雷达目录及 channel 名，默认 `LIDAR` |

采集在 `ros.topics.<key>` 下用 `topic` 指定 ROS 来源、`sensor_name` 指定存储名称；未填名称时使用 key。名称不推断安装方向，须与车辆接线及标定核对。当前格式的完整组位于 `<recording>/frames/<frame_token>/`，包含 `frame.json`、全部 `images/<sensor_name>.jpg` 和 `lidars/<sensor_name>.npz`，组索引为 `index.jsonl`，连续定位为 `odom.csv`。详细结构见 [运行参考](../docs/architecture.md#连续原始采集)。

支持五相机或七相机、五雷达。相机默认保留录制名称，融合点云使用 `samples/LIDAR/`。重命名同时作用于目录和 `sensor.json` 的 `channel`：

```bash
python3 tools/nuscenes/export.py RAW_SESSION --config demo/custom_nuscenes.yaml -o DELIVERY_DIR \
  --camera-map CAM_FRONT_WIDE=FRONT_CAMERA --lidar-name LIDAR_FUSED
```

未指定的相机保留原名；最终相机和融合雷达名称须唯一，且为非空单层目录名。录制快照保存媒体名称、topic、同步规则及标定，后续配置编辑不修改已录制组。导出按组读取已选媒体，不跨组重新匹配。

五路点云通过位置插值、四元数 SLERP 补偿至参考源时刻的 `base_link`。逐点时间来自 `timestamp` 字段，识别秒／纳秒量级；缺失媒体、点时间、位姿覆盖或跨位姿段会排除候选，报告保留其索引。非有限 XYZ 和无效点时间只从派生融合点云移除，原始 NPZ 不变；任一路无有效点也排除候选。在线媒体齐全不保证位姿足以导出。

交付包括七张 JSON 数组表：`recording`、`scene`、`sensor`、`calibrated_sensor`、`sample`、`sample_data`、`ego_pose`，以及 `samples/<channel>/` 媒体。每个 recording 对应一个 scene。相机保留自己的观测时间；融合点云为二进制 PCD，坐标为参考时刻 `base_link`。位姿对应各观测时刻，四元数为 wxyz；相机外参转换为 sensor-to-base，内参按保存分辨率缩放，宽高比变化拒绝导出；`equidistant` 对应 `opencv_fisheye`。原始雷达和连续 CSV 留在采集目录。

输入片段须全部关闭。输出目录、同名 `.partial` 目录及 `.report.json` 旁路报告均须不存在。图像只硬链接，要求同一文件系统，无复制回退。转换先写 `.partial`，完成后重命名为交付目录，再写旁路报告；失败可能留下临时目录，报告写入失败也可能留下已完成交付。报告包含相机 profile、候选／保存数和排除原因；相同录制重复导出的 token 稳定，重命名不改变 token。

## Custom nuScenes 离线查看器

```bash
python3 tools/nuscenes/viewer.py DELIVERY_DIR -o DELIVERY_DIR_viewer --open
```

只需交付包的七张 JSON 表及媒体，不需要采集配置、原始 recording 或 ROS。生成后直接打开 `index.html`，使用支持 Canvas 和 `DecompressionStream` 的现代 Chrome／Edge，无需 HTTP 服务或网络。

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
| `--open` | 完成后打开浏览器 |

逐帧生成 `assets/<sample-token>/bev.png` 和 gzip/base64 点数组脚本 `projection.js`，最后写 `index.html`；拒绝已有输出，失败可能留下资产而没有入口。JPEG 仍通过相对路径引用交付目录，移动时必须保持两目录相对位置。

页面左侧 BEV、右侧所选相机，下方原图缩略图；支持 recording／帧切换、缩放和平移。原图始终为不透明底图，投影是独立透明 Canvas 层，初始不透明度 50%。XYZ 范围为融合 `base_link` 坐标的闭区间，点径保持 CSS 像素、不随缩放改变。无效范围保留上次有效设置；有效范围没有点时显示原图及零计数。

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
bash tools/batch_cali_parser.sh --input-root /path/to/argus --output-root /tmp/calibration --python /usr/bin/python3 sa4 SA5
```

单车输入需要 `freespace/freespace.yaml` 及 `lidar.aux_lidar_calib_file` 指定的雷达文件，`camera/*.yaml` 可选。相机目录不存在或目录内没有 `*.yaml` 时，输出 `"images": {}`，正常保存雷达标定并打印相机数 0；相机路径为普通文件、已有相机 YAML 内容错误或 topic 重复时仍报错。雷达配置及引用文件仍须通过校验，不回退到其他 freespace 配置路径。

`-o/--output` 默认 `VEHICLE_DIR/cali.json`，`--indent` 默认 2；全部标定解析成功后创建父目录并覆盖同名 JSON，保留 `images/pointclouds` 结构，浮点保留八位小数，打印相机／雷达数。解析失败不创建输出目录、不修改已有输出；写入阶段失败可能留下目录或不完整 JSON。

### 批量标定转换

| 参数 | 默认／行为 |
| --- | --- |
| `CAR_ID ...` | 大小写不敏感的 SA 加正整数，默认 SA1、SA3–SA16、SA20–SA29 |
| `-i`、`--input-root DIR` | checkout 的相邻 `argus` 目录 |
| `-o`、`--output-root DIR` | checkout 的 `demo/calibration` |
| `--python PATH` | python3 |
| `--dry-run` | 检查来源目录及 freespace 文件并打印命令，不运行 Python、不写输出 |

来源子目录使用大写车辆名，输出为 `<output-root>/<小写 car-id>/cali.json`；相对路径按调用者工作目录解析。默认车辆列表是转换目标，不代表随包已有标定。覆盖已有输出，保留无关文件；逐车失败继续，最终有失败返回 1，参数错误返回 2。预演不检查标定内容及依赖。

## ROS 工具

须 source ROS；默认配置为 checkout 的 `demo/cfg.yaml`。这些工具不发送 pipeline 控制命令。

### ros sync

```bash
python3 tools/toolkit.py ros sync --config demo/cfg.yaml --duration 5 --json sync.json
python3 tools/toolkit.py ros sync --bag sensors.bag --max-offset-ms 50
```

| 参数 | 默认／行为 |
| --- | --- |
| `--config PATH` | 验证配置，即使传入 topic 覆盖也读取 |
| `--img-topics TOPIC ...`、`--pcd-topics TOPIC ...` | 分别替换对应 role 的完整列表 |
| `--main-topic TOPIC` | 参考 topic，默认 `/rslidar_points` |
| `--bag PATH` | 单遍读 bag，需要 rosbag 和消息定义，无需在线 Master |
| `--duration SEC` | 在线时长，默认 5，须正有限数；不限制 bag 读取 |
| `--json PATH` | 另存 JSON |
| `--max-offset-ms N` | 非负有限阈值；偏移超限或缺少比较数据时失败 |

对每个参考 header.stamp 选择各传感器最近时间戳，报告计数、估算频率、绝对偏移 min/median/nearest-rank P95/max 及有符号均值，符号为传感器减参考；缺数据为 n/a。文件、依赖及 ROS 错误也可导致非零退出。

### ros record

```bash
python3 tools/toolkit.py ros record --config demo/cfg.yaml -o sensors.bag --dry-run
```

默认录制配置中全部 topic（demo 包含 `/iccp_status`）；`--topics TOPIC ...` 覆盖列表。`-o/--output` 默认 `sensor_data.bag`，传给 `rosbag record -O`；`--split-duration` 默认 60 秒，须正有限数，分段文件名由 rosbag 生成。`--dry-run` 只打印命令；实际执行前台等待，Ctrl+C 结束并返回子进程结果。

### ros camera-reset

```bash
python3 tools/toolkit.py ros camera-reset --dry-run
```

`--nodes NODE ...` 默认 `/plan3a_stream_node`、`/miivii_gmsl_camera_node`；不存在的节点跳过，停止超时则不启动替代进程。`--launch-package/--launch-file` 默认 `miivii_gmsl_camera/data_collect.launch`；`--log-file` 默认 `/tmp/data_collect.launch.log`，追加写入。launch 使用独立会话，打印 PID 和日志路径，仍需检查 topic 确认就绪。`--dry-run` 不操作节点。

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
PYTHONPATH=src /usr/bin/python3 -m pytest tests/unit/test_toolkit.py tests/unit/test_projection_diagnostics.py tests/unit/test_cali_parser.py tests/unit/test_sync_check.py -q
PYTHONPATH=src /usr/bin/python3 -m pytest tests/unit/test_nuscenes_viewer.py tests/unit/test_raw_data.py tests/functional/test_nuscenes_collection.py -q
```

测试使用小型数据集、假推理结果、时间戳和模拟生产者，不执行实车相机重启或录包，也不证明 Jetson 硬件测量精度。完整测试方式见 [README](../README.md#工具与开发)。
