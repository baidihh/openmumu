"""MuMu Guest 内 nemuinit/libcrack_check 的静态分析映射。

注意：这些 nemuinit 实验补丁没有修复 kernel panic。已确认的崩溃/惩罚链在
/system/bin/init 与 /system/bin/vold，生产修复见 rom_patch.py。本文件只保留
诊断地址；默认启动流程不会修改 /system/bin/nemuinit。

分析对象：1.9.8 自带 /system/bin/nemuinit
SHA256: 85e9931714cb2b68ae39323214aec8e8f43f5fce9d3868b1062456d995bd1005
"""

from __future__ import annotations

NEMUINIT_SHA256 = (
    "85e9931714cb2b68ae39323214aec8e8f43f5fce9d3868b1062456d995bd1005"
)

# ELF 文件偏移 = 虚拟地址（该二进制 .text vaddr/fileoff 均从 0x17d000 起）。
SYMBOLS = {
    "read_check_info": 0x1AE14C,
    "incr_point_count": 0x1AE934,
    "normal_member_entitled_from_value": 0x1AF190,
    "do_bbq": 0x1AFB60,
    "do_bbq2": 0x1B0348,
    "do_bbq3": 0x1B0424,
    "punish_process": 0x1B1BD8,
    "network_time_judge": 0x1B21B0,
    "my_get_prop": 0x1EEAEC,
    "my_set_prop": 0x1EEF10,
    "my_read": 0x1EFC54,
    "my_write": 0x1F007C,
    "ApiVerify.verify": 0x1F3A3C,
}

# 实验性补丁，未证明能修复 kernel panic，禁止自动应用。
# 生产补丁位于 rom_patch.py，针对 init/vold，而非这些 nemuinit 地址。
EXPERIMENTAL_PATCHES = {
    "normal_member_entitled_from_value": bytes.fromhex("20008052C0035FD6"),
    "punish_process": bytes.fromhex("C0035FD6"),
    "do_bbq2": bytes.fromhex("20008052C0035FD6"),
    "do_bbq3": bytes.fromhex("20008052C0035FD6"),
}
