"""变异清单：每条变异都是一处行为缺陷，应当被现有测试发现。

设计约束（来自实测教训）：

1. `rationale` 必填。审查变异时要能回答「为什么这处改动应该被测试发现」。
   普查中有 4 个变异因为改了不影响结果的位置而无效，`rationale` 是防止重犯的手段。
2. 每条变异修改后，相关测试必须变红（KILLED）。不变红说明测试有缺口。
3. 不改函数名、不改冗余防御、不改未被调用的分支——那些不改变可观测行为，杀不死没有意义。
4. `line` 可选。同一个 `old` 在文件里出现多次时必须指定行号（1-based），
   否则运行器拒绝执行该条，避免改错地方。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Mutant:
    name: str
    path: str
    old: str
    new: str
    tests: tuple[str, ...]
    rationale: str
    line: int | None = None


MUTANTS: tuple[Mutant, ...] = (
    Mutant(
        name="files分页上界放开",
        path="src/aria2deck/api/files.py",
        old="    page_size: int = Query(default=20, ge=1, le=100),",
        new="    page_size: int = Query(default=20, ge=1, le=10**9),",
        tests=("tests/api/test_files.py",),
        rationale=(
            "分页上界是输入校验：放宽后 page_size=101 应被拒绝却会被接受。"
            "同文件出现两处相同文本，必须按行号定位到 list_files。"
        ),
        line=98,
    ),
    Mutant(
        name="文件搜索truncated反转",
        path="src/aria2deck/api/files.py",
        old="            truncated=truncated,",
        new="            truncated=not truncated,",
        tests=("tests/api/test_files.py",),
        rationale="搜索结果截断标记反转会误导前端分页，测试断言了 truncated is False。",
    ),
    Mutant(
        name="匿名放行",
        path="src/aria2deck/api/dependencies.py",
        old='        raise DomainError(ErrorCode.UNAUTHENTICATED, "请先登录")',
        new="        return None  # type: ignore[return-value]",
        tests=("tests/api/test_auth.py", "tests/api/test_files.py"),
        rationale=(
            "认证守卫放行匿名是越权风险最高的一处，删除后未认证请求应返回 401 却会进入业务逻辑。"
        ),
    ),
    Mutant(
        name="请求体上限放宽10倍",
        path="src/aria2deck/api/request_body_limit.py",
        old="MAX_HTTP_REQUEST_BODY_BYTES = 16 * 1024 * 1024",
        new="MAX_HTTP_REQUEST_BODY_BYTES = 160 * 1024 * 1024",
        tests=("tests/api/test_request_body_limit.py",),
        rationale="16MiB 上限是资源保护边界，放宽后超限请求会被接受而非 413。",
    ),
    Mutant(
        name="分享密码校验恒真",
        path="src/aria2deck/domain/shares.py",
        old="    if not verify_share_password(share_code, password, expected_hash):",
        new="    if False:",
        tests=("tests/domain/test_shares.py", "tests/api/test_public_shares.py"),
        rationale="密码校验失效会让任何人访问受保护分享，错误密码应返回 401 却会放行。",
    ),
    Mutant(
        name="分享过期判定恒假",
        path="src/aria2deck/domain/shares.py",
        old=(
            "    if share.expires_at_ms is not None and now_ms >= share.expires_at_ms:\n"
            "        return ShareStatus.EXPIRED"
        ),
        new="    if False:\n        return ShareStatus.EXPIRED",
        tests=("tests/domain/test_shares.py", "tests/api/test_public_shares.py"),
        rationale="过期分享应拒绝访问；判定失效后过期链接永久有效。",
    ),
    Mutant(
        name="配额不足不拦截",
        path="src/aria2deck/infrastructure/sqlite/repositories/quota.py",
        old='            raise DomainError(ErrorCode.QUOTA_EXCEEDED, "用户配额不足")',
        new="            pass",
        tests=("tests/application", "tests/api"),
        rationale="配额是资源公平性边界；不拦截会导致无限占用磁盘。",
    ),
    Mutant(
        name="取消失败仍标记确认",
        path="src/aria2deck/application/downloads/commands.py",
        old=(
            "                        except DomainError:\n"
            "                            stop_confirmed = False"
        ),
        new=(
            "                        except DomainError:\n"
            "                            stop_confirmed = True"
        ),
        tests=("tests/application/test_download_command_edges.py", "tests/api/test_downloads.py"),
        rationale=(
            "停止失败必须如实上报；谎报确认会让上层误以为资源已释放，"
            "测试断言了 result.stop_confirmed is False。"
        ),
    ),
    Mutant(
        name="lifecycle停止失败不写uncertain",
        path="src/aria2deck/application/downloads/lifecycle.py",
        old="                await self.repository_factory(uow).mark_stop_uncertain(attempt.id)",
        new="                pass",
        tests=("tests/application/test_download_lifecycle.py",),
        rationale=(
            "lifecycle 的 _stop_failed 没有 cancel_subscription 兜底，"
            "删除后 attempt 会停在错误状态，恢复逻辑将无法重试。"
        ),
    ),
    Mutant(
        name="改名同名冲突不检测",
        path="src/aria2deck/infrastructure/sqlite/repositories/content.py",
        old='        raise DomainError(ErrorCode.DUPLICATE_RESOURCE, "同名文件或活动任务已存在")',
        new="            pass",
        tests=("tests/api/test_files.py", "tests/infrastructure/sqlite/test_sqlite_content.py"),
        rationale="同名冲突放行会造成用户文件重名，后续按名访问产生歧义。",
    ),
    Mutant(
        name="分页状态过滤漏掉终态分支",
        path="src/aria2deck/infrastructure/sqlite/repositories/downloads.py",
        old="                _EFFECTIVE_TASK_STATUS.in_([status.value for status in statuses])",
        new="                task_subscriptions.c.status.in_([status.value for status in statuses])",
        tests=("tests/infrastructure/sqlite/test_sqlite_downloads.py",),
        rationale=(
            "分页下推用有效状态（订阅终态 + attempt 终态映射）过滤；"
            "只用订阅态会漏掉 attempt 已终态但订阅态未同步的任务，"
            "与全量投影后过滤的语义不一致。"
        ),
    ),
    Mutant(
        name="端点漏挂认证依赖",
        path="src/aria2deck/api/files.py",
        old="    principal: Principal = Depends(required_principal),\n    service: LibraryQueryService = Depends(library_queries),",
        new="    principal: Principal | None = None,\n    service: LibraryQueryService = Depends(library_queries),",
        tests=("tests/api/test_endpoint_auth_matrix.py",),
        rationale=(
            "认证是逐端点手写的，漏挂不会有任何现有测试变红（这正是冒烟门禁存在的理由）。"
            "变异后静态判定与动态未认证请求都必须变红，否则门禁形同虚设。"
        ),
        line=101,
    ),
    Mutant(
        name="分页total多算一条",
        path="src/aria2deck/infrastructure/sqlite/repositories/downloads.py",
        old="        return [self._task(row) for row in result.mappings().all()], total",
        new="        return [self._task(row) for row in result.mappings().all()], total + 1",
        tests=("tests/infrastructure/sqlite/test_sqlite_downloads.py",),
        rationale="分页 total 直接影响前端页数；多算一条会让最后一页出现空页。",
    ),
    Mutant(
        name="链接缓存满仍淘汰写新",
        path="src/aria2deck/application/library/download_links.py",
        old=(
            "        if len(self._tokens) >= self.capacity:\n"
            "            return False\n"
            "        self._tokens[digest] = record\n"
        ),
        new=(
            "        if len(self._tokens) >= self.capacity:\n"
            "            oldest = next(iter(self._tokens))\n"
            "            self._drop(oldest, self._tokens[oldest])\n"
            "        self._tokens[digest] = record\n"
        ),
        tests=("tests/application/test_download_links.py",),
        rationale=(
            "容量旁路是本次设计的核心承诺：满容量只跳过缓存写入，链接在数据库里仍有效。"
            "改成淘汰旧条目后，`cache()` 由返回 False 变成 True 并踢掉一条有效缓存，"
            "`test_capacity_bypass_never_invalidates_cached_or_uncached_links` 直接断言了"
            "False 返回值与两条旧链接仍可命中，因此必须变红。"
        ),
    ),
    Mutant(
        name="撤销触发器漏掉凭证代数",
        path="src/aria2deck/infrastructure/sqlite/schema.py",
        old=(
            "    WHEN NEW.status <> 'active' OR NEW.pending_delete <> 0\n"
            "       OR NEW.credential_generation <> OLD.credential_generation\n"
        ),
        new="    WHEN NEW.status <> 'active' OR NEW.pending_delete <> 0\n",
        tests=("tests/infrastructure/sqlite/test_download_link_tokens.py",),
        rationale=(
            "改密/管理员重置只递增 `users.credential_generation`，状态列不变；"
            "去掉这一支后 token 行会活到自然过期，改密后的旧链接在数据库里仍然可恢复。"
            "准入虽会再比对一次代数，但那是第二层防御，"
            "`test_user_state_and_credential_changes_revoke_tokens_in_the_same_transaction` "
            "的代数参数化用例断言了行被同事务删除，因此必须变红。"
        ),
    ),
    Mutant(
        name="链接验证每次都计匿名限流",
        path="src/aria2deck/api/files.py",
        old="    if check.database_miss:\n        limiter.check_public(client)\n",
        new="    limiter.check_public(client)\n",
        tests=("tests/api/test_download_links.py",),
        rationale=(
            "PT-10 要求只有数据库确认无效才计入匿名公开限流桶，合法链接的数据库恢复不消耗额度。"
            "取消 guard 后每个下载请求都会扣一次额度，"
            "`test_invalid_links_consume_public_rate_limit_but_valid_links_do_not` 在桶打满后"
            "断言合法链接仍为 200，变异后应变成 429，因此必须变红。"
        ),
    ),
    Mutant(
        name="nginx-download 内部目录路径丢失",
        path="src/aria2deck/application/library/models.py",
        old="        if self.entry_relative_path is not None:",
        new="        if False:",
        tests=("tests/application/test_library_services.py", "tests/api/test_download_links.py"),
        rationale=(
            "目录条目的真实文件位于对象根目录下的相对路径。丢失该段会让 Nginx 打开目录而非文件，"
            "应用与 API 测试都断言了完整内部 URI，因此必须变红。"
        ),
    ),
    Mutant(
        name="nginx-download 交接期限退化为当前时间",
        path="src/aria2deck/infrastructure/sqlite/repositories/content.py",
        old="        handoff_until_ms = now_ms + grace_ms",
        new="        handoff_until_ms = now_ms",
        tests=("tests/application/test_library_recovery.py",),
        rationale=(
            "交接期限退化为当前时间会让授权到 Nginx 打开文件之间失去保护，"
            "恢复测试要求登记后在到期前保留、到期后回收，因此必须变红。"
        ),
    ),
    Mutant(
        name="library-download-performance 条件更新漏掉用户状态",
        path="src/aria2deck/infrastructure/sqlite/repositories/download_links.py",
        old="            .where(valid_user)\n            .values(last_used_ms=now_ms)",
        new="            .values(last_used_ms=now_ms)",
        tests=("tests/application/test_library_services.py",),
        rationale=(
            "触发器只能删除变更时已经存在的 token，冻结后伪造的存量行仍必须被 users EXISTS 拒绝。"
            "测试先冻结再插入 token，缺少该谓词会错误准入。"
        ),
    ),
    Mutant(
        name="删除候选丢失墓碑分支",
        path="src/aria2deck/infrastructure/sqlite/repositories/content.py",
        old=(
            "        tombstoned = (\n"
            "            await self.connection.execute(\n"
            "                select(*columns).where(\n"
            "                    content_objects.c.deletion_state == ContentDeletionState.TOMBSTONED\n"
            "                )\n"
            "            )\n"
            "        ).all()"
        ),
        new="        tombstoned = ()",
        tests=("tests/infrastructure/sqlite/test_sqlite_library.py",),
        rationale=(
            "拆分 OR 查询后 tombstoned 与 pending_delete 是两条独立分支：丢掉墓碑分支后，"
            "已写墓碑的内容永远不会被 finalize，物理文件与 content_objects 行都留在盘上，"
            "删除状态机卡在 tombstoned。等价测试把新实现的结果与旧 OR 查询逐行比对，"
            "分支测试固定了墓碑必须进入候选，因此必须变红。"
        ),
    ),
    Mutant(
        name="pack_shape_index_unusable",
        path="src/aria2deck/infrastructure/sqlite/repositories/packs.py",
        old=(
            "    return pack_jobs.c.status.in_(\n"
            "        [\n"
            "            bindparam(f\"dispatch_status_{index}\", status.value, type_=String, "
            "literal_execute=True)\n"
            "            for index, status in enumerate((PackStatus.PENDING, PackStatus.PACKING))\n"
            "        ]\n"
            "    )"
        ),
        new="    return pack_jobs.c.status.is_not(None)",
        tests=("tests/infrastructure/sqlite/test_sqlite_packs.py",),
        rationale=(
            "这处合取项存在的唯一目的就是让 SQLite 认出查询落在 ix_pack_jobs_dispatch 的部分索引"
            "谓词内。换成 status IS NOT NULL 后条件恒为真、候选集合完全不变，功能测试照样绿，"
            "但计划退回 SCAN pack_jobs，忙检与认领每秒各扫一次全表——这正是最初那版实现的问题。"
            "新测试对仓储真正下发的语句与参数做 EXPLAIN 并断言命中该索引，因此必须变红。"
        ),
    ),
    Mutant(
        name="stats系统暂停记成已暂停",
        path="src/aria2deck/infrastructure/sqlite/repositories/downloads.py",
        old=(
            "        SubscriptionStatus.QUEUED.value,\n"
            "    ),\n"
            "    else_=_EFFECTIVE_TASK_STATUS,\n"
            ")"
        ),
        new=(
            "        _EFFECTIVE_TASK_STATUS,\n"
            "    ),\n"
            "    else_=_EFFECTIVE_TASK_STATUS,\n"
            ")"
        ),
        tests=("tests/application/test_download_stats.py",),
        rationale=(
            "统计 CASE 里把 paused 调整成 queued 的那一步是投影语义的唯一复刻点：去掉后"
            "admission_paused / metadata_admission_paused 的暂停任务被算成 paused，"
            "而用户界面（列表、RPC globalStat）都显示排队中，两者计数不一致。"
            "等价测试逐字段比较新旧 TaskStats，暂停夹具专门覆盖这两种系统暂停码，因此必须变红。"
        ),
    ),
    Mutant(
        name="stats活跃筛选漏掉尝试终态",
        path="src/aria2deck/infrastructure/sqlite/repositories/downloads.py",
        old=(
            "            .where(\n"
            "                download_attempts.c.status.not_in(\n"
            "                    [attempt.value for attempt in ATTEMPT_TERMINAL_TO_SUBSCRIPTION]\n"
            "                )\n"
            "            )"
        ),
        new="            .where(download_attempts.c.status.is_not(None))",
        tests=("tests/application/test_download_stats.py",),
        rationale=(
            "活跃筛选是 `_EFFECTIVE_TASK_STATUS == active` 的等价改写：订阅 active 且尝试"
            "非终态。去掉尝试终态那一条后，已完成的尝试仍会被算成活跃，脏观测中的速度被"
            "计进统计，而列表与 RPC 显示的是已完成。穷举测试覆盖 8x7 状态组合，必须变红。"
        ),
    ),
    Mutant(
        name="stats非终态计数漏掉补集过滤",
        path="src/aria2deck/infrastructure/sqlite/repositories/downloads.py",
        old=(
            "                .where(task_subscriptions.c.user_id == user_id)\n"
            "                .where(task_subscriptions.c.status.in_(_NON_TERMINAL_STATUS_VALUES))\n"
            "                .group_by(_STAT_TASK_STATUS)"
        ),
        new=(
            "                .where(task_subscriptions.c.user_id == user_id)\n"
            "                .group_by(_STAT_TASK_STATUS)"
        ),
        tests=("tests/application/test_download_stats.py",),
        rationale=(
            "统计把计数拆成终态段与非终态段后，两段必须按状态互补划分。去掉非终态段的"
            "补集过滤会让该段遍历该用户的全部行，终态计数被终态段与非终态段各算一次，"
            "历史任务越多总数越大；等价测试逐字段比较新旧 TaskStats，数据库分布覆盖"
            "「终态占绝大多数」，因此必须变红。"
        ),
    ),

    Mutant(
        name="升级索引步骤去掉IF NOT EXISTS",
        path="src/aria2deck/infrastructure/sqlite/upgrade.py",
        old='    return index_statement(name).replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1)',
        new="    return index_statement(name)",
        tests=("tests/infrastructure/sqlite/test_startup_upgrade.py",),
        rationale=(
            "升级步骤必须可重复执行：进程在步骤中途中断后重启会重跑该步骤。去掉 IF NOT EXISTS "
            "后，第二次执行同一步骤会因「index already exists」失败，启动将永久卡在升级上；"
            "幂等重跑与中断续跑用例都会变红。"
        ),
    ),
    Mutant(
        name="启动跳过自动升级",
        path="src/aria2deck/infrastructure/sqlite/bootstrap.py",
        old="    try:\n        await upgrade_to_current(database.path)",
        new="    try:\n        pass  # 变异：跳过自动升级",
        tests=("tests/test_health.py", "tests/infrastructure/sqlite/test_startup_upgrade.py"),
        rationale=(
            "启动自动升级是本轮核心行为：跳过它，(5,0) 库不会被升级，随后的完整结构校验会因"
            "缺列与缺索引拒绝启动；「升级后才服务」与启动升级用例都会变红。"
        ),
    ),
    Mutant(
        name="慢速模式漏掉未清理终态条件",
        path="src/aria2deck/infrastructure/sqlite/repositories/downloads.py",
        old="                    _exists(_terminal_cleanup()),",
        new="                    False,  # 变异：预判忽略未清理终态",
        tests=("tests/application/test_download_lifecycle.py", "tests/infrastructure/sqlite/test_sqlite_downloads.py"),
        rationale=(
            "慢速模式的判定必须把未清理终态当成待办：漏掉这个条件后，无 live 任务时终态清理"
            "要等到下一个 live 任务出现才会执行，result_consumed_at_ms 永远不写；三条件表驱动的"
            "uncleaned 行与「出现未清理终态后下一轮回常规轮」用例都会变红。"
        ),
    ),
    Mutant(
        name="恢复预判收紧为只看提交候选",
        path="src/aria2deck/application/downloads/recovery.py",
        old="            if not submissions and not stops:",
        new="            if not submissions:  # 变异：预判忽略不确定停止",
        tests=("tests/application/test_recovery_edges.py", "tests/application/test_worker_read_before_write.py"),
        rationale=(
            "只读预判的谓词必须是写路径候选的起集：收紧成只看提交候选后，只有 uncertain 停止"
            "待确认时会被当成空闲直接返回，backend.stop 永不确认；只有停止候选的恢复用例会变红。"
        ),
    ),
    Mutant(
        name="stop把所有code1当GID缺失",
        path="src/aria2deck/infrastructure/aria2_submission.py",
        old='        return self.code == 1 and "not found" in (self.message or "").lower()',
        new="        return self.code == 1",
        tests=("tests/infrastructure/test_aria2_submission.py",),
        rationale=(
            "aria2 对「GID 不存在」和「secret 错误」都返回 code=1；去掉 message 判断后 "
            "Unauthorized 也会被当成已停止，secret 配错时 uncertain 停止会被误确认并清理目录。"
        ),
    ),
    Mutant(
        name="stop的GID缺失判断恒假",
        path="src/aria2deck/infrastructure/aria2_submission.py",
        old='        return self.code == 1 and "not found" in (self.message or "").lower()',
        new="        return False",
        tests=("tests/infrastructure/test_aria2_submission.py",),
        rationale=(
            "判断恒假等于回到修复前：aria2 重启丢会话后 stop 永远抛 INVALID_STATE，"
            "uncertain 停止永不收敛、终态目录永不清理。"
        ),
    ),
    Mutant(
        name="公网校验不提取NAT64内嵌IPv4",
        path="src/aria2deck/infrastructure/http.py",
        old=(
            "        if address in _NAT64_WELL_KNOWN:\n"
            "            address = ipaddress.IPv4Address(address.packed[-4:])\n"
        ),
        new="",
        tests=("tests/infrastructure/test_safe_http.py",),
        rationale=(
            "去掉内嵌 IPv4 提取等于回到修复前：is_global 对整个 64:ff9b::/96 放行，"
            "64:ff9b::a00:1 这类 NAT64 私网地址会重新通过预检、URL 字面量与 DNS 结果校验。"
        ),
    ),
    Mutant(
        name="公网校验放行IPv4兼容地址",
        path="src/aria2deck/infrastructure/http.py",
        old="        if address in _IPV4_COMPATIBLE:\n",
        new="        if False:\n",
        tests=("tests/infrastructure/test_safe_http.py",),
        rationale=(
            "已废弃的 ::/96 兼容地址在 Python 3.12 下 is_global 为 True，"
            "去掉整体拒绝后 ::127.0.0.1 会通过预检与 DNS 结果校验。"
        ),
    ),
    Mutant(
        name="三段探测无长度不拒绝",
        path="src/aria2deck/infrastructure/http.py",
        old="                raise _upstream_error(UPSTREAM_SIZE_UNDECLARED)",
        new="                return PreflightOutcome(final_url, None)",
        tests=(
            "tests/infrastructure/test_safe_http.py",
            "tests/infrastructure/test_safe_http_wire.py",
        ),
        rationale=(
            "三段都拿不到长度的 HTTP 来源若不拒绝，就以 declared_size=None 进入登记，"
            "max_task_size 对它失效，「HTTP 来源的 declared_size 不再为 None」的预检契约被打破。"
            "两组 rejects_when_all_probes_undeclared、range_head_branches 的 HEAD 405 与 HEAD 无长度两组、"
            "线缆级 rejected 场景都断言抛 UPSTREAM_FAILURE。"
        ),
    ),
    Mutant(
        name="confirm只比gid不认状态",
        path="src/aria2deck/infrastructure/aria2_submission.py",
        old=(
            "        return (\n"
            "            isinstance(result, dict)\n"
            '            and result.get("gid") == gid\n'
            '            and result.get("status") in ("active", "paused", "waiting")\n'
            "        )"
        ),
        new='        return isinstance(result, dict) and result.get("gid") == gid',
        tests=("tests/infrastructure/test_aria2_submission.py",),
        rationale=(
            "forceRemove 过的 gid，tellStatus 仍回带 gid、status=removed 的字典；只比 gid 会把它当成已提交，"
            "恢复路径跳过预检与同 gid 重提直接 mark_submitted，随后 reconcile_live 看到 removed 删掉下载目录。"
            "参数化用例对 removed / complete / error / 缺 status 四组断言 False。"
        ),
    ),
    Mutant(
        name="注册判据忽略文件归属",
        path="src/aria2deck/domain/downloads.py",
        old="    if subscription_status is SubscriptionStatus.COMPLETED and owns_content:",
        new="    if subscription_status is SubscriptionStatus.COMPLETED:",
        tests=("tests/application/test_download_command_edges.py", "tests/domain/test_downloads.py"),
        rationale=(
            "「用户拥有内容」的事实源是 user_files 而不是订阅状态；去掉 owns_content 后，"
            "删文件再提交会被判成 DUPLICATE 并返回一条文件已不存在的旧任务，用户无法重新下载。"
        ),
    ),
    Mutant(
        name="RPC密文不可解时中断认证",
        path="src/aria2deck/application/accounts/service.py",
        old=(
            '                logger.warning("RPC 密文无法解密，跳过该用户 user_id=%s", user.id)\n'
            "                continue"
        ),
        new="                raise",
        tests=("tests/application/test_account_service.py",),
        rationale=(
            "密文不可解只说明该用户不可能匹配；中断遍历会让排在后面的所有用户都无法用 RPC secret 认证，"
            "调用方只能看到「令牌无效」，掩盖了数据问题。"
        ),
    ),
    Mutant(
        name="停止确认不再幂等",
        path="src/aria2deck/infrastructure/sqlite/repositories/downloads.py",
        old='            .where(download_attempts.c.submission_state.in_(("uncertain", "submitted")))',
        new='            .where(download_attempts.c.submission_state == "uncertain")',
        tests=("tests/infrastructure/sqlite/test_download_write_edges.py",),
        rationale=(
            "cancel 在锁外与 recover 的 stops 循环可能并发确认同一 GID；去掉幂等后后到者抛 INVALID_STATE，"
            "而 run_worker 是裸 while True，恢复 worker 会直接死掉。"
        ),
    ),
    Mutant(
        name="attempt锁最后一个使用者离开后不删除",
        path="src/aria2deck/application/downloads/lifecycle.py",
        old=(
            "            if not refs:\n"
            "                del self._lock_refs[attempt_id]\n"
            "                self._locks.pop(attempt_id, None)"
        ),
        new="            pass",
        tests=("tests/application/test_download_lifecycle.py",),
        rationale=(
            "锁条目只增不删会让每个历史任务常驻一个 asyncio.Lock；"
            "测试断言终态收敛后 _locks 与 _lock_refs 都为空。"
        ),
    ),
    Mutant(
        name="终态清理不丢弃观测",
        path="src/aria2deck/application/downloads/lifecycle.py",
        old=(
            "        # 观测是活跃下载的内存快照，attempt 终态即失效；不清会让历史任务随任务数线性常驻。\n"
            "        self.observations.discard(attempt.gid)\n"
            "        if attempt.result_consumed_at_ms is not None:"
        ),
        new="        if attempt.result_consumed_at_ms is not None:",
        tests=("tests/application/test_download_lifecycle.py",),
        rationale="含文件列表的观测随历史任务数线性常驻内存；测试断言完成/失败收敛后观测为空。",
    ),
    Mutant(
        name="失败收尾不丢弃观测",
        path="src/aria2deck/application/downloads/lifecycle.py",
        old=(
            "        self._missing_since.pop(attempt.id, None)\n"
            "        self.observations.discard(attempt.gid)\n"
        ),
        new="        self._missing_since.pop(attempt.id, None)\n",
        tests=("tests/application/test_download_lifecycle.py",),
        rationale=(
            "cleanup=False 的失败（清单不可用、文件留在盘上）不走 _cleanup_terminal，"
            "只能靠 _fail 自己丢弃观测；测试断言该路径收敛后观测为空。"
        ),
    ),
    Mutant(
        name="种子长度前缀int不捕获ValueError",
        path="src/aria2deck/domain/torrents.py",
        old=(
            "        try:\n"
            "            length = int(raw_length)\n"
            "        except ValueError:\n"
            "            # Python 3.11+ 对超过 4300 位的十进制串抛 ValueError，与整数分支同样按非法输入处理。\n"
            "            raise _invalid() from None"
        ),
        new="        length = int(raw_length)",
        tests=("tests/domain/test_torrents.py",),
        rationale=(
            "超过 4300 位的长度前缀会让 int() 抛 ValueError 穿透领域层，接口返回 500 而不是 422；"
            "参数化用例断言它必须是 DomainError。"
        ),
    ),
    Mutant(
        name="监听重连退避不重置",
        path="src/aria2deck/application/downloads/lifecycle.py",
        old=(
            "                # 对端主动关闭说明它曾经可用：退避归零，否则稳定运行很久后一次断开仍沿用旧退避。\n"
            "                delay = 1.0\n"
        ),
        new="",
        tests=("tests/application/test_download_lifecycle.py",),
        rationale=(
            "对端关闭后不归零退避，稳定运行很久后一次断开仍要等上次累积的几十秒才重连；"
            "测试断言「失败、失败、对端关闭、失败」序列的退避为 1.5, 2.5, 1.5, 2.5。"
        ),
    ),
    Mutant(
        name="目录条目分页offset不钳制",
        path="src/aria2deck/infrastructure/sqlite/repositories/content.py",
        old="        offset = min(offset, total)\n",
        new="",
        tests=("tests/infrastructure/sqlite/test_sqlite_library.py", "tests/api/test_files.py"),
        rationale=(
            "offset 超出 SQLite int64 时驱动抛 OverflowError，接口返回 500 而不是空页；"
            "仓储测试与 /files/{id}/entries 接口测试都传 page=10**30 断言 200 + 空 items。"
            "同文件出现两处相同文本，必须按行号定位到 list_entries。"
        ),
        line=514,
    ),
    Mutant(
        name="存储对象分页offset不钳制",
        path="src/aria2deck/infrastructure/sqlite/repositories/content.py",
        old="        offset = min(offset, total)\n",
        new="",
        tests=("tests/infrastructure/sqlite/test_sqlite_library.py", "tests/api/test_files.py"),
        rationale=(
            "同目录条目分页：越界 offset 必须返回空页与正确 total，"
            "/storage/files 接口测试传 page=10**30 断言 200 + 空 items。"
            "同文件出现两处相同文本，必须按行号定位到 list_storage_objects。"
        ),
        line=903,
    ),
    Mutant(
        name="确认选择后无条件清requires_selection",
        path="src/aria2deck/infrastructure/sqlite/repositories/downloads.py",
        old="        if state is FollowState.FOLLOWED:\n",
        new="        if True:\n",
        tests=("tests/application/test_download_command_edges.py",),
        rationale=(
            "retarget_follow_task 只在置 FOLLOWED 时清 requires_selection。待选择任务取消后重试走"
            "的是 PENDING_SELECTION，无条件清会让 on_task_retried 紧接着的 save_follow 把 False 落库，"
            "之后再取消再重试就以全部文件直接活动，违背先选文件的偏好；"
            "test_follow_cancel_or_retry_pending_retry_creates_new_pending 断言重试后"
            "record.requires_selection is True。"
        ),
        line=992,
    ),
    Mutant(
        name="BT任务follow状态写死following",
        path="src/aria2deck/infrastructure/sqlite/repositories/downloads.py",
        old="                state=FollowState(row[\"follow_state\"]),\n",
        new="                state=FollowState.FOLLOWING,\n",
        tests=("tests/application/test_download_queries.py", "tests/api/test_downloads.py"),
        rationale=(
            "任务投影对命中 bt_follow_id 的 BT 任务必须读 torrent_follows.state 真实值，"
            "写死 following 会让 pending_selection 任务的前端弹窗不渲染确认按钮，"
            "followed/failed 徽号消失。test_follow_link_source_bt_and_plain 的 bt 与 bt_pending "
            "视图和 test_downloads.py 的 follow 字段用例断言了 followed 与 pending_selection。"
            "同文件出现两处相同文本，必须按行号定位到 _task 的 BT 分支。"
        ),
        line=614,
    ),
    Mutant(
        name="任务失败收口不区分follow状态",
        path="src/aria2deck/application/downloads/follow.py",
        old=(
            "                        follow.state is FollowState.PENDING_SELECTION\n"
            "                        and follow.user_id == user_id\n"
        ),
        new="                        follow.user_id == user_id\n",
        tests=("tests/application/test_download_lifecycle.py",),
        rationale=(
            "任务失败只收口 pending_selection：followed 由取消收口，applying_selection 由 "
            "_recover_follow 带 follow_apply_failed 收口。去掉状态守卫后 _fail 会把 followed 也置 "
            "failed，任务页徽号与两处收口的语义都被覆盖；"
            "test_follow_task_failed_leaves_other_open_states_untouched 的 FOLLOWED 与 "
            "APPLYING_SELECTION 两个参数断言 state 不变，因此必须变红。"
        ),
    ),
    Mutant(
        name="expire_pending终态判定恒假",
        path="src/aria2deck/application/downloads/follow.py",
        old=(
            "                closed = (\n"
            "                    effective_task_status(record.subscription_status, record.attempt_status)\n"
            "                    in TERMINAL_SUBSCRIPTION_STATUSES\n"
            "                )"
        ),
        new="                closed = False",
        tests=("tests/application/test_recovery_edges.py",),
        rationale=(
            "到期 follow 的 BT 任务已终态时必须直接标 expired：判定恒假等于回到修复前，"
            "对终态订阅调 cancel 抛 INVALID_STATE 被吞成 accepted=False，follow 永远停在 "
            "pending_selection，每轮白开一次写事务再回滚；"
            "test_follow_expire_pending_marks_terminal_attempt_expired 的 failed/cancelled/completed "
            "三个参数断言 state is EXPIRED 且 stop_calls 为空，因此必须变红。"
        ),
    ),
    Mutant(
        name="最后管理员删除判定忽略目标可用性",
        path="src/aria2deck/domain/accounts.py",
        old="    if target_is_admin and target_active and admin_count <= 1:",
        new="    if target_is_admin and admin_count <= 1:",
        tests=("tests/application/test_account_service.py", "tests/domain/test_accounts.py"),
        rationale=(
            "目标冻结、锁定或待删除时自身不在可用管理员计数内，count_active_admins 数的是另一名"
            "可用管理员；去掉 target_active and 后，可用管理员 A 删除不可用的管理员 B 会被误拒为 "
            "LAST_ADMIN(409)，回到修复前「不能删除最后一名管理员」与事实不符的状态。"
            "test_unavailable_admin_can_be_removed_by_the_active_admin 的 delete 组与 "
            "test_deleting_an_admin_already_pending_delete_is_accepted 断言放行，"
            "test_unavailable_target_admin_is_not_protected_as_last_admin 断言领域函数不抛，因此必须变红。"
        ),
    ),
    Mutant(
        name="最后管理员降权判定忽略目标可用性",
        path="src/aria2deck/domain/accounts.py",
        old="    if current_is_admin and not new_is_admin and target_active and admin_count == 1:",
        new="    if current_is_admin and not new_is_admin and admin_count == 1:",
        tests=("tests/application/test_account_service.py", "tests/domain/test_accounts.py"),
        rationale=(
            "目标冻结、锁定或待删除时自身不在可用管理员计数内，count_active_admins 数的是另一名"
            "可用管理员；去掉 target_active and 后，可用管理员 A 给冻结或锁定的管理员 B 取消管理员"
            "权限会被误拒为 LAST_ADMIN(409)。"
            "test_unavailable_admin_can_be_removed_by_the_active_admin 的 demote 组断言放行且 B 不再是管理员，"
            "test_unavailable_target_admin_is_not_protected_as_last_admin 断言领域函数不抛，因此必须变红。"
        ),
    ),
    Mutant(
        name="上传种子受auto_follow_bt偏好约束",
        path="src/aria2deck/application/downloads/follow.py",
        old="            force_auto_follow=True,",
        new="            force_auto_follow=False,",
        tests=("tests/api/test_downloads.py",),
        rationale=(
            "用户关掉「自动跟随 BT」后主动上传种子会得到「未创建种子任务，请检查下载偏好后重试」，"
            "test_torrent_upload_ignores_auto_follow_preference[True-paused-pending_selection] 断言 accepted=True 且"
            "follow.state == pending_selection，因此必须变红。"
        ),
    ),
    Mutant(
        name="上传种子用IS NULL命中旧follow",
        path="src/aria2deck/application/downloads/follow.py",
        old="            if source_attempt_id is not None:\n                follow = await repository.get_follow(",
        new="            if True:\n                follow = await repository.get_follow(",
        tests=("tests/api/test_downloads.py",),
        rationale=(
            "get_follow(source_attempt_id=None, user_id) 用 IS NULL 命中同一用户任意一次上传的 follow，"
            "第二次上传不同种子会复用第一次的 BT 任务，test_torrent_upload_twice_creates_two_follows 断言"
            "两次 task_id 不同且 torrent_follows 有两行，因此必须变红。"
        ),
    ),
    Mutant(
        name="上传种子跳过create_torrent限流",
        path="src/aria2deck/application/downloads/commands.py",
        old="        if check_rate_limit:\n            self.rate_limiter.check_create_torrent(user_id=user_id)\n        follow = self.follow",
        new="        follow = self.follow",
        tests=("tests/api/test_downloads.py",),
        rationale=(
            "用户主动上传是用户发起的创建，偏好开时走 plan_uploaded 到 create_torrent(check_rate_limit=False)，"
            "不在入口限流就完全免限流，test_torrent_upload_is_rate_limited_regardless_of_preference[True] 断言"
            "第二次上传 429，因此必须变红。"
        ),
    ),
    Mutant(
        name="plan只接受http来源",
        path="src/aria2deck/application/downloads/follow.py",
        old="        if source.kind not in (\"http\", \"magnet\"):",
        new="        if source.kind != \"http\":",
        tests=("tests/application/test_download_command_edges.py", "tests/application/test_download_lifecycle.py"),
        rationale=(
            "磁力元数据入库后 plan() 直接返回空计划，test_magnet_plan_creates_bt_task 断言磁力源任务产出 BT 任务，"
            "test_magnet_metadata_complete_without_pause_code_ingests 断言入库后对磁力调 plan()，因此必须变红。"
        ),
    ),
    Mutant(
        name="磁力元数据键退回all后缀",
        path="src/aria2deck/domain/downloads.py",
        old="    return f\"{normalized}:metadata\"",
        new="    return f\"{normalized}:all\"",
        tests=("tests/application/test_download_command_edges.py", "tests/domain/test_downloads.py"),
        rationale=(
            "磁力元数据下载与 BT 内容任务共用 all 键时，元数据 complete 后 plan() 建的 BT 任务在 _register 里"
            "命中用户自己的磁力订阅被判 DUPLICATE，bt_task_id 指向磁力自己；"
            "test_magnet_plan_with_selection_off_creates_separate_bt_task 断言 BT 任务键为 all 且 source.id 不同，"
            "test_magnet_uses_metadata_key_and_torrent_uses_all_key 断言磁力键为 metadata，因此必须变红。"
        ),
    ),
    Mutant(
        name="磁力提交不下元数据only",
        path="src/aria2deck/domain/downloads.py",
        old="        return {\"bt-metadata-only\": \"true\", \"bt-save-metadata\": \"true\"}",
        new="        return {\"bt-save-metadata\": \"true\"}",
        tests=("tests/infrastructure/test_aria2_submission.py",),
        rationale=(
            "去掉 bt-metadata-only 后 aria2 拿到元数据会生成正片（followedBy），应用走 _handoff Legacy 路径"
            "而不对磁力调 plan()；test_magnet_submission_downloads_metadata_only 断言 addUri 参数含"
            "bt-metadata-only=true，因此必须变红。"
        ),
    ),
    Mutant(
        name="磁力提交仍写METADATA_ADMISSION_PAUSED",
        path="src/aria2deck/application/downloads/commands.py",
        old="                    else (None if prepared.kind == \"magnet\" else ADMISSION_PAUSED)",
        new="                    else (METADATA_ADMISSION_PAUSED if prepared.kind == \"magnet\" else ADMISSION_PAUSED)",
        tests=("tests/application/test_download_command_edges.py",),
        rationale=(
            "新磁力以 bt-metadata-only 只有 active → complete，不经 _resume 清码；若提交时仍写"
            "METADATA_ADMISSION_PAUSED，complete 会命中老磁力的 Legacy 跳过分支永远不入库。"
            "lifecycle 夹具直接 create_attempt(error_code=...) 不经过 _register，杀不死这条；"
            "test_magnet_plan_with_selection_off_creates_separate_bt_task 经真实 create_uris 注册并断言"
            "attempt.error_code is None，因此必须变红。"
        ),
    ),
    Mutant(
        name="parse_snapshot对METADATA路径不映射",
        path="src/aria2deck/infrastructure/aria2_submission.py",
        old=(
            "            if raw_path.startswith(\"[METADATA]\") and status == \"complete\":\n"
            "                info_hash = result.get(\"infoHash\")\n"
            "                if isinstance(info_hash, str) and re.fullmatch(r\"[0-9a-fA-F]{40}\", info_hash):\n"
            "                    raw_path = f\"{prefix}{info_hash.lower()}.torrent\"\n"
            "                    saved = Path(raw_path)\n"
            "                    if saved.is_file():\n"
            "                        total_bytes = saved.stat().st_size\n"
        ),
        new="",
        tests=("tests/application/test_download_lifecycle.py", "tests/infrastructure/test_aria2_submission.py"),
        rationale=(
            "bt-metadata-only 的元数据 gid 在 tellStatus 里报 \"[METADATA]<infoHash>\"，不映射就会被当作不在任务目录下而剔除，"
            "清单为空、_ingest 提前返回，磁力永远不入库也不调 plan()；"
            "test_magnet_metadata_complete_without_pause_code_ingests 经真实 _parse_snapshot 喂真实形态快照并断言"
            "completed_content_id is not None，test_parse_snapshot_maps_metadata_placeholder_to_saved_torrent 断言"
            "relpath 为 <infoHash>.torrent，因此必须变红。"
        ),
    ),
)

# 已排除的变异（普查中验证为无效，不收录）。保留说明避免下一个人重新踩坑。
EXCLUDED: tuple[tuple[str, str], ...] = (
    ("改函数名", "只改名字未改行为，测试自然不受影响"),
    (
        "路径穿越 any(part in {'', '.', '..'}) → if False",
        "同函数 path.startswith('/')、反斜杠、NUL 检查仍在拦截，属冗余防御",
    ),
    (
        "admit_size 的 TASK_TOO_LARGE → INVALID_INPUT",
        "同函数比较逻辑未变，且测试断言 HTTP 413 + error.code，另一处路径生效",
    ),
    ("给 page_tasks 的 user_id 加默认值", "未改变任何调用行为"),
    (
        "commands.py 的 mark_stop_uncertain 删除",
        "cancel_subscription 内部已写 submission_state='uncertain'，该调用是冗余写入，"
        "删除不改变可观测行为。真正不可替代的调用点在 lifecycle.py，已单列为独立变异",
    ),
)
