# GitHub Issues

需求和任务统一记录在 cmz488/emberprobe_lab。每次会话首次建单前，
用 `gh repo view --json nameWithOwner` 核对目标。不要向 EmberProbe 上游自动发单。

- 用 `gh issue create` 发布，用 `gh issue list` 和 `gh issue view <编号> --comments` 查询。
- 用 `--parent` 和 `--blocked-by` 记录父任务及阻塞关系。
  不支持时在正文写 `Part of #编号` 和 `Blocked by: #编号`。
- 用 `gh issue edit` 调整标签。先用 `gh issue comment` 说明结论，再执行 `gh issue close`。
- 使用 wayfinder 时，按地图顺序领取首个未关闭、无人负责且无未解决阻塞的子任务。
  完成后把结论和链接写回地图。

**PRs as a request surface: no.**
