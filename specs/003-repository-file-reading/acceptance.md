# 仓库读取验收记录

验证使用独立的本机 PostgreSQL 测试库，以及可控制提交、授权和下载内容的模拟 GitHub 服务。读取与安全测试使用临时目录中的真实文件。控制台通过组件数据测试和生产构建验证。

| 场景 | 可重复验证入口 | 检查内容 |
| --- | --- | --- |
| AC-01 | test_codeagent_repository_reader.py、test_codeagent_repository_runtime.py | 中文、BOM、实际行号和工具结果 |
| AC-02 | test_gateway_mcp_reads_pinned_repository_after_default_changes | 同名文件归属、固定提交、禁止服务索引 |
| AC-03 | test_search_real_sources_redacts_and_distinguishes_incomplete_coverage | 命中包含相对路径，文件名请求绑定当前项目 |
| AC-04 | test_directory_pagination_scoped_sorted_and_invalidated | 稳定排序、分页、变更后游标失效 |
| AC-05 | test_window_limits_and_long_final_line_are_reported、test_output_boundary_keeps_line_cursor_and_public_limit_code | 行数与字节预算、续读和下游裁剪 |
| AC-06 | test_empty_or_past_end_returns_no_range、test_range_validation | 空文件、EOF、非法区间 |
| AC-07 | test_unsupported_targets_fail_without_partial_evidence | 二进制、编码、文件大小和路径类型 |
| AC-08 | test_three_tools_share_path_boundary、test_reject_unsafe_entries_and_discard_staging | 目录、搜索、读取的共同边界和归档防逃逸 |
| AC-09 | test_cached_and_archived_results_require_current_repository_access、test_repository_runtime_checkpoint_revalidates_access_before_saved_output | 撤权后的缓存、归档和恢复 |
| AC-10 | test_change_during_read_discards_results、test_source_preserves_raw_hash_and_returns_real_visible_lines | 读取中替换与续读哈希冲突 |
| AC-11 | test_worker_takeover_after_commit_pin_reuses_original_commit、test_repository_runtime_resumes_saved_read_without_rereading | 提交锁定后的中断和已保存结果恢复 |
| AC-12 | test_search_real_sources_redacts_and_distinguishes_incomplete_coverage、test_fail_closed_on_each_resource_limit | 扫描不完整、超时与资源上限 |
| AC-13 | test_repository_answers_have_no_unverified_preview_or_public_draft、test_trusted_context_and_snapshot_cannot_be_overridden | 外部内容无权更改可信绑定，隐藏未经验证草稿 |
| AC-14 | test_unmounted_cache_and_unsafe_git_tree_fail_without_archive_download、test_missing_transport_binding_never_reads_service_repository | 未挂载与缺失绑定失败 |
| AC-15 | test_codeagent_repository_evidence.py、test_codeagent_verifier.py | 未读行、不同版本、部分文件、空文件与测试成功声明 |
| AC-16 | test_codeagent_mcp_service.py、test_codeagent_agent_runtime.py、test_codeagent_fork_api.py | 既有工具、普通问答、派生任务 |
| AC-17 | test_setting_survives_session_deletion_while_old_task_retains_commit | 跨会话和删除来源后的设置持久化 |
| AC-18 | test_gateway_mcp_reads_pinned_repository_after_default_changes | 默认设置更新后旧绑定保持 |
| AC-19 | test_only_explicit_current_user_instructions_can_change_setting | 他人引用、多个地址和显式设置 |
| AC-20 | test_racing_first_operations_compare_the_observed_version、test_user_isolation_and_account_deletion_clear_owned_records | 真实数据库并发首次设置和用户隔离 |
| AC-21 | test_failed_task_transaction_preserves_setting_and_receipts、test_reject_non_root_addresses | 非法输入、事务失败和保存回执 |
| AC-22 | test_clear_and_replay_never_restore_a_previous_address | 清除、旧请求重放和版本冲突 |
| AC-23 | test_gateway_mcp_reads_pinned_repository_after_default_changes、test_cache_loss_rebuilds_exact_commit_and_fails_cleanly_when_gone | 分支推进和同提交重建 |
| AC-24 | test_codeagent_repository_snapshot.py | 网络目标、重定向、下载限额、私有授权、LFS 与子模块 |

全部测试路径位于仓库的 tests 目录。数据库测试通过环境变量 VIBE_TEST_POSTGRES_URL 指向独立的本机测试库。

2026-12-05 的最终验证结果如下，各组按测试文件去重统计。

- 快照、读取、证据和工作区安全共 132 项通过，3 项因 Windows 平台能力跳过。
- PostgreSQL 仓库设置与迁移共 8 项通过，仓库运行时集成共 13 项通过。
- 原有 MCP、AgentRuntime 和取消安全点共 34 项通过。
- 网关、RBAC、任务接口、派生任务、Verifier、上下文与 Checkpoint 兼容性回归共 198 项通过。
- 控制台测试共 51 项通过，Vite 生产构建成功。
- Python 编译检查和 git diff --check 通过。

数据库集成验证使用真正的事务、并发连接、迁移升级与回退。测试最初因沙箱禁止本机套接字连接失败，获得执行授权后在相同专用数据库重跑通过。

最终独立审查发现的无工具证据答复、空文件行号引用、Unicode 区间漏检已修复并加入回归。输出预算不足现在作为失败落库，工具重放与最终交付均重新检查当前访问权限。

## 实施决定

第一版接受 GitHub HTTPS 根地址。私有凭据通过服务端只读 Secret 文件按租户与稳定账号 ID 配置。功能默认启用，缓存绝对路径必须显式配置。仓库任务隐藏未经验证的模型草稿，并在恢复、工具调用、缓存重放及最终交付前重新校验权限。

## 验证范围

远端故障与权限场景通过模拟 GitHub 响应复现。真实 GitHub 私有仓库、生产 K8s 挂载和真实模型自动选工具仍需要部署环境验收。上述自动测试提供可重复的组件和集成证据。
