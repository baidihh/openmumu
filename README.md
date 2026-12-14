# OpenMuMu

macOS（Apple Silicon）上的 MuMuPlayer 本地控制台与自动化工具：不依赖官方主界面，直接管理实例、启动引擎，并通过 ADB 做 shell、安装 APK、截图、UI dump、点击/滑动/输入、logcat 等自动化。

> 私有研究项目，仅用于本机学习、测试和自动化；不分发 MuMuPlayer 二进制或系统镜像。

## 状态

- 支持 MuMuPlayer **1.9.8 / 1.10.6**（引擎补丁按版本区分）
- Guest ROM 稳定性补丁仅对 **1.9.8** 生效
- 37 个单元测试通过

## 功能

- **实例**：创建、克隆、删除、启动、关闭、重启
- **引擎**：本地 token、引擎认证补丁、版本/哈希兼容性校验
- **自动化**：ADB shell、安装/卸载 APK、应用启停、截图、UI dump、点击/滑动/文本/按键、logcat、文件推送/拉取
- **稳定性**：Guest 侧 init/vold 校验链补丁、`kill/tgkill` 的 SIGSTOP 免疫、禁用 AndroidRuntime 自毁分支、关闭 vold 崩溃重启（`openmumu/rom_patch.py`）
- **看护**：`watchdog` 检查 ADB、窗口焦点与宿主 `__ping` 心跳；framework 卡住时先重启 health HAL，宿主渲染引擎卡死或心跳超时时重启实例
- **兼容性**：`doctor` / `compat` / `probe`，未知版本拒绝盲改

## 快速开始

```bash
./mumuctl doctor
./mumuctl list
./mumuctl open 0 --wait
./mumuctl shell 0 'getprop ro.build.version.release'
./mumuctl screenshot 0 -o screen.png
./mumuctl watchdog 0 --interval 30
```

首次使用需要安装 MuMuPlayer 1.9.8 并准备补丁引擎：

```bash
./mumuctl setup
```

MuMu 1.9.8 安装包直链、SHA-256 校验和版本说明见
[docs/reverse-engineering-notes.md](docs/reverse-engineering-notes.md) 的「获取 MuMuPlayer」一节。

## 架构

```mermaid
flowchart LR
  CLI[mumuctl / mumud] --> Daemon[OpenMuMu daemon]
  Daemon --> Engine[Patched MuMuEmulator]
  Daemon --> ADB[adb]
  Engine --> Guest[Android Guest]
  ADB --> Guest
```

- `openmumu/engine.py`：复制官方引擎、打认证补丁、重签名
- `openmumu/daemon.py`：本地控制 API、实例生命周期、引擎 API 响应
- `openmumu/instances.py`：实例目录、端口、`vm.json`
- `openmumu/adb.py`：ADB 封装与断线重连
- `openmumu/rom_patch.py`：Guest ROM 稳定性补丁
- `openmumu/compat.py`：版本指纹与兼容性检测

## 文档

- [逆向记录与完整说明](docs/reverse-engineering-notes.md)：原始 README，包含协议分析、命令、踩坑、兼容性和安装说明
- `tests/` 与代码 docstring 是最新的行为说明

## 要求

- macOS Apple Silicon（arm64）
- Python 3.9+
- Xcode Command Line Tools（`clang`、`codesign`）
- MuMuPlayer 1.9.8（推荐）或 1.10.6

## 注意

- 版本升级后，引擎补丁地址可能失效；`setup` / `compat` 会校验并拒绝未知版本，不会盲改
- 不要分发打过补丁的引擎、系统镜像或实例 data 盘
- 本项目与网易无关，未获得官方支持；使用前请阅读并遵守 MuMuPlayer 用户协议
- 公开的轻量版（仅 ADB + 官方本地 API，不含补丁）：<https://github.com/baidihh/openmumu-lite>

## 测试

```bash
python3 -m unittest discover -s tests
```
