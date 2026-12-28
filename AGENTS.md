# 本工程的 pstack 开发预算

在本仓库使用 pstack（含 poteto-mode、arena、swarm 和 interrogate）时，优先使用下表选择子代理模型和推理强度。技能中对 `~/.agents/pstack-models.md` 的角色配置引用以本表为准。仅在角色未列出时回退到用户级配置。调整本工程预算时只更新此处。

在允许调用子代理时，将 `<model> <effort>` 分别传给 `spawn_agent` 的 `model` 和 `reasoning_effort`，并设置 `fork_turns="none"`。遇到 `inherit-parent` 或 `auto` 时沿用主对话模型，省略模型和推理强度参数。跨厂商裁判池跳过这两种别名，没有合格候选时跳过裁判。

```text
# defaults: 3
# budget: medium (high)
feature, refactoring: gpt-6.3-astra high
bug-fix: gpt-6.3-astra high
perf-issue: gpt-6.3-astra high
hillclimb: gpt-6.3-astra high
judgment and prose: gpt-6.3-astra high
arena runners: gpt-6.2-sol medium, gpt-6.3-astra medium, gpt-6.2-astra high
arena cross-judge pool: inherit-parent, inherit-parent
swarm workers: gpt-6.2-sol medium
interrogate reviewers: gpt-6.2-sol medium, gpt-6.3-astra medium, gpt-6.2-astra high
```
