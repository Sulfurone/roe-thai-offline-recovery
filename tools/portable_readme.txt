无限法则泰服离线服务端 · Windows x64 便携版

本项目完全免费、非营利。使用前请阅读同目录的中英双语 DISCLAIMER.txt。

1. 解压服务端 EXE 到可写的文件夹，例如 D:\Games。
2. 将原版泰服 0.2.15.5 的整个 32838 文件夹放在 EXE 旁边。
   使用 roe_tai.zip 时，把压缩包里的 32838 解压到此处即可。
   确认 EXE 和 32838 同级，32838 内能看到 Europa_Client.exe 和 SFC。
3. 双击 EXE，点击「启动服务和游戏」。加载地图和碰撞数据需要一段时间。
   在大厅点击「准备」开局。退出游戏后，可以再次双击启动。

目录示例
    ROE-Thai-Offline\ROE-Thai-Offline-Server-win64.exe
    ROE-Thai-Offline\32838\Europa_Client.exe
    ROE-Thai-Offline\32838\SFC\
    ROE-Thai-Offline\ROE-Thai-Offline\recovery\
    ROE-Thai-Offline\ROE-Thai-Offline\runtime\

包内带有运行服务端所需的 Python、图形启动器和已构建的只读脚点模块。
服务只监听本机 127.0.0.1:8003，适合把两份压缩包复制到另一台电脑独立游玩。
建议使用本机可写的目录。原版客户端还需要 Windows 能正常加载它的驱动。
新目录首次进入时创建角色。角色和衣柜分别保存到 recovery\profiles\local-character.json
和 recovery\profiles\native-lobby.json。

启动遇到问题时点击「校验文件」。它核对包文件、泰服版本、SFC 目录和脚点模块，
检查时游戏须关闭。对局日志写入 recovery\logs，可用最新目录的 server.jsonl 定位错误。
脚点模块随服务启动，正常退出后恢复原 DataEngine.dll。若上次异常退出，关闭游戏后
从同一目录重新校验或启动。上次的恢复临时文件若与原版哈希一致，会接着恢复。

如果「校验文件」提示 DataEngine.dll 的 SHA-256 不符，先关闭游戏和启动窗口。
在 EXE 所在目录把现有 32838 重命名为 32838-old，再从原始 roe_tai.zip
完整解压一份新的 32838 到这里。使用新目录可以避开上一次会话遗留的脚点模块文件。
从原始 roe_tai.zip 核对的 DataEngine.dll SHA-256 为
8162e1d985cb3190903ca5645f40e5223d7c4fa9c7e8432eea233de14da02b37
完成后重新校验文件。

如果 Windows 提示「无法在此设备上加载驱动程序」，名称为 TesSafe.sys，
随后 TP 显示 Warning(0, 404, 3)，请在出问题的电脑点击「校验文件」。
PASS 表示便携包与受检客户端文件通过。CLIENT DRIVER 行分别显示 TesSafe.sys 和
ACE-BASE.sys 的近期 Windows Code Integrity 记录。事件 3111 表示驱动未满足内存完整性策略。
该查询只读取日志。目标电脑是否允许加载驱动，仍以实际的 Windows 提示为准。
可在事件查看器依次打开「应用程序和服务日志 → Microsoft → Windows →
CodeIntegrity → Operational」，查看出错时间附近提到 TesSafe.sys 的事件。
请通过 Windows 更新或游戏发行方查找适用于该泰服版本的兼容签名驱动。
Windows 持续拦截时，该客户端可能无法在这台电脑的当前安全配置下启动。

使用 EXE 图形启动器时，进图后可用 Alt+Tab 切回启动器的「离线控制」标签。
此处可调整天气和人机，或刷新武器、装备与载具。
旧枪声音效补丁已撤下。启动器会使用已校验的备份恢复被旧补丁改写的 TableBin.sfc。

微软说明
https://support.microsoft.com/en-us/windows/hardware/drivers/a-driver-can-t-load-on-this-device
