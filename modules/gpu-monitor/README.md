# GPU 与实验监控

在同一页查看每张 NVIDIA GPU 的显存、利用率、温度、功耗、计算进程和最近一小时的趋势。登记实验后，还能查看完成量、运行状态和按近期速度估算的剩余时间。监控从已有状态文件读取进度，不需要为每个实验另写一套监控脚本。

## 1. 首次配置

本机启动和网页内打开终端的流程面向 macOS。本机需要 Python 3.9 或更新版本、OpenSSH 和浏览器。服务器需要能通过 SSH 登录、能运行 Bash、Python 3.9 或更新版本，以及能用 `nvidia-smi` 读取 NVIDIA GPU。

在本模块目录执行以下命令。

```bash
cp .env.example .env
```

编辑 `.env`，填写 SSH 服务器和允许读取的实验根目录。默认在该根目录下创建 `.experiment-gpu-monitor`，存放监控程序、状态和实验列表。运行监控的 SSH 用户需要有权在监控目录写入，并读取要监控的实验状态。也可以设置 `GPU_MONITOR_REMOTE_DIR` 指定监控目录。

## 2. 启动并查看

双击 `GPU监控.command`，或在本模块目录运行以下命令。

```bash
bash gpu_monitor_start.sh
```

在终端完成正常 SSH 登录后，打开浏览器的 `http://127.0.0.1:18768`。保持 SSH 终端连接即可持续监测。也可以执行 `bash gpu_monitor_start.sh --dashboard` 先打开网页，再从网页打开终端连接 SSH。

默认每 5 秒采集一次。关闭 SSH 隧道只会断开网页和采集端的连接，实验本身继续运行。监控只读取实验结果，网页中登记的读取规则单独保存在监控目录。SSH 隧道和网页均使用本机回环地址，SSH 密码由终端处理。

## 3. 登记实验并复用规则

在网页点开 **添加实验**，填写名称、服务器结果目录、结果格式和进度单位。第一次接入通用 JSON 格式时，提供当前进度和总进度对应的文件与字段。文件路径相对于实验结果目录，嵌套字段用点号分隔。状态字段可选，用于显示运行、完成或错误等状态。

例如，训练每轮在 `progress.json` 中写入以下信息。

```json
{
  "training": {"epoch": 12, "total_epochs": 40},
  "status": "training",
  "updated_utc": "2026-01-01T12:00:00Z"
}
```

将当前进度字段设为 `training.epoch`，总进度字段设为 `training.total_epochs`，进度单位设为 `epoch`，网页便会显示 `12 / 40`。同一结果格式的下一次实验可以从 **沿用已有读取规则** 中选一项，只填写新实验的名称和结果目录。结果目录须位于 `GPU_MONITOR_ALLOWED_ROOT` 下。

已有 `manifest.json` 和 `jobs/` 进度目录、并符合 Phase3 结构的实验可直接选对应格式。需要批量登记时，可参考 [JSON 配置示例](experiments.example.json) 创建自己的 `experiments.json`。以下命令在校验后完整替换服务器的实验列表，所需的旧条目也应包含在文件中。

```bash
bash gpu_monitor_start.sh --sync-config experiments.json
```

## 4. 常见情况

- **能看到 GPU，实验进度为空。** 检查服务器结果目录、JSON 相对文件名及字段名。进度须为数字，总进度须大于零。
- **网页打不开或采集端口占用。** 在 `.env` 修改对应端口后重启连接。网页启动日志在本机 `.state/local_app.log`，采集日志在服务器监控目录的 `state/monitor.log`。
- **换一台本机部署。** 每份本地配置会自动生成自己的采集令牌。请为新配置使用独立的远程监控目录和采集端口。
