# fleet-dispatch

舰队派单台账与席位迁移纪律 skill：任务编号、`request_id` 幂等、状态机、
每席位并发上限、read/dispatch/staff 权限分档、席位档案哈希快照与七步
验证迁移。

设计模式吸收自公开项目 Muse4AI（andrew-babo/muse4ai，MIT）的审计
（2026-12-14）；本仓库为原创实现，未复制其代码，未安装其桌面端。

用法见 `SKILL.md`。测试：`python3 -m unittest discover -s tests`。
