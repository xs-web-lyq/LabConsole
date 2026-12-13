# 研算 · LabConsole 2.6.2

Windows x64 服务器上的 Fluent 使用登记和求解时间统计工具。支持多人共用 Windows 桌面，以登记人的编号区分使用者。

[下载最新正式版](https://github.com/xs-web-lyq/LabConsole/releases/latest)　·　[查看版本记录](https://github.com/xs-web-lyq/LabConsole/releases)

## 使用

2.6.2 修复了快速切换报表时的旧数据残留和旧月报预览临时锁定登记按钮的问题。门禁检查会重新读取本机状态，登录自启动和后台开机任务分别核实。

1. 从正式版下载 `LabConsole.exe`，或解压 Windows 便携包。首次配置或从旧版迁移，请在服务器计算空闲时点击 **修复 / 更新服务**，完成 Windows 管理员确认。
2. 在 **使用登记** 输入姓名和唯一编号。按原来的方式启动 Python、PyFluent 或 Workbench。无需逐算例填写用途，也无需更换启动命令。
3. 离开共用桌面时点 **结束并归档**。已经可靠关联的批次仍归原提交人。批次或提交人无法核实的记录可在 **批次与归档** 中核对，人工补记保留时间和修订说明。
4. 左侧可以直接预览和导出周报、月报。周报按北京时间周六至周五，月报按自然月。导出包含汇总和明细两份 CSV。

## 计算保护与统计范围

- **ANSYS 门禁** 提供旧规则状态检查和登记提示。新版不要求启动许可。未登记、断网或统计连接异常时，计算仍可继续。旧版残留启动规则须在维护窗口由管理员核对。
- 控制台仅订阅既有本机 Fluent 事件。登录身份、进程与创建时间、监听地址和端口必须一致。没有可验证事件端点的会话保留为待核实。独立 MPI 工作进程不会各自生成一个算例。
- 准备、加载、暂停、断联及缺乏证据的时间不会自动累计。按同一服务器、同一人员编号合并重叠求解区间。人工补记只计观测区间以外的增量。已结束的旧登记报表保留原有口径。
- 本地数据由本机服务保管。旧库迁移前生成备份。请保留原始备份，避免直接用旧程序打开已经迁移的数据库。
- 配套的集中监控系统需单独支持求解快照。旧网站的登记时间与新求解报表口径不同，本仓库不包含服务器接入配置、现场账本和集中监控后台。

## 更新

左侧 **检查更新** 由使用者手动触发，只访问本仓库的 GitHub 正式版。发现更高版本后点击 **一键更新**，按 Windows 提示确认管理员权限。安装前会核验 Ed25519 发布签名、版本和安装包 SHA-256。安装文件的签名清单独立于 Windows Authenticode。

检测到 Fluent、MPI、Python、Workbench 进程，或无法确认进程状态时，安装会暂缓。普通 Python 进程也可能触发这项保护。请等待计算自然完成后重试。检查更新不会结束计算，也不会自动安装。旧版无法使用新按钮时，首次升级请手动下载。

## 源码构建

建议使用 Windows x64、Python 3.12 和独立虚拟环境。在仓库根目录执行以下命令。

```powershell
python -m pip install -r requirements-local-dev.txt
python -m pytest tests -q
python tools/build_portable.py
python tools/verify_embedded_code.py
```

生成文件位于 `便携版/<版本>/LabConsole.exe`。维护者在受信发布机执行 `python tools/sign_release.py` 生成签名清单。发布时使用 `v主版本.次版本.修订号` 标签，随正式版上传 `LabConsole.exe`、`LabConsole.exe.sha256` 和 `LabConsole.update.json`。构建和本机测试无需发布私钥。派生项目应更换仓库名和公钥。

第三方组件许可见 [Fluent 事件依赖](docs/FLUENT-EVENT-NOTICES.txt) 和 [其他运行组件](docs/RUNTIME-NOTICES.txt)。
