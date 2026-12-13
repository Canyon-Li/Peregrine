# Peregrine

## Agent skills

### Issue tracker

本地 markdown tracker：issue 与 spec 以文件形式放在 `.scratch/<feature>/`。
见 `docs/agents/issue-tracker.md`。

### Triage labels

默认五角色词表：needs-triage / needs-info / ready-for-agent / ready-for-human / wontfix。
见 `docs/agents/triage-labels.md`。

### Domain docs

单上下文布局：根目录 `GLOSSARY.md` + `docs/adr/`。
见 `docs/agents/domain.md`。

## 提交信息规范

- 依照 Conventional Commits，用中文（如 `feat(run): ...`、`fix(tools): ...`）。
- 首行写**业务结果**：一句话说清用户或项目由此得到了什么，而不是动了哪些代码。
  例：`feat(web): 运行详情页可从任意步骤重开一条岔路`，而不是「新增 fork 接口并重构 RunManager」。
- 正文分点写动机与影响；不堆技术细节，实现细节留给代码本身。
