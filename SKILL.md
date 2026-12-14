---
name: fleet-dispatch
description: 舰队派单台账与席位迁移纪律——任务编号、request_id 幂等、状态机、并发上限、权限分档、席位档案快照与七步验证迁移。Use when dispatching work to fleet seats (W01/W02/W03/W05/W06), tracking dispatched tasks, or moving a seat's identity/memory/skills to another account/machine.
---

# fleet-dispatch — 舰队派单与席位迁移

原创实现，吸收了公开多智能体工具（Muse4AI，MIT，andrew-babo/muse4ai，
2026-12-14 审计）的设计模式：任务编号、幂等派单、分档权限、席位档案
可移植。不安装其桌面端（Windows 为主、Linux 实验版、无 Mac 版，与舰队
现有叠号+MuseLink 重叠）；只吸收模式，不复制代码。

## 派单纪律

1. **先编号，后派活**：每单先在台账建任务拿编号（如 `F-0042`），派单
   消息带编号；回执、追问、验收都引用编号，不靠聊天上下文找活。
2. **幂等**：每单带唯一 `request_id`。网络抖动/没回执时原样重发同一
   `request_id`，台账返回原编号，绝不因"慢"新建第二单。
3. **状态机**：`queued → dispatched → running → done/failed/cancelled`，
   旁支 `waiting_seat`（席位休眠/离线）、`needs_review`（需老板看）。
   终态不许静默重跑：重跑 = 新建一单引用旧编号，且需老板批准。
4. **@ 不是唤醒**：叠号群 @ 休眠席位不可靠（2026-12-10 实测）。派单走
   舰队工作台/直接通道，台账记 `waiting_seat`，不假装已送达。
5. **并发上限**：每席位同时在跑的单有上限（默认 3，可调）；超限排队，
   不堆活。未送达的单等待超时后可改派健康席位，改派记入历史。
6. **验收**：`done` 必须带结果引用（文件/链接/回读证据）；只报"已派"
   不算进展，只报"完成"无证据不算验收。

## 权限分档（对齐 MuseLink 现有分档）

- `read`：只看状态（台账 list）。
- `dispatch`：建单、改状态、追问——只看自己派的单。
- `staff`：管席位档案、迁移、改分档——只给总管席位（W05），等同本人。

删产出只进回收站不真删，且只能删自己那单的产出。

## 席位档案与七步迁移

席位 = 可移植档案（IDENTITY/SOUL/MEMORY/memory/skills），账号只是载体。
账号没了，席位不该没。迁移七步，任一步失败停在原地、可重试可回滚：

1. 源席位档案快照（哈希清单，拒收密钥类文件）；
2. 读目标账号现状并快照；
3. 出迁移计划（覆盖/叠加二选一，老板拍板）；
4. 写入目标；
5. 回读逐文件哈希比对（`verify`）；
6. 绑定席位到新账号，旧对话不迁移、追问开新对话带摘要；
7. 台账记录迁移单（编号、源、目标、清单路径）。

快照保留最近 30 份。密钥/cookie/会话永不进档案、永不进台账（纪律要求；
工具只拒收已知敏感文件名与 symlink，识别不了自由文本里藏的秘密，
且快照目前只是哈希清单、不含文件内容，不能据此恢复档案）。

## 工具

```bash
S=~/workspace/custom-skills/fleet-dispatch/scripts/fleet_dispatch.py
python3 $S assign --seat W03 --title "审计 X" --request-id 20261214-audit-x
python3 $S update --code F-0001 --status dispatched
python3 $S update --code F-0001 --status running
python3 $S update --code F-0001 --status done --result "报告路径/链接"
python3 $S reply  --code F-0001 --note "追问内容"
python3 $S list [--seat W03] [--status running]
python3 $S snapshot --seat W03 --dir <席位档案目录>
python3 $S verify --manifest <清单.json> --dir <目录>
```

台账默认 `~/workspace/fleet-dispatch/tasks.json`（0600）。

## 与现有体系的关系

- 叠号：账号隔离+群聊（Mac），继续用；本 skill 补它缺的台账层。
- MuseLink：Mac 权限分档执行层；本 skill 的 read/dispatch/staff 与之对齐。
- 舰队共享记忆层已按老板令删除（2026-12-13），本台账是派单记录，
  不是共享记忆，不复活已删层。
