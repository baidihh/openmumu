> 存档说明：本文是 OpenMuMu 原 README 的完整记录（2026-10 起），为保留历史信息原样保留；
> 文中相对路径均相对于仓库根目录，最新用法见根目录 [README](../README.md)。

# MuMu 模拟器（Mac 版）逆向与控制客户端

> 记录时间：2026-10-24
> 目标：摸清 MuMuPlayer Mac 版本地控制面，写一个不依赖官方 `mumu-cli` 的独立控制客户端。
> 结论：本地控制面是明文 HTTP + JSON 动作，无鉴权头；已实现并实测通过。
>
> **2026-10-25 更新**：已完成 **OpenMuMu** 本地管理器（见第 10 节）。现在可以完全不启动
> MuMuPlayer 主程序、不登录账号、不依赖云服务，直接拉起 MuMu 自带 QEMU 引擎，并用
> `./mumuctl` 完成开机、安装 APK、shell、点击/滑动、截图、UI dump、多实例等自动化操作。

---

## 1. 起因

原始需求是「用 MuMu 创建安卓实例并安装软件」。实际使用中发现 Mac 版必须登录账号（首次设备 7 天试用），未登录时所有设备操作返回：

```json
{"errcode":42004,"message":"RemoteWebServerError.invalidUser"}
```

当时的可选路径有两条：登录后继续用官方 `mumu-cli`，或逆向出协议自己做客户端。本次选择了后者，目标是「不依赖官方 CLI 也能控制」。

明确不做的部分：不绕过登录、试用期和付费校验。后续所有分析都只涉及自己账号、自己机器上的协议研究。

---

## 2. 目标程序结构

| 项 | 值 |
|---|---|
| 主程序 | `/Applications/MuMuPlayer.app` |
| Bundle ID | `com.netease.mumu.nemux` |
| 版本 | 1.9.8 |
| 技术栈 | 纯 Swift / SwiftUI（非 Electron） |
| 签名 | Developer ID: Guangzhou NetEase Computer System Co.Ltd (9699UND7H5) |
| 虚拟化 | 自研 QEMU（`libqemu-aarch64-softmmu.dylib`，二进制内含 `QEMU 8.0 ARM Virtual Machine`） |

内部组件：

- `MuMuPlayer`（13MB）：主程序，MVVM 架构
- `mumu-cli` / `mumutool`（8MB）：官方控制 CLI，Swift ArgumentParser
- `MuMuEmulator.app`：虚拟机进程，链接 `libqemu-aarch64-softmmu`、`libRenderer`、`libnemu-inputmanager`、`libnemu-keymapmanager`
- `adb`（34.0.4）、`qemu-img`：随包附带

运行时数据：

```
~/Library/Application Support/com.netease.mumu.nemux/
  setting/common.json     # 端口等本地配置
  bundles/mumu_N_时间戳.mad/  # 每个实例的磁盘镜像与配置
  vms/N
```

`common.json` 关键字段：

```json
{
  "managerPort": 20000,
  "remotePort": 21000,
  "managerListIndexs": "0-0,1-1"
}
```

---

## 3. 逆向过程（可复现）

### 3.1 先确认哪个端口在服务

```bash
lsof -nP -iTCP -sTCP:LISTEN -a -p $(pgrep -f "MacOS/MuMuPlayer")
# 结果：*:20000 (managerPort)、*:21000 (remotePort)
```

### 3.2 发现 CLI 的端口来源

`mumu-cli port` 在未登录时也能返回端口，说明它不依赖鉴权。把 `common.json` 的 `remotePort` 改成 21001 后再执行：

```bash
/Applications/MuMuPlayer.app/Contents/MacOS/mumu-cli port
# => {"server-port":21001}
```

结论：**CLI 直接读 `common.json` 的 `remotePort`，不做探测**。这一步同时也打开了 MITM 的口子。

### 3.3 用 TCP 日志代理解析协议

在 21001 起一个转发到 21000 的 TCP 代理，记录双向字节；然后正常执行 `mumu-cli` 各子命令，即可拿到完整请求与响应。

代理核心逻辑（约 40 行 Python，事后已删除）：

```
listen 127.0.0.1:21001 -> connect 127.0.0.1:21000
两个线程分别 C->S / S->C 转发，并把每个 chunk 追加写入 /tmp/mumu_traffic.log
```

### 3.4 结果：本地控制协议

- 服务端：`GCDWebServer`
- 统一响应：`{"errcode":0,"message":"","return":{...}}`
- **没有任何鉴权头，也不需要签名**。之前怀疑的 `ApiSignPlugin`（appKey/secret/nonce/timestamp）用于**远端网易服务器**，与本地 21000 无关。

| 端点 | 请求体 | 说明 |
|---|---|---|
| `POST /device` | `{"action":"show"}` | 列出实例（响应不含明细，需逐个 info） |
| `POST /device` | `{"action":"info","params":{"index":N}}` | 实例详情（含 adb_port、pid、state） |
| `POST /device` | `{"action":"open\|close\|restart","params":{"index":N}}` | 开关/重启 |
| `POST /device` | `{"action":"create","params":{"type":"phone\|tablet"}}` | 创建实例 |
| `POST /device` | `{"action":"clone","params":{"index":N}}` | 克隆 |
| `POST /device` | `{"action":"hide"}` / `{"action":"show"}` | 隐藏/显示主窗口 |
| `POST /device/setting` | `{"action":"update","params":{"index":N,"setting":{...}}}` | 修改实例配置 |
| `POST /device/app` | `{"action":"install","params":{"index":N,"path":"/abs/x.apk"}}` | 安装 APK |
| `POST /device/app` | `{"action":"open\|close\|status\|uninstall","params":{"index":N,"package":"..."}}` | 应用级操作 |
| `POST /device/cmd` | `{"action":"run","params":{"index":N,"cmd":"input keyevent 3"}}` | 执行 adb shell 命令 |
| `POST /device/cmd` | `{"action":"tools","params":{"index":N,"cmd":"goBack"}}` | 点击工具栏 |

真实抓包示例：

```http
POST /device HTTP/1.1
Host: 127.0.0.1:21001
Content-Type: application/json
User-Agent: MuMuPlayer/1009008000 CFNetwork/3860.600.21 Darwin/25.5.0

{"params":{"index":1},"action":"info"}
```

```json
{"errcode":0,"message":"","return":{"adb_port":16416,"pid":61643,
"bundle_path":".../bundles/mumu_1_20261024_163605.mad","index":1,
"state":"running","name":"我的安卓-1"}}
```

安装 APK 的响应会在 `return.callback.return.packageName` 里返回包名；`run_cmd` 的 stdout 在 `return.callback.return.output`。

---

## 4. 成果：独立客户端 `mumu_ctl.py`

- 位置：仓库根目录 `mumu_ctl.py`
- 依赖：仅 Python 标准库
- 端口：读 `common.json` 的 `remotePort`，失败时回退 21000

用法：

```bash
python3 mumu_ctl.py list
python3 mumu_ctl.py info 1
python3 mumu_ctl.py create --type phone|tablet
python3 mumu_ctl.py open 1 / close 1 / restart 1 / clone 1
python3 mumu_ctl.py config 1 '{"fpsShowEnable":true}'
python3 mumu_ctl.py install 1 /path/app.apk
python3 mumu_ctl.py uninstall 1 com.example.app
python3 mumu_ctl.py app-open 1 com.example.app
python3 mumu_ctl.py app-close 1 com.example.app
python3 mumu_ctl.py app-status 1 com.example.app
python3 mumu_ctl.py cmd 1 "input keyevent 3"
python3 mumu_ctl.py tool 1 goBack
python3 mumu_ctl.py hide / show-window
```

与官方 CLI 的差异：

| | 官方 `mumu-cli` | `mumu_ctl.py` |
|---|---|---|
| 实现 | Swift 二进制 | Python 单文件 |
| 调用方式 | `subprocess` | 可直接 import 函数 |
| 批量/并发 | 不便 | 自行控制 |
| 功能覆盖 | 全 | 覆盖设备/应用/命令类全部动作 |

---

## 5. 实测记录

在已登录、试用期内的账号下验证：

- `list` / `info 1`：返回 `errcode 0`，实例状态 `running`，`adb_port` 随开机变化
- `install 1 /tmp/Settings.apk`：`callback.return.packageName = com.android.settings`
- `cmd 1 "input keyevent 3"`：`callback.message = OK`
- `app-status`：对系统应用返回 `not_installed`（该方法只认用户安装的应用，属服务端行为，非协议错误）
- 直连 21000（不再经过代理）复测通过，证明客户端不依赖抓包环境

adb 侧可用（用于截图、更底层操作）：

```bash
ADB=/Applications/MuMuPlayer.app/Contents/MacOS/MuMuEmulator.app/Contents/MacOS/tools/adb
$ADB connect 127.0.0.1:<adb_port>
$ADB -s 127.0.0.1:<adb_port> exec-out screencap -p > /tmp/shot.png
```

---

## 6. 坑与限制

1. **官方 MuMuPlayer 必须已登录且试用/会员有效**：`invalidUser` 是服务端登录态判定，不是请求缺头。
   > OpenMuMu 已解除这个限制：管理器自行签发本地 token，不需要登录、试用或会员；见第 10 节。
2. **App 会改写 `common.json`**：删除实例等操作后，App 可能把 `remotePort` 写回旧值（曾出现文件写 21001、实际监听 21000）。客户端已加 21000 兜底重试。
3. **`create` 必须带 `--type` 或 `--setting`**，否则 CLI 报 `Missing expected options`；实例创建本身很快（复用本地 `.mad` 包），不会重新下载镜像。
4. **`app-status` 对系统应用不可靠**，需要更准确状态时走 adb `pm list packages`。
5. **没有截图/UI 自动化动作**，需配合 adb。
   > 以上第 3–5 条是官方 CLI / 旧客户端的限制；OpenMuMu 已补齐 create/clone/delete、截图、UI dump、输入注入等能力，见第 10 节。
6. **不涉及绕过授权**：协议层面没有做任何试用/付费校验的修改。

---

## 7. 顺带完成的另一条线：静态分析环境

为做静态分析，本机顺带装了：

- Node 26.12.1（`~/.local/node-26`，不影响原有 node 22）
- REA 6.7.0（`rea-agents`，MCP 型逆向编排工具）
- Ghidra 12.1.4（`~/.local/ghidra_12.1.4_PUBLIC`）+ JDK 25；官方 12.1.4 包不含 Apple Silicon 反编译器，从 Homebrew 的 Ghidra 12.2 借用了 `os/mac_arm_64/decompile`
- rizin 0.9.1、JDK 21

静态分析产出（辅助理解，不是本次核心成果）：

- `mumu-cli` 经 Ghidra 分析：38,750 个函数、58,524 个字符串
- 通过 Swift 元数据 `$s` 前缀 + `swift-demangle` 还原出主程序 80 个 App 类型（`AccountDeviceTrialViewController`、`AccountPayViewController`、`FailAuthViewController`、`NemuWebServerViewModel` 等）
- 远端接口清单（仅供理解，未调用）：`/api/v1/device/{bind,list,current/trial}`、`/api/v1/member/order/apple_iap/*`、`/api/v1/login/*`

---

## 8. 当前机器状态（2026-10-25）

- MuMuPlayer 未运行；OpenMuMu 守护进程当前运行（control 21000 / engine 20000）
- 实例 0 / 1 为 `stopped`；实例 2「OPPO-微信」`running`，Android 微信 8.0.79 已安装
- `common.json`：`managerPort=20000`、`remotePort=21000`、`managerListIndexs=0-0,1-1,2-2`
- 兼容性：`verified`（MuMuPlayer 1.9.8）；探针已通过
- 测试用的 demo / 克隆实例已清理；无残留 `MuMuEmulator` / `iosurface_host` 进程（当前实例 2 的引擎与 surface 除外）

---

## 9. 后续可做

- 基于 `mumuctl` 做并发批量：一次开 N 台、并行装同一批 APK、装完 adb 截图
- 把动作封装成 Python 库（`openmumu.client.MuMuClient`），嵌入 pytest / AirTest / 自研调度器
- 彻底替换引擎层（主线 QEMU + AOSP 镜像）时，保留现有 `mumuctl` 协议和控制面即可

---

## 10. OpenMuMu：本地模拟器管理器（2026-10-25）

> 目标达成：**不启动 MuMuPlayer、不登录、不走云服务**，直接运行本地 QEMU 引擎，
> 提供兼容 `/device` 协议的控制面 + `mumuctl` CLI。

### 10.1 关键发现

MuMuEmulator 的实际启动参数（从运行中的进程捕获）：

```
MuMuEmulator --index 1 --thumbnail_surface <IOSurfaceID> \
             --user_id <uid> --a <base64 token> --sp <manager HTTP port>
```

四个关键依赖：

1. **`--index`**：实例编号，引擎从
   `~/Library/Application Support/com.netease.mumu.nemux/vms/<index>` 软链和
   `bundles/mumu_<index>_*.mad` 读取 `setting/vm.json` 与 `data.qcow2`。
2. **`--thumbnail_surface`**：一个**全局 IOSurface 的 ID**（不是窗口号）。引擎启动时会
   `IOSurfaceLookup(id)` 并把设备缩略图渲染进去。ID 不存在时引擎在 `beginLaunch` 后静默退出。
   `openmumu/surface.py` 会编译并启动一个几十行的 C 宿主程序创建该 surface。
3. **`--a` token**：本地启动令牌，防篡改，**不经过云**。算法（逆向自 1.9.8）：
   ```text
   uuid  = IOPlatformUUID（本机硬件 UUID，大写带连字符）
   key   = md5(uuid + "qe82") 的小写十六进制串（32 字符）
   base  = clock_gettime(CLOCK_UPTIME_RAW)  // 纳秒，等价 DispatchTime.uptimeNanoseconds
   msg   = base64(十进制字符串 base)
   sign  = HMAC-SHA256(key, msg) 的小写十六进制
   token = base64(JSON({"base": base, "sign": sign}))
   ```
   引擎和 MuMuPlayer 共用这个 key；因此只要知道本机 UUID，就能自行签发令牌，无需登录。
4. **`--sp`**：引擎回连的管理器端口。引擎启动时会 POST：
   - `/api/player/setting_updated`
   - `/api/player/is_active`
   - `/api/player/state`（`beginLaunch` / `finishLaunch` / `beginToClose` / `finishClose`）
   - `/api/player/authentication` → 返回 `{"code":0,"data":{"isAuthed":true,"payed":true}}`
   这套接口完全在本地，OpenMuMu 自己实现即可。

另外确认：

- 实例端口规律：`adbPort = 16384 + index*32`，`androidPort = 17408 + index*32`，
  `frontendPort = 18432 + index*32`，MAC 为 `92:79:16:57:58:<index>`。
- 引擎在端口被占用时可能把 `adbPort` 自动 +1 并**写回 `vm.json`**；管理器会在启动后动态
  发现真实 adb 端口并同步。
- 全新实例用户盘来自
  `MuMuEmulator.app/Contents/Resources/vms.bundle/Contents/Resources/data.qcow2.gz`
  （gzip 里是 tar，tar 里是 102MB 的 qcow2）。
- 多个实例可同时运行（实测 1 + 2 同时开机，两个 adb 端口均可连）。

### 10.2 快速开始

```bash
cd /path/to/openmumu              # 进入仓库根目录

./mumuctl setup                  # 准备本地引擎（复制、认证补丁、ad-hoc 重签名）
./mumuctl doctor                 # 环境自检（引擎、补丁、镜像、UUID、端口、clang）
./mumuctl daemon start           # 启动本地管理器（后续命令也会自动启动）
./mumuctl list                   # 列出实例

./mumuctl open 1 --wait          # 启动实例 1 并等待 Android 启动完成
./mumuctl screenshot 1 -o /tmp/shot.png
./mumuctl shell 1 "id"           # 开启 vmRootEnable 后 adbd 直接是 root
./mumuctl adb 1 logcat -d -t 100 # 透传标准 adb 参数，自动使用当前动态端口
./mumuctl install 1 /path/app.apk
./mumuctl app-open 1 com.android.settings
./mumuctl tap 1 540 1200
./mumuctl close 1
```

首次 `setup` 会复制官方引擎到 `~/Library/Application Support/OpenMuMu/engines/`，
校验原版 SHA256 与指令签名，应用账号认证绕过补丁并用原 entitlements 做 ad-hoc 重签名。
不会修改 `/Applications/MuMuPlayer.app`。目前支持：

- **1.9.8**：旧数据盘（`data.qcow2.json` 无 `app_version` 或为 1.9.8）。
- **1.10.6**：新版数据盘（`app_version=1.10.6`、ROM `121.0.97.x`）。
  `open` 会读取实例的 `data.qcow2.json` 自动选择对应引擎。

重签名不改变 `__text`，compat 使用稳定的代码段哈希识别已补丁引擎。若 MuMu 升级后
指令不匹配，`setup` 会拒绝补丁而不是盲目修改，并提示等待适配。

首次 `doctor` 会用 clang 编译一个极小的 `iosurface_host`（约 30KB），之后复用。

### 10.3 `mumuctl` 命令

| 命令 | 说明 |
|---|---|
| `list` / `info N` | 实例列表 / 详情 |
| `create [--name] [--preset phone\|tablet]` | 从纯净模板新建实例 |
| `clone N [--name]` | 克隆实例（APFS clone，秒级） |
| `delete N [--purge]` | 删除实例（默认进废纸篓） |
| `open N [--wait]` / `close N` / `restart N [--wait]` | 开关/重启 |
| `install N apk` / `uninstall N pkg` | 安装/卸载 |
| `app-open` / `app-close` / `app-status` | 应用级操作 |
| `shell N "cmd"` | adb shell（返回 exit code；root 开启时无需 `su`） |
| `adb N <args...>` | 标准 adb 透传，自动附加 `-s 127.0.0.1:<当前端口>` |
| `tap` / `swipe` / `text` / `key` | 输入注入（key 支持 home/back/recent/menu/power 等） |
| `screenshot N [-o file] [--base64]` | 截图 |
| `ui N [-o file] [--print]` | uiautomator dump |
| `logcat N [-n N]` | logcat |
| `push` / `pull` | 文件传输 |
| `wait-boot N [--timeout]` | 等待 `sys.boot_completed=1` |
| `config N '<json>'` / `config-get N [key]` | 读写 `vm.json` |
| `hide` / `show` | 隐藏/显示模拟器窗口 |
| `daemon start\|stop\|status\|restart` | 管理器生命周期 |
| `doctor` / `token` | 自检 / 打印当前可用的启动 token |

`--json`、`--port`、`--no-autostart` 是全局参数，需放在子命令前，例如
`./mumuctl --json info 1`。

### 10.4 HTTP 控制 API

管理器默认监听：

- 控制面：`127.0.0.1:21000`（忙时自动换端口，实际值写入
  `~/Library/Application Support/OpenMuMu/daemon.json`）
- 引擎面：`127.0.0.1:20000`（传给引擎的 `--sp`）

控制面响应信封与旧客户端一致：

```json
{"errcode": 0, "message": "", "return": { ... }}
```

| 端点 | 动作 |
|---|---|
| `POST /device` | `show` / `info` / `open` / `close` / `restart` / `create` / `clone` / `delete` / `hide` / `show_window` / `config` / `config_get` / `wait` |
| `POST /device/app` | `install` / `uninstall` / `open` / `close` / `status` |
| `POST /device/cmd` | `run`（shell）/ `tools`（goBack/goHome/goRecent/volume） |
| `POST /device/screen` | 截图（`path`、`base64`） |
| `POST /device/input` | `tap` / `swipe` / `text` / `key` |
| `POST /device/ui` | UI XML（`path` 可选） |
| `POST /device/file` | `push` / `pull` |
| `POST /device/logcat` | `lines` |
| `POST /device/wait` | 等待启动 |
| `GET /health` | 状态 |

原有 [`mumu_ctl.py`](../mumu_ctl.py) 仍可直接使用（它读 `common.json` 的 `remotePort=21000`），
例如 `python3 mumu_ctl.py list`、`info 1`、`install 1 x.apk`。

### 10.5 自动化示例

```bash
python3 examples/automation.py 1
```

或直接使用客户端库：

```python
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from openmumu.client import MuMuClient

c = MuMuClient()
c.open(1)
c.wait_boot(1)
c.shell(1, "input keyevent 3")
c.tap(1, 540, 1200)
c.screenshot(1, "/tmp/a.png")
print(c.ui_dump(1)["length"])
c.close(1)
```

### 10.6 目录与文件

```text
openmumu/
  config.py        路径、端口、IOPlatformUUID、token key
  engine.py        token 签发、引擎启动/停止、端口发现、窗口显隐
  surface.py       IOSurface 宿主编译与生命周期
  iosurface_host.c 全局 IOSurface 创建器
  instances.py     实例发现、创建/克隆/删除、vm.json、端口/MAC
  adb.py           adb 封装（boot/install/input/screenshot/ui/logcat/push）
  apk.py           最小 AXML 解析（安装后返回 packageName）
  compat.py        版本/哈希/探针/能力缓存/兼容等级
  compat_data.json 已验证版本与引擎 API 清单
  daemon.py        引擎 API + 控制 API + 实例状态机
  cli.py           mumuctl
  client.py        Python 自动化客户端（MuMuClient）
mumuctl / mumud    启动器
examples/automation.py
```

运行数据：

- 实例/镜像仍在 MuMu 原始目录：
  `~/Library/Application Support/com.netease.mumu.nemux/{bundles,vms}`
- OpenMuMu 自身：`~/Library/Application Support/OpenMuMu/`
  - `config.json`（可覆盖 engine、端口、token key、offline 等）
  - `daemon.json`（当前管理器端口/pid）
  - `bin/iosurface_host`
  - `logs/daemon.log`、`logs/vm-<index>.log`、`logs/screenshots/`

### 10.7 限制与注意

1. **引擎仍来自 MuMuPlayer**：OpenMuMu 替换的是主程序、登录/云服务、管理器与控制面，
   不是 QEMU 本身。`setup` 会把所需引擎和资源复制到 OpenMuMu 目录；之后可保留原版
   MuMuPlayer 副本用于重新准备，不要求官方主程序一直运行。
2. **token 算法已在 1.9.8 / 1.10.6 验证**：盐是 `"qe82"`，key 由本机 `IOPlatformUUID` 派生。
   MuMu 升级后若启动失败，用 `./mumuctl doctor` 查看 UUID/key 与补丁状态，并重新逆向适配。
3. **不要和 MuMuPlayer 同时运行**：实例数据、管理器端口、adb 端口会冲突；`open/create/clone/delete`
   在检测到 MuMuPlayer/MuMuInstaller 时会直接报错。
4. **关闭较慢**：优先 `adb reboot -p` 让 Android 正常关机，超时后退化为 SIGTERM/SIGKILL；
   单次 `close/restart` 约 20–30 秒。
5. **adb 端口可能漂移**：引擎在端口被占用时会把 `adbPort` +1 写回 `vm.json`；管理器已做动态发现，
   但自动化脚本应以 `info` 返回的 `adb_port` 为准。
6. **本机/本地优先**：管理器只监听 `127.0.0.1`，无鉴权；不要暴露到公网。
7. **离线模式**：默认给引擎注入 `HTTP(S)_PROXY/ALL_PROXY=127.0.0.1:9`，用于压制宿主侧遥测；
   Android 客户机走 QEMU slirp，不受影响。可在 `config.json` 设置 `"offline": false`。
8. **平台**：macOS Apple Silicon（arm64）。IOSurface 宿主需要 clang（Xcode Command Line Tools）。
9. **合规**：认证补丁仅用于在自己的设备上完成本地互操作、离线保存与自动化测试，
   仓库不分发 MuMu 二进制、账号数据或付费内容；请遵守所适用的许可与当地法律。

---

## 11. 版本兼容与开源安装（0.2.0）

### 11.1 兼容性检测

`mumuctl` 现在会在启动时做三层检测：

1. **静态指纹**
   - MuMuPlayer / MuMuEmulator 的 `CFBundleShortVersionString`
   - 两个可执行文件的 SHA-256
   - 引擎资源（`system.qcow2`、`data.qcow2.gz`、QEMU dylib、adb）
   - `vm.json` 必需字段、macOS/arm64、token key 是否可用
2. **动态探针**（`mumuctl probe N`）
   - 引擎启动、本地 token、Android boot、adb、display、shell、截图、UI dump、输入、logcat、push/pull
   - 多实例探针（当前有第二台运行时）
3. **未知引擎 API 记录**
   - 引擎调用了清单之外的 `/api/player/*` 端点时自动记录，`mumuctl compat` 会显示

兼容等级：

- `verified`：版本在 `openmumu/compat_data.json` 清单中，核心能力已验证
- `compatible`：未在清单，但核心探针通过
- `partial`：能启动，但部分能力探针失败
- `unverified`：没测过；默认警告后允许启动
- `incompatible`：引擎缺失/架构不符/资源缺失，拒绝启动

常用命令：

```bash
mumuctl compat            # 兼容性总览
mumuctl compat --probe 1  # 对实例 1 跑一次真实探针并缓存结果
mumuctl probe 1
mumuctl --strict open 1   # 非 verified 时拒绝启动
mumuctl --json doctor     # 机器可读，方便提 issue
```

探针结果按“版本 + 哈希 + token salt”缓存在
`~/Library/Application Support/OpenMuMu/compat-state.json`，不会每次重复测。

MuMu 升级后如果 token 盐值变了，启动会在 `beginLaunch` 后退出。此时：

- 看 `mumuctl compat` 的失败项和 `logs/vm-<index>.log`
- 在 `~/Library/Application Support/OpenMuMu/config.json` 覆盖 `token_salt` 或 `token_key`
- 或回退到已验证的 MuMuPlayer 1.9.8
- 新增版本支持时，在 `openmumu/compat_data.json` 里加一条版本记录

### 11.2 开源安装（给其他人）

原则：**仓库不包含、也不分发 MuMuPlayer 的二进制和系统镜像**。用户需要自己安装 MuMuPlayer，
本工具只提供本地管理面和控制面。

#### 获取 MuMuPlayer（必须 1.9.8）

1.9.8 的 macOS arm64 安装包约 **611 MB**（640,392,300 字节），属于网易版权软件，
且超过 GitHub 单文件 100 MB 限制，因此仓库不存放安装包，只提供官方直链。

**1.9.8 官方 CDN 直链**（网易 `a11.gdl.netease.com`，已与本地官方包比对头尾一致）：

<https://a11.gdl.netease.com/MuMuPlayer_1.9.8_default.dmg>

下载后请校验 SHA-256：

```bash
shasum -a 256 MuMuPlayer_1.9.8_default.dmg
# 应为：75ad319c941230b3efbe4e00f6eff8e0f05bfb3df4fe34651f8ed59968999204
```

- 官方页面：<https://mumu.163.com/>（选择 Mac 版）
- 官方“最新版”接口：<https://mumu.nie.netease.com/api/dl/mac>
  - 当前会跳转到 1.10.1，**不是** 1.9.8；不要在没确认版本的情况下用它
- 需要的版本：**1.9.8**；安装后确认 `/Applications/MuMuPlayer.app` 存在
- 版本说明：
  - 引擎认证补丁支持 1.9.8 与 1.10.6
  - Guest ROM 稳定性补丁（`openmumu/rom_patch.py`）**仅对 1.9.8 生效**
  - 其他版本未验证，`setup` 会按指令窗口唯一匹配校验并拒绝未知版本，不会盲改

如果 CDN 直链失效，需要自行保留 1.9.8 安装包；不要使用来源不明的第三方修改版。

从源码安装：

```bash
git clone <repo> openmumu
cd openmumu
./scripts/setup.sh          # 等价于 ./mumuctl setup
mumuctl doctor
mumuctl demo                # 新建临时实例 → 开机 → 截图 → 清理
```

`setup` 会：

- 检查 macOS Apple Silicon、Python ≥ 3.9
- 检查 MuMuPlayer 是否存在（缺失时打印官方下载地址，不自动下载）
- 复制并补丁 1.9.8 引擎；若 `/Applications` 中存在 1.10.6，也准备对应 profile
- 用 clang 编译 `iosurface_host`（没有 Xcode CLT 时给出提示）
- 安装 `mumuctl` / `mumud` 到 `~/.local/bin`（可用 `--no-link` 跳过）
- 输出当前兼容等级和下一步命令

也可以作为 Python 包安装（入口点已配置）：

```bash
pipx install .
mumuctl setup
```

`pyproject.toml` 已包含：

- `mumuctl` / `mumud` console scripts
- `iosurface_host.c`、`compat_data.json` 包数据
- 纯标准库依赖，无第三方 Python 包

发布前还需要补：LICENSE（建议 MIT 或 Apache-2.0）、NOTICE（声明依赖 MuMuPlayer）、
CI（token 向量/兼容判定/CLI 单测；MuMu 集成测试标记为可选）、issue 模板
（要求附 `mumuctl --json doctor` 与 `mumuctl --json compat`）。



## 12. Guest 惩罚链分析与 SIGSTOP 免疫（2026-12-09）

### 现象

实例运行约 3–13 分钟后 `adb shell` 永久超时；Guest 内核日志中可见多个进程
发送 `ctl.stop`（surfaceflinger / adbd / netd）并伴随 SIGSTOP：

- `system_server`（约 197–772s）
- `nemuinit`（约 213–794s，随后 signal 5/11）
- `mediaserver`（约 240–523s，随后 signal 5）
- vold 反复崩溃后，init 按 `reboot_on_failure reboot,vold-failed` 触发整机重启

### 惩罚实现（MuMu 1.9.8 Guest）

- `nemuinit` / `mediaserver` / `vold` / `libandroid_runtime.so` 都静态链接了
  `libcrack_check` 的 Rust 惩罚代码：
  - `punish_process` 派生线程执行附加动作
  - `freeze()` 从文件读取 PID 后 `kill(pid, SIGSTOP)`
- system_server 经 JNI/native 路径直接 `kill(pid, SIGSTOP)` 冻结 adbd 等进程
- vold 被反复打崩后触发 init 的 `reboot_on_failure` 整机重启

### 最终补丁（`PATCH_VERSION = 14`）

1. `init` 忽略 `ctl.stop`（既有补丁），服务不再被停止
2. **bionic `kill` / `tgkill`：sig == 19 时改为 0 号信号**
   - `libc.so` 位于 `/apex/com.android.runtime` 的 ext4 payload，镜像内 2 份
   - 全局免疫所有 SIGSTOP 惩罚，其他信号与 errno 语义不变
3. `init.rc` 注释 `reboot_on_failure reboot,vold-failed`，阻止崩溃兜底重启
4. `punish_process` 入口改为 `ret`（vold / nemuinit / mediaserver）
5. nemuinit 与 libandroid_runtime 中的 SIGSTOP 调用点改为 NOP
6. `/proc/sysrq-trigger` 字符串替换为 `/dev/null`，odsign 改为 oneshot

### 验证

- 镜像全盘扫描：旧窗口为 0，新窗口数量符合预期（libc 2 份）
- 开机后从 Guest `pull` libc 与 rc 文件，确认补丁已生效
- 连续运行 18 分钟以上：`adb shell` 正常、surfaceflinger/adbd 存活、内核日志
  无 SIGSTOP、无重启；仅剩被 init 忽略的 `ctl.stop` 日志
- `watchdog` 保留作为异常场景的自动恢复兜底

### 后续可做

- 继续定位 `NemuInitManager` 与各定时器的触发条件，彻底移除惩罚逻辑而非屏蔽
- 观察 system_server / vold 的周期性崩溃是否影响长时间稳定性

## 13. AndroidRuntime 自毁与 health HAL 阻塞（2026-12-14）

### 新现象

SIGSTOP 免疫后，ADB 仍长期正常，但桌面会再次冻结、旋转或失去焦点。
`/data/anr` 与 crash buffer 显示 system_server 每 2–4 分钟重启一次：

- 主线程在 `BatteryService.onStart → IHealth.getService → interfaceChain`
  同步 Binder 调用中永久阻塞；
- `android.hardware.health@2.0-service` 只剩主线程，Binder 线程池消失；
- 直接重启 `health-hal-2-0` 后，system_server 可完成启动，桌面恢复。

### 根因

`nemuinit`、`mediaserver`、`system_server`（`libandroid_servers.so`）以及
vold 等进程的 `AndroidRuntime::MessageHandlerImpl::handleMessage` 中存在
人为自毁分支，而非普通空指针：

```asm
mov w8, #0x10
mov w9, #1
strb w9, [x8]     // 向绝对地址 0x10 写 1，触发 SIGSEGV
...
brk #1            // 另一分支触发 SIGTRAP
```

崩溃地址固定为 `0x10`，tombstone 中 fault addr 也是 `0x10`。这些进程反复
崩溃后，system_server 重启并在获取 health HAL 时被残留 Binder 状态卡住。

### 补丁（`PATCH_VERSION = 15`）

1. 全盘 5 份 `mov w8,#0x10; mov w9,#1; strb w9,[x8]` 中的 `strb` 改为 NOP
2. nemuinit / mediaserver / libandroid_servers 的 `brk #1` 改为跳转到各自
   `handleMessage` 的正常返回路径，保留其他消息处理逻辑
3. watchdog 新增 framework 焦点检测：
   - ADB 正常但 `mCurrentFocus=null` 连续达到阈值时，先重启 health HAL
   - 90 秒内焦点未恢复才升级为整机重启
   - 新增 2 个单元测试，总计 35 个测试通过

