# pukey_ai

这个工具供玩家或 AI 逐步操作 PUKEY 的轮盘赌酒对局。先用 `observe` 读取公开状态，判断阶段和目标，再用 `act` 提交一个动作并检查结果。默认禁止花费硬币。

| 需要做什么 | 从哪里开始 |
|---|---|
| 操作对局、查卡牌机制或处理错误 | [实战手册](AI_PLAYBOOK.md) |
| 理解状态、规则建议与动作确认 | [系统设计](DESIGN.md) |
| 核对 DLL 接口、请求参数与快照字段 | [桥接协议](BRIDGE.md) |
| 跑离线测试、做实机回归 | [测试指南](TESTING.md) |

## 第一次使用

项目目录名应为 `pukey_ai`，与游戏的 `Binaries` 目录同级。以下 PowerShell 命令在 **`pukey_ai` 的上一级目录** 执行。查看帮助和运行离线测试无需启动游戏。

```powershell
python -m pukey_ai.tool --help
python -m pytest -q pukey_ai/tests
```

在 Windows 上使用 Python 3.9 或更高版本。离线测试需要 pytest。默认后端使用本机编译的 64 位 DLL。仓库只跟踪源码和 [动作绑定](../native/bindings.json)，首次检出后请用 MinGW-w64 的 g++ 构建。已有匹配版本的 DLL 时可跳过构建。

```powershell
& .\pukey_ai\native\build.ps1
```

[构建脚本](../native/build.ps1) 默认使用 `D:\msys2\mingw64\bin\g++.exe`，其他安装位置可用 `-Compiler` 指定。构建前请关闭加载了旧 DLL 的游戏。若编译器能启动却没有输出诊断，先检查 MinGW 的 `bin` 是否在当前进程的 `PATH` 中，并核对编译器子进程能否加载运行库。

## 连接游戏

启动与 [实战手册](AI_PLAYBOOK.md) 中构建指纹匹配的游戏。默认后端会在需要时加载 DLL，首次执行 `status` 也可能触发加载。

```powershell
python -m pukey_ai.tool status
python -m pukey_ai.tool observe
```

确认 `level=L2`、桥接就绪且处于可操作阶段，再按手册选择动作。结果未知时重新观察，避免重复提交。若需外部兼容路径，可使用 `python -m pukey_ai.tool --backend external observe`，该路径读取的字段及输入方式见系统设计。

运行日志、偏移缓存、编译产物和个人按键配置留在本机。
