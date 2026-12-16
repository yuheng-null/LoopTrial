# CarCheck CC1 · Synthetic recording / 合成记录

[中文用法](../../docs/CARCHECK.md) · [English instructions](../../docs/CARCHECK.en.md)

这组数据由 [CarCheck 的虚拟串口端](https://github.com/yuheng-null/CarCheck/blob/main/tests/device.c)生成。测试端把合成灰度输入交给固件使用的 C 算法，按编排的编码器计数运行，模拟按键停车，再从 65 调到 85，最后通过管道读回旧记录和停车图。计数、时间和图像均为测试输入，不能用于推断真实车辆成绩。

The [C pipe fixture](https://github.com/yuheng-null/CarCheck/blob/main/tests/device.c) uses generated grayscale rows, scripted encoder counts, a local stop and the production protocol implementation. The drive used 65. The host changed the live speed to 85 before retrieval. All inputs and time steps are synthetic.

- `looptrial review evidence/carcheck` checks the CSV and recomputes the metrics from a source checkout.
- `record.json` and `samples.csv` belong together. See `parameters` for settings used while driving and `device_state` for the latest readback.
- `scan.json` contains the stop scan. From the CarCheck checkout, run `python tools/replay.py <path-to-scan.json> --preview out.png`. Compare with `replay.json` and the preview below.

![Synthetic lane, red left edge, green right edge and yellow center markers](scan.png)
