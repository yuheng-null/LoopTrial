# 用 LoopTrial 调 CarCheck

**简体中文** · [English](CARCHECK.en.md) · [固件和车上按键](https://github.com/yuheng-null/CarCheck) · [CLI 与 MCP](CLI.zh-CN.md)

先在车上验证方向和相机。LoopTrial 可以和你的 Agent 共用一条连接，看实时值、读取停车画面、下载最近一段行驶记录，或在停车时修改九个参数。**发车、点动和保存到 Flash 均需实体按键。** 配对后电脑可请求停车，车上任意键仍可立即触发停车。 在电脑上取消采集只会中断数据传输。

![CarCheck 的合成串口示例，左图显示板端选中的边界和中点](media/carcheck.png)

图中的 COM 口、轮速、像素和时序来自软件测试。按键、相机、蓝牙、实车动力学和圈速需要另行实测。

## 不接硬件先复核一组记录

按[首页](../README.md)安装 0.4.0。在已激活的虚拟环境里运行以下 PowerShell 命令。

```powershell
$guide = (looptrial resources | ConvertFrom-Json).installed_guide
looptrial review (Join-Path $guide 'evidence\carcheck')
```

这组[样例](../evidence/carcheck/README.md)通过管道连接实际 C 协议处理程序。行驶时 `parameters.speed` 为 65，停车后改到 85，再下载那段记录。所以 `device_state.values.speed` 为 85。用 `review` 离线复算时不需要串口。

## 连接已经烧好 CarCheck 的车

请先确认固件为 **F407VE CC1/1**。LoopTrial 发布附件中带有一个 **F103 Blue Pill** 演示固件，它只供另一套 LT1 台架使用，切勿刷到 F407 上。

| 连接 | 设备 URI 示例 | 可用操作 |
| --- | --- | --- |
| USART1，PA9 TX、PA10 RX，115200 8N1 | `car://COM7` 或 `car:///dev/ttyUSB0` | 读取，停车且打开 `4 LINK` 页时可临时调参 |
| USART3，PC10 TX、PC11 RX，9600 8N1 | `car://COM7?baud=9600` | 默认只读，配对后可用 BT1 |
| 接在 USART3 的兼容 BLE 串口桥 | `car://ble/BD-BT26` 或 `car://ble/BD-BT26?write=ffe2` | 默认只读，需 FFE0 服务，配对后可用 BT1 |

确认是 3.3 V 逻辑电平，TX 和 RX 交叉，共地。核对核心板是否已有串口桥，避免两路驱动同一引脚。ST-LINK 的 SWD 接口本身不等于这条串口。**车轮落地前拔掉随车拖行的线缆。** 现场若无线链路不稳，可先离线跑车，停下后保持供电再接串口下载。复位、断电或下一次进入行驶状态会丢失上一轮 RAM 记录。

```powershell
$env:LOOPTRIAL_HOME = Join-Path $PWD 'lab'
looptrial devices
looptrial describe car://COM7
looptrial read car://COM7
looptrial studio
```

把 COM7 换成已确认的端口。设备列表只列候选项。工作台中选择同一 URI，后续命令和 MCP 进程都使用同一 `LOOPTRIAL_HOME`。`describe` 给出 `diagnostics`，包含左右编码器累计计数、帧计数、采集错误、帧率、视觉处理耗时、阈值、亮暗差和实际测得的近远宽度。`panel` 里的近远宽度是标定值。`writable` 由板端状态、连接类型和停车条件共同决定。

## 与 CarCheck 0.2 配对

车端编译时生成本地 32 字节密钥。与原固件配套的文件留在 CarCheck 工程的 `local/carcheck.key`。在 **CarCheck 工程根目录** 启动下列命令。用 Studio 时，先在相同环境里启动它，所有客户端共享同一个 `LOOPTRIAL_HOME` 和连接。

```powershell
$env:LOOPTRIAL_HOME = Join-Path $PWD 'lab'
$env:LOOPTRIAL_CAR_KEY = Join-Path $PWD 'local\carcheck.key'
looptrial car-panel car://ble/BD-BT26 inspect
looptrial studio
```

- [BD-BT26 接线与训练步骤](https://github.com/yuheng-null/CarCheck/blob/main/docs/蓝牙调车.md)列出接线、控制项及单位。连接时订阅 FFE1 通知，逐块写 FFE1 或 FFE2。重名广播需指定唯一地址。不要同时开启手机串口助手。
- `radio_authenticated` 表示会话已经认证。BT1 使用带密钥的 BLAKE2s 校验命令和响应，含上电随机数、会话编号和递增序号，不加密遥测。未设置密钥时，9600 和 BLE 仅支持原 CC1 读取。指定密钥后握手失败会报错。切勿把密钥、固件、私有调试文件或密钥头文件放入公开仓库。
- `looptrial car-panel URI inspect` 与 MCP `car_panel` 可查看轮向确认、页面、标定事件、帧龄、十字、圈时和候选速度。`stop` 可请求停车。`lift`、`roll`、`align_page`、`home` 和 `save_page` 切换页面。`align` 立即按当前直道学习。`view` 接受镜像、上下翻转、最小对比度，`wiring` 接受接线位掩码，`pulse` 接受点动千分值，`exposure` 接受毫秒值。只有在确认物理状态后才调整。车轮验证、实测每米计数和停车条件通过后，可在 DRIVE 或 LINK 写九项临时参数。
- 连续训练从 CarCheck 的 `tools/coach.py` 启动，心跳由专用前台进程发送。网页轮询和 MCP 不承担这个任务。训练时保持有人看护，不要切换设备或执行其它读写。车端使用本地计时器限制失联、丢线、偏离和最长运行时间。确认停车后保持供电再取数据。
- 调速和每满 180 秒时会新建一段记录。`last_run` 仅下载末段。配对时 `segment` 指示它是第几段。完整训练时间线由 CarCheck 另存。车上的十字计时只能辅助比较，轮胎是否越线和正式圈时须从外部核实。

## 调一次只改一项

1. 架空双轮，在车上完成左右点动确认。检查画面方向，在直道上执行 `3 ALIGN`，再在平地上用 `6 ROLL` 标定一米。已标定的名义直行速度等于 `speed × 10000 / counts_per_m` 毫米每秒。`speed` 每单位代表每 10 毫秒 0.1 个编码器计数。高于 4000 计数/米时，车上标定会按分辨率缩放仍与出厂计算值一致的整组轮速 P、I 和前馈。手调过其中一项时保留整组设置。标定后重新读回。
2. 先保存基线。停车时可用 `capture` 观察接线与摄像头状态。架空、停车采集缺少行驶样本，轮速误差或中线误差目标会被标作无法验证。
3. 若要临时调整，停车后选择 `4 LINK`，用有线串口执行 `apply`。检查返回的 `verified`。遇到超时或回执损坏，先检查身份并读回。主机不会自动重发写入或用旧值覆盖本地改动。完成后在车上按中键退出 LINK。需要断电保留时在车上选择 `5 SAVE`。
4. 选定同一方向、相同起点和相近电压，手动发车、计圈、停车。下载记录再跑下一轮。备注写明赛道条件、轮胎是否越界、有效圈和人工计时。

```powershell
looptrial run car://COM7 capture --condition samples=30 --condition period_ms=100
looptrial car-image car://COM7
# 仅在核对过基线和轮速量纲后使用合适的数值
looptrial apply car://COM7 steer_p=9
looptrial writes car://COM7
# 在车上完成行驶并停稳，保持供电
$r = looptrial run car://COM7 last_run --constraint fault:le:0 --note "A, clockwise" | ConvertFrom-Json
looptrial review $r.id
looptrial wave $r.id --start 0 --count 10
looptrial car-image car://COM7 --stopped | Set-Content -Encoding utf8 stop.json
```

在工作台也可直接导出复盘 JSON。灰度图完整保留每第 4 行，覆盖视觉算法用到的全部 25 行。红、绿、黄分别是固件选定的左边缘、右边缘、中点。缺失点省略。显示时重复行，右侧只显示阈值分割。导出的 JSON 包含前一帧跟踪状态、当前算法输出、25 组三点标记和这帧使用的全部配置。可用 CarCheck 的 `tools/replay.py` 复算。

## 怎样判读

- `last_run` 每 100 毫秒保留一行，加上停车行，最多覆盖 180 秒。`duration_s` 是记录时长，终点通过时间由场外计时决定。`fault=0` 不能证明完成一圈或轮胎始终在线内。
- `error_p95` 是有引导信息的行驶样本中，绝对中线偏差的第 95 百分位，横坐标统一到 160 像素。十字直行段单独统计。`mae_l`、`mae_r` 是行驶样本的轮速平均绝对误差。存储的是抽样瞬时值，不宜把它们直接积分当作里程。
- `imu=0` 表示缺少陀螺仪，`gyro_z` 的占位零不能用来判断车是否直行。`age` 是当前帧距最近完成处理的时间，无法表示曝光到车轮响应的全链路延迟。
- `compare FIRST SECOND` 拒绝重复下载同一份车载记录，也会检查同一设备、相同动作和面板配置。跑道、方向、电池和外部计时需要自行核对。低速无线下载可能需要几分钟，过程可取消。
- Agent 可调用 `describe`、`read_parameters`、`car_image`、`run_experiment`、`review` 和 `compare`。`apply_parameters` 写九项 RAM 参数，配对的 `car_panel` 还可调整图像、接线和标定。`car_image` 接受 `{"uri":"car://COM7","stopped":true}`。
