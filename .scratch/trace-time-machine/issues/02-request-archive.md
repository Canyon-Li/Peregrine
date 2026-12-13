# 02: 每次提问的原话存档

**What to build:** 每次向模型发请求的那一刻，把最终实际发出的完整消息集、工具清单与摘要水位落盘存档；与上一步请求重复的公共前缀只存差异。这是"重放模式"与"换模型公平对比"的数据地基，本身可通过测试演示：给定任何完成的 Run，能逐字取回每一步当时真正发出的请求。父规格见 `.scratch/trace-time-machine/spec.md`。

**Blocked by:** None (can start immediately)

**Status:** ready-for-human（已实现，待人工验收）

- [x] 每次模型请求边界落盘：最终请求消息集、工具清单、摘要水位
- [x] 与上一步请求的公共前缀只存差异，读取时能完整还原
- [x] 存档放独立存储，不塞进 Trace 事件 payload，不拖慢事件流
- [x] 离线测试断言：存档内容与当时实际发送给模型的请求逐字一致
- [x] 长多步 Run 的存档体积可控（差异存储生效，测试覆盖前缀复用场景）

## Comments

- 2026-12-13：已实现（feat 提交「每次模型提问的原话完整存档」）。数据契约：表 `model_request_archives` 主键 (run_id, sequence)，消息差异存储、工具清单全量自含、记录每步实际解析到的 provider/model 与摘要水位；读取接口返回完整还原集。级联清理钩子（delete_run / delete_conversation）已备好，接线留给工单 06。
