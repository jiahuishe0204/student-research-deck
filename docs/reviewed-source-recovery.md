# 审阅后恢复旧 P3 补检

此运维入口只适用于第一轮补检已经执行、旧查询丢失主题锚、来源质量门仍失败、且尚未进入 P4 的任务。恢复使用同一任务和检查点，最多新增两条经过审核的公开检索。Worker 继续按正常任务预算和质量门执行。

先从仓库根目录查看任务检查点。此操作只读，输出任务编号、主题、版本、任务所有者编号、检查点哈希及历史查询。

```sh
python -m scripts.recover_reviewed_sources --inspect-task "$REVIEWED_SOURCE_TASK_ID"
```

用返回的 `task_id`、`plan_sha256` 和 `checkpoint` 准备审阅文件，文件不进入仓库。字段如下。

- `version` 为 `1`，`task_id` 为原任务编号。
- `plan_sha256` 是已保存 P2 `result.data` 的哈希。
- `checkpoint` 包含第一轮 P3 补检的 `job_id`、`job_key`（`P3:screen:supplement:1`）、`payload_sha256` 和 `result_sha256`。后两个字段对数据库保存的完整 JSON 对象分别取哈希。
- `anchors` 含一至两个经审核的简短英文主题锚。`queries` 含一至两条带至少一个完整主题锚的英文检索式。`reason` 记录此旧查询需要修复的原因。

哈希使用 `production_task_queue.source_snapshot_sha256`。JSON 对象键排序，UTF-8 保留原字符，分隔符无空格，数组顺序保持原样。

从仓库根目录运行预检。连接串可通过私密标准输入管道和 `--dsn-stdin` 提供，或在真实交互式终端用 `--dsn-prompt` 隐藏读取；也可以已在进程环境中注入 `RESEARCHDESK_RECOVERY_DATABASE_URL`。三种方式只能用一种。`--dsn-prompt` 在无 TTY 或无法保证无回显时会拒绝读取。运维人员已核实任务属于主理人不限次快速版时，可以显式传入 `--owner-unlimited-fast-user-id`。

```sh
python -m scripts.recover_reviewed_sources --review /secure/path/review.json
```

若从 Safari 复制已遮罩的 Neon Connect DSN，应在终端提示中粘贴，不要把连接串放入命令参数：

```sh
python -m scripts.recover_reviewed_sources --review /secure/path/review.json --dsn-prompt
```

核对输出中的任务、检查点、新旧查询和资格模式。`uncertain_queries` 表示只见于输入或继承的查询历史、没有对应实际检索结果新增记录的查询，同样避开重复。先确认正式 Worker 包能够读取 `source_query_review`，然后用同一审阅文件和预检哈希应用。

```sh
python -m scripts.recover_reviewed_sources --review /secure/path/review.json \
  --apply --expect-preview-sha256 "$REVIEWED_SOURCE_PREVIEW_SHA256"
```

应用在一个事务内重新校验、按需保留体验资格、创建唯一的 `P3:screen:supplement:2` 作业并恢复任务队列状态。重复提交相同审阅返回原作业编号，检查点、预检或审阅发生冲突时拒绝。入队后由定时 Worker 领取，进度仍通过现有任务入口查看。
