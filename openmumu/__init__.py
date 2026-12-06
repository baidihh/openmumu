"""OpenMuMu：不依赖 MuMuPlayer 账号/云服务的本地模拟器管理面。

复用 MuMuPlayer 自带的 QEMU 引擎，只保留本地能力：
- 自建管理器，负责 /api/player/* 的本地应答
- 自行签发引擎启动 token（HMAC-SHA256，密钥由本机 IOPlatformUUID 派生）
- 自行创建 IOSurface 缩略图 surface
- 通过 adb 暴露安装、输入、截图、UI dump 等自动化能力
"""

__version__ = "0.2.0"
