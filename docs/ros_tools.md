# ROS 时间诊断与原始消息录包

安装 DataCollectDAG 后，从任意目录运行 `data_collect_dag tools ros`。在线诊断、读取 bag 和录包需加载 ROS2 Humble；诊断所选 topic 使用自定义类型时，还需加载相应消息工作空间。在线工具使用当前 `ROS_DOMAIN_ID` 和独立节点，可以在采集程序停止时使用。额外订阅全尺寸图像和点云会占用 DDS、CPU 及内存带宽，排查接收性能时可先只订阅定位或使用录包。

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
  --pipeline raw \
  --duration 30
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

`--compare-clock` 的偏差包含时钟偏移、传输和回调调度；bag 中对应记录端的时刻。配置只说明订阅期望值，不能确认发布端缺帧。仅凭收到的序列也无法区分未发布和链路丢失。

## sync：检查传感器同步关系

```bash
data_collect_dag tools ros sync \
  --config ~/data_collect_config/cfg.yaml \
  --pipeline raw \
  --duration 30

data_collect_dag tools ros sync \
  --config ~/data_collect_config/cfg.yaml \
  --main-topic front_ext_camera \
  --topic front_camera rear_camera top_lidar \
  --duration 20

data_collect_dag tools ros sync \
  --config ~/data_collect_config/cfg.yaml \
  --pipeline raw \
  --bag ~/sensor_data \
  --json sync_report.json
```

与 timing 共用 `--duration`、`--bag`、`--reset-ms` 和 `--json`。手动模式要求 `--main-topic`。用 `--topic` 选择待匹配输入，省略时使用其他配置 topic。`--max-offset-ms MS` 可设定对称窗口，默认 ±50 ms。指定 pipeline 时使用各个 `time_sync` 或 `multi_time_sync` 的参考、闭区间、`nearest`／`latest_before` 策略和必需标记。单路节点可配置非对称窗口。工具从 DAG 上游实际产生的上下文键解析参考，歧义及无法支持的参考链会单列。上游窗口未匹配时，依赖它的下游计入阻塞，另列于下游可尝试的参考帧分母。

偏移为待匹配源时间减参考源时间。匹配率以有效源时间戳为基础。报告同时保留有符号和绝对偏移、超窗口比例、同一源时间戳被重复选中的次数，以及每个主帧的必需同步关系是否全部满足。检测到大幅回退的 topic 会暂停相关时间匹配，避免将重复出现的时间范围混在一起。

统计基于已收集的源时间，是事后可匹配性。在线等待、缓存淘汰、各节点实际运行和拒绝复用观测的策略会影响真实采集；完整组比例只衡量必需的同步关系。具体窗口和位姿门控见 [运行参考](architecture.md#连续原始采集)。

## record：录制原始 ROS 消息

```bash
data_collect_dag tools ros record \
  --config ~/data_collect_config/cfg.yaml \
  --pipeline raw \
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

1. 在与 SA9 采集相同的 DDS 域加载 Humble 和车辆消息工作空间，核对配置中的定位类型与发布端 QoS。使用上述单路 timing 命令观察 30 秒。
2. 对照 JSON 的 `source_thresholds`、`receive_thresholds` 和 `largest_source_intervals`。查看超过 30、60、100 ms 的定位源间隔与接收抖动是否同时出现。再检查整个 pipeline，并对照采集的 `pose_gap` 和各片段结束原因。
3. 录制同一批输入，停止后用 `timing --bag` 比较定位源时间与记录时间间隔，用 `sync --bag` 检查相机、主雷达和角雷达的分层匹配。需要判断发布端是否生成缺失消息时，结合源端日志或计数器。
