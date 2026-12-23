# 智能插座3面板（小米智能插座3 本地控制台）

小米/米家智能插座3（型号 `cuco.plug.v3`）的 Windows 桌面控制软件：局域网直连，不依赖 Home Assistant、不依赖小米云日常运行。

## 下载

到本仓库 **Releases** 页面下载最新版：

- `SmartPlug3Panel.exe`（单文件，约 41 MB，Windows 10/11 x64，无需安装 Python）

下载地址：<https://github.com/Listtab/smart-plug-3-panel/releases/latest/download/SmartPlug3Panel.exe>

## 功能

- **实时监视**：功率（约 0.6 秒采样，30 分钟曲线，近 1 分钟峰值）、开关状态、今日/累计用电（按功率积分）
- **开关与指示灯**：插座开关、物理控制锁、指示灯、默认上电状态
- **安全保护**：最大功率限制（1500~2500 W 步长 100）、阈值扩展、充电保护（阈值/时长及扩展）、过度用电提醒（日/月阈值）
- **定时与勿扰**：快捷倒计时关闭、指示灯勿扰模式起止时间
- **只读信息**：故障状态（过温/过载）、设备温度、开关次数、倒计时剩余
- **登录/授权**：内置小米账号扫码登录（`token_extractor`），仅在未授权或离线时显示入口；token 保存后日常启动无需登录
- 全程局域网 miIO 协议（UDP 54321），断外网也能用；界面为本地 HTML，由 WebView2 窗口承载

## 首次使用

1. 确保电脑与插座在同一 Wi-Fi；插座已在米家 App 中正常工作
2. 双击 `SmartPlug3Panel.exe`
3. 首次没有授权时，页面会提示扫码登录：用 **米家 App → 扫一扫** 扫描窗口内二维码并确认
4. 登录成功后自动连接，以后直接双击即可

## 文件说明

程序在 exe 同目录生成/使用：

| 文件 | 说明 |
|---|---|
| `plug_config.json` | 插座 IP、32 位 token（**含凭据，请勿提交或分享**） |
| `plug_log.csv` | 每次采样日志（时间, 功率 W） |
| `plug_state.json` | 今日/累计用电量，重启后恢复 |
| `token_extractor.exe` | 首次扫码登录时从内置资源释放出来的登录小工具 |

**注意**：token 等于插座控制权。重置插座或重新配网后 token 会变化，此时软件离线，按页面提示重新扫码即可；建议在路由器为插座保留固定 IP。

## 从源码运行

```bash
pip install python-miio pywebview
python plug_app.py        # 桌面窗口版
python plug_monitor.py    # 浏览器版，访问 http://127.0.0.1:8765
```

`token_extractor.exe` 需放在源码同目录（或自行从 [PiotrMachowski/Xiaomi-cloud-tokens-extractor](https://github.com/PiotrMachowski/Xiaomi-cloud-tokens-extractor) 获取）用于扫码登录取 token。

打包命令（PyInstaller）：

```bash
pyinstaller --noconfirm --clean --onefile --windowed --name "智能插座3面板" ^
  --add-binary "token_extractor.exe;." --collect-all webview --collect-all pythonnet ^
  --collect-all clr_loader --hidden-import miio.miot_device --hidden-import micloud plug_app.py
```

## 协议说明

- 设备型号：`cuco.plug.v3`，MIoT-Spec-V2 `urn:miot-spec-v2:device:outlet:0000A002:cuco-v3:2`
- 局域网 miIO（UDP 54321，AES-128-CBC，密钥由 token 派生），无需云端
- 本软件与小米/米家官方无关，为第三方开源工具；固件升级可能改变属性行为

## 许可

仅供个人学习与自用；使用造成的任何风险由使用者自行承担。


## 在线版

- WorkBuddy 在线面板：<https://smart-plug-panel.app.workbuddy.host/?sharecode=GMROJPJP2S>
- GitHub Pages：<https://listtab.github.io/smart-plug-3-panel/>
- 云端数据：`plug_live` 表单行保存最新状态与最近 2 小时功率曲线；桌面端每 5 秒上报一次，仅上传设备ID/功率/开关/用电量/峰值/曲线/时间，不上传 IP、token 或账号。可在 `plug_config.json` 中删除 `cloud` 字段关闭上报。
- 在线版为只读页面，数据来自桌面端上报；桌面端离线时页面保留最后一次数据并标注离线。


## 纯本地模式（不存储、不上报）

在 `plug_config.json` 中：

```json
{
  "ip": "192.168.1.50",
  "token": "32位token",
  "store": false
}
```

- 删除 `cloud` 字段：关闭云同步，不向任何服务器上报
- `"store": false`：不写 `plug_log.csv`、不保存 `plug_state.json`，功率/开关/曲线只在内存里实时显示，关掉软件即清空
- 页面仍是本机浏览器访问 `http://127.0.0.1:8765`（或桌面窗口），数据由本机直接读插座（局域网 UDP 54321），不经云端
- 今日/累计用电在本次运行期间按功率实时积分；重启后从 0 开始

> 浏览器网页无法直接读插座：需要使用 UDP miIO 协议，浏览器不具备该能力；本地软件充当本机桥接，数据不离开这台电脑。
