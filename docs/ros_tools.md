# ROS 时间诊断与原始消息录包

安装 DataCollectDAG 后，从任意目录运行 `data_collect_dag tools ros`。在线诊断、读取 bag 和录包需加载对应 ROS 环境；诊断所选 topic 使用自定义类型时，还需加载相应消息工作空间。主采集程序不执行输入预检查或输入预热。持续无样本时，可由用户手动运行 timing 检查各路时间，再运行 sync 检查源时间匹配。实际采集仍检查每组媒体同步与写入资源，定位覆盖在导出时检查。

在线工具使用当前 `ROS_DOMAIN_ID` 和独立节点，可以在采集程序停止时使用。额外订阅全尺寸图像和点云会占用 DDS、CPU 及内存带宽，排查接收性能时可先只订阅定位或使用录包。

三个命令都要求 `--config CFG`。用 `--topic TOPIC [TOPIC ...]` 指定配置 key 或 ROS topic 名称，或用 `--pipeline NAME` 从配置选择输入；两者互斥。timing 和 record 省略选择时使用配置中的所有 topic。相对名称和私有名称按采集节点及其命名空间解析。诊断的 QoS 使用配置中的订阅参数；录包使用 rosbag2 的发布端 QoS 适配。

## timing：检查时间连续性

```bash
data_collect_dag tools ros timing \
  --config ~/data_collect_config/cfg.yaml \
  --topic localization \
  --duration 30 \
  --gap-ms 20 30 50 60 100 \
  --json localization_timing.json

data_collect_dag tools ros timing \
  --config ~/data_collect_config/cfg.yaml \
  --pipeline x2 \
  --duration 30

# 确认各传感器与接收端共用 Unix 时基后：
data_collect_dag tools ros timing \
  --config ~/data_collect_config/cfg.yaml \
  --pipeline x2 \
  --duration 120 \
  --compare-clock \
  --json raw_timing_age.json
```

| 参数 | 含义 |
| --- | --- |
| `--duration SEC` | 在线观测时间，默认 10 秒 |
| `--bag DIR` | 从已有 rosbag2 目录读取。与 `--duration` 互斥 |
| `--gap-ms MS [MS ...]` | 分别统计源间隔和接收间隔严格超过各阈值的次数和比例。指定 pipeline 时同时纳入适用于该传感器的媒体连续性阈值及定位间隔阈值 |
| `--reset-ms MS` | 相对该路最近的有效前进时间戳，回退达到此阈值计作重置，默认 1000 ms。更小的回退计作乱序 |
| `--compare-clock` | 已确认源时间与接收侧共用 Unix 时基时，统计接收时间减源时间。明显不属于 Unix 时基的样本单独计数 |
| `--json PATH` | 写入完整 JSON 报告，可同时查看终端摘要 |

标准消息与车速、NMEA 使用采集程序的 `header.stamp` 规则；车辆定位按采集程序的 `igv_msgs/msg/Location.timestamp` 秒、毫秒、微秒、纳秒规则处理。无法解析的源时间计入错误，接收侧统计仍包含该消息。

先按观察顺序检查源时间，再对已计算出的间隔取百分位。源频率为有效正向间隔数除以这些间隔的总时长。重复和乱序帧不推进源时间基准，重置开启新段，无效源时间所在缺口不参与源间隔与频率计算。接收频率使用接收间隔。在线接收间隔使用回调的单调时钟，JSON 中源时间为整数纳秒。离线使用 bag 记录时间和读取顺序。间隔统计包括最小值、平均值、中位数、P95、P99、最大值；没有可用统计量时为 `null` 或终端 `n/a`。

`--compare-clock` 的 Receive minus source（AGE）为接收侧系统时间减消息源时间，包含时钟偏移、采集/发布流水线、传输和回调调度；bag 中对应记录端的时刻。工具只做量级检查，不能证明两个时钟已同步。不同传感器的 AGE 差可用于估计同源时刻观测的到达先后，但不是源时间匹配偏移，也不能直接作为时间戳修正量。接收间隔使用单调时钟，不等于消息 AGE。配置只说明订阅期望值，不能确认发布端缺帧；仅凭收到的序列也无法区分未发布和链路丢失。

## sync：检查传感器同步关系

```bash
data_collect_dag tools ros sync \
  --config ~/data_collect_config/cfg.yaml \
  --pipeline x2 \
  --duration 30

data_collect_dag tools ros sync \
  --config ~/data_collect_config/cfg.yaml \
  --main-topic front_ext_camera \
  --topic front_camera rear_camera top_lidar \
  --duration 20

data_collect_dag tools ros sync \
  --config ~/data_collect_config/cfg.yaml \
  --pipeline x2 \
  --bag ~/sensor_data \
  --json sync_report.json
```

与 timing 共用 `--duration`、`--bag`、`--reset-ms` 和 `--json`。手动模式要求 `--main-topic`。用 `--topic` 选择待匹配输入，省略时使用其他配置 topic。`--max-offset-ms MS` 可设定对称窗口，默认 ±50 ms。指定 pipeline 时使用各个 `time_sync` 或 `multi_time_sync` 的参考、闭区间、`nearest`／`latest_before` 策略和必需标记。单路节点可配置非对称窗口。工具从 DAG 上游实际产生的上下文键解析参考，歧义及无法支持的参考链会单列。上游窗口未匹配时，依赖它的下游计入阻塞，另列于下游可尝试的参考帧分母。

偏移为待匹配源时间减参考源时间。匹配率以有效源时间戳为基础。报告同时保留有符号和绝对偏移、超窗口比例、同一源时间戳被重复选中的次数，以及每个主帧的必需同步关系是否全部满足。检测到大幅回退的 topic 会暂停相关时间匹配，避免将重复出现的时间范围混在一起。

Scope 车型将上述 `--pipeline x2` 改为 `--pipeline x2_v2`，手工指定主雷达时使用 `top_lidar_scope`；纯雷达诊断可直接选 `x2_v2_lidar_only`。

统计基于已收集的源时间，是事后可匹配性。各路在观测窗口起止时收到的时间范围可能不同，少量 unmatched/outside 不一定是窗口内部缺帧。报告的 complete required groups 只统计必需的同步关系，不检查车速、定位覆盖、门控状态、资源容量、实际保存或连续片段长度；`x2` 和 `x2_v2` 的 sync 只订阅图中同步关系涉及的媒体，不因定位缺失而停止诊断。在线等待、缓存淘汰、各节点实际运行和拒绝复用观测的策略会影响真实采集。具体窗口和位姿门控见 [运行参考](architecture.md#连续原始采集)。

## record：录制原始 ROS 消息

```bash
data_collect_dag tools ros record \
  --config ~/data_collect_config/cfg.yaml \
  --pipeline x2 \
  --output sa9_test \
  --split-duration 60

data_collect_dag tools ros record \
  --config ~/data_collect_config/cfg.yaml \
  --topic localization iccp_status \
  --output localization_test \
  --dry-run
```

`--output`（`-o`）指定新的 bag 目录，默认 `sensor_data`。`--split-duration` 为正整数秒，默认 60。`--dry-run` 只解析配置并输出可执行命令，无需加载 ROS。使用 SQLite3 和 rosbag2 录制原始消息，由 rosbag2 适配发布端 QoS。SIGINT 和 SIGTERM 请求子进程正常收尾；结束时验证 `metadata.yaml`、索引文件和消息数。此输出为 rosbag2 目录。需要采集程序产生的媒体、定位 CSV 和索引时，使用 [连续原始采集](architecture.md#连续原始采集)。

## 退出码与 SA9 排查

诊断返回 0 表示观测完成且没有触发已检查的异常，3 表示有需核查结果，包括无数据、选中 topic 的源时间异常、已配置阈值超限或同步缺口。参数解析错误返回 2，配置、依赖、读取和写入失败返回 1；主动中断的诊断尽量输出部分结果并返回 130 或 143。录包在正常收尾且检查通过时返回 0，子进程异常时保留其退出状态。

1. 在与 SA9 采集相同的 DDS 域加载 Humble 和车辆消息工作空间。先用 `ros2 topic info /localization -v` 等命令核对必需输入是否有发布者、消息类型及 QoS；没有发现发布者时优先排查定位服务和 ROS 发现，不靠延长同步超时解决。定位缺失时 `x2` 和 `x2_v2` 仍可保存完整媒体组，导出时需要定位连续覆盖。
2. 暂停其他高负载诊断或停止采集程序，使用 timing 对全部 `x2` 输入建立基准；只有确认共用时基后才加入 --compare-clock。再用 sync 检查实际 DAG 的分层匹配。必要时录制同一批输入，用 timing --bag 和 sync --bag 检查相同时间范围。
3. 按以下表格评估参数，结合完整源时间序列和接收条件，每次尽量只改变一项配置。默认值以 [连续采集参数表](architecture.md#队列写入和观测) 为准。
4. 在实际采集负载下重复验证，检查 session_summary.json 的 performance、skip_reasons、drop_reasons 及 recordings.jsonl 的片段时长、结束原因和 meets_target。基准诊断良好不等于实际写入吞吐满足要求；额外订阅本身会影响负载。需区分 DDS 前缺帧、接收侧丢失、同步缓存问题、门控暂停及写入反压。

定位漏收对照必须在主采集出现 `RUNNING` 后，于另一终端运行下面的命令，诊断完成后再停止采集：

```bash
data_collect_dag tools ros timing \
  --config ~/data_collect_config/cfg.yaml \
  --topic localization --duration 30 --gap-ms 150 \
  --json localization_during_capture.json
```

按 JSON 中 first_source_ns、last_source_ns 截取该 Session 的 `raw_recordings/odom.csv`，比较同一源时间范围的条数和超过 150 ms 的间隔。ROS2 连续定位由 Session 独立进程订阅并写入；手动暂停和媒体反压期间仍保存定位，停止时先排空媒体再关闭定位进程。对照 `session_summary.json` 的定位 received_messages、poses_written、定位队列峰值、pose_process_errors、pose_queue_full 和 pose_write_errors；运行期统计约每秒更新，正常关闭后为最终值。回调耗时、源时间间隔和分发锁等待的含义见 [队列、写入和观测](architecture.md#队列写入和观测)。接收数等于写入数只能证明已接收定位写入完成，不能证明上游每条消息都被接收。

| 诊断指标 | 配置判断 |
| --- | --- |
| Source interval、source_thresholds、largest_source_intervals | 核对源时间缺口，媒体同步参考 max_gap_ms，定位交付连续性由 export 的 --max-pose-gap-ms 判定 |
| Receive interval、receive_thresholds | 接收抖动及 DDS 深度需求；不直接作为源时间断层 |
| Receive minus source / AGE | 在共同时基下估计各路相对到达先后，结合缓存历史和主帧延迟评估 main_frame_delay_ms、wait_timeout_ms |
| Signed ms、Absolute ms | 已匹配观测的源时间偏移及范围；检查各级同步窗口，考虑未匹配观测及相邻周期歧义，不把 AGE 当作同步偏移 |
| reused、blocked、Complete required groups | 识别复用、上游阻塞及媒体组的事后可匹配性，不能替代录制连续性和交付验收 |

在线 `sync_miss/<topic_key>/outside_window` 表示当前缓存没有窗口内候选且最新源时间已到达或越过窗口上界；`history_evicted` 指所需范围可能已被回收，`stream_behind` 或 `no_messages` 则表示等待截止时数据尚不足。它们与事后 sync 的 outside 含义不完全相同。延长等待预算不能直接消除 outside_window，需结合源时间偏移、输入顺序和缓存覆盖判断。`pose_timeout` 与 `pose_gap` 分别需要检查定位覆盖是否及时和覆盖范围内的相邻源时间间隔。


## 双 ROS 环境

已安装的 timing、sync、record 命令依据配置的 ROS 消息类型选择后端。ROS1 使用 .bag 文件或包含 .bag 分片的目录，ROS2 使用含 metadata.yaml 的 bag 目录；bag 诊断需要相应 ROS Python 库。录包的 --output 均为新目录；ROS1 在其中写入 recording*.bag，ROS2 写入 rosbag2。--split-duration 为分片时长，--dry-run 只打印命令、不创建目录。实际运行创建目录后，失败或强制退出可能留下部分录包，工具不会删除残留。RAW Session 的 stats、export 和查看器不依赖采集端 ROS。

