# MotorCAN Studio 2.1

Windows 电机控制 CAN 上位机，包含实时波形、EEPROM 参数、CAN 固件烧录、CAN 报文监控四个页面。默认使用模拟控制器，无需 PCAN 设备。

- [现行 CAN 通信协议](docs/CAN_Protocol.md)
- [Windows 10/11 x64 免安装版](dist/MotorCAN-Studio-2.1-x64.exe)

## 运行与构建

```powershell
.\setup.ps1 -Build
.\run.ps1
.\build.ps1
```

已验证构建环境为 Windows x64、Python 3.13.15。依赖见 [requirements.txt](requirements.txt) 和 [requirements-build.txt](requirements-build.txt)。真实模式需要与 Windows x64 及 PCAN 适配器相符的 PEAK 驱动和 PCANBasic.dll；模拟无需该 DLL。用户设置、备份、日志和记录保存到 Windows Qt 用户配置目录，通常在 AppData。

## 构建 Windows 安装包

安装 [Inno Setup 6.7](https://jrsoftware.org/inno-setup/downloads) 后，在工程根目录运行：

```powershell
.\installer\build_installer.ps1
```

脚本从当前源码构建，首次运行时安装 Python 构建依赖。安装包输出到 dist，临时 EXE 和运行库在打包后清理。单独运行 build.ps1 时，免安装 EXE 写入 .build。

可用 -InnoCompiler 指定 ISCC.exe。发布新版本时更新应用显示版本与打包脚本的默认版本号，或用 -Version 指定安装包版本。保留安装脚本中的 AppId，才能覆盖升级并沿用原安装目录。使用真实 PCAN 时，可从 [PEAK-System 官网](https://www.peak-system.com/support/downloads/drivers/) 获取驱动及 PCAN-Basic。

## 使用

- 连接后点击「开始」采集波形。画面以 60 Hz 为刷新目标。手动调整 X 轴后，如果最新数据尚未到达右边界，到达时将按当前跨度恢复滚动。查看完全早于最新数据的时间段时保持历史视图。点击「实时视图」可按所选显示时间查看最后一段有效波形，采集中会恢复自动滚动，停止后可查看静态缓存。Y 轴在可见波形超限时向对应方向扩展，可点击「适应 Y 轴」重新计算量程。波形列表支持按 CAN ID 筛选，勾选信号可显示对应曲线。双击通道名称可改名，右键可设置单位和缩放，点击颜色按钮可改色。缺样以断线显示。真机波形使用上位机接收时间，采样间隔稳定时可估算频率和频谱。信号统计与手动 FFT 均使用所选通道绘图区的当前 X 轴可视范围，FFT 区会标明实际用点范围与历史结果。
- 在同一条曲线上依次双击设置 A、B 点，再次双击开始下一轮测量。拖动标记可重新吸附到实际采样点。左侧「游标测量」显示两点坐标及差值，测量点移出视图时保留结果，原始样点被缓存淘汰后显示失效。点击「清除选点」可清除本轮测量并继续查看波形。
- 波形页的「电机控制」通过真实 PCAN 手动发送 `0x200` 指令。「立即停机」发送全零帧。「设置」中的枚举选项保存在用户配置目录的 `motor-control-options.json`，保存选项时只更新配置和下拉框。
- 导入 Excel 会按工作簿中的索引、行顺序和参数定义替换当前参数表。非空「读取值」载入「待写入值」，空白项保持空白，写入时跳过未填写待写值的参数。导入后，参数表会保存供下次启动使用。写入结果由固件回读并通过 CAN 应答确认。
- CAN 报文监控支持编辑发送 ID，并在 PCAN 或模拟连接后手动发送或勾选周期发送。周期填 0 ms 使用「发送一次」，填 5～60000 ms 可勾选周期发送。EEPROM 和烧录请求由各自的页面发送。
- 升级需核对板卡与固件，确认总线隔离、停机及输出禁能。上位机校验 HEX 和设备 CRC，握手和写入阶段暂停处理波形。写入完成并收到重启后的应用帧后，恢复原采集状态。设备身份与电机状态需人工核对。
- 如果握手超时且断电重启后没有波形，先确认板卡为 Flash 启动，并在 CCS 用 **Necessary Sectors Only (for Program Load)** 下载独立的 MotorControlBootloader（Bank 0，C28x 字地址 0x080000）。退出调试后，在上位机点击烧录并复位板卡，通过 CAN 写入应用 HEX。CAN 烧录完成时会写入启动记录（Bank 2，0x0A0000）。用 CCS 直接更新 Bank 1 应用（0x090000）不会更新这份记录。

## 开发回归

首次运行源码或测试前，通过 `setup.ps1 -Build` 重建本地依赖。仅运行源码时可使用 `setup.ps1`。

```powershell
$env:PYTHONPATH = "$(Resolve-Path .packages);$(Get-Location)"
$env:QT_QPA_PLATFORM = 'offscreen'
python -m unittest discover -s tests -v
New-Item -ItemType Directory -Force .test-tmp | Out-Null
python app.py --smoke-test .test-tmp\smoke.txt
```

CCS 样本离线校验可使用 `python can_flash.py <file.hex> --check-only`。该选项只处理本地文件。
