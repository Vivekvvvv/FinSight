# FinSight 第四批100轮排查与修复记录

日期：2026-11-24（Asia/Shanghai）。基准：81b9813017c403c1d010e2f8ec233a91a2147579；分支：main。

用户续授权第四批100轮：读取源码 → 核对业务契约 → 复现失败 → 最小修复 → 实际验证；结束统一push一次。前三批记录：[第一批](AUDIT_100_ROUNDS_2026-11-18.md)、[第二批](AUDIT_100_ROUNDS_BATCH2_2026-11-18.md)、[第三批](AUDIT_100_ROUNDS_BATCH3_2026-11-21.md)。一轮为一个独立契约的实现、输入和断言核对，多契约共享测试集合；不按工具调用、参数个数、测试启动或提交数计轮。

结果：3轮复现并修复，97轮在所列契约范围内未复现新缺陷。3个完整修复单元各一个commit，另一个文档commit保存台账。只改3个实现文件、3个回归文件与本台账；未重构、未加依赖、未改前端或CI。

## 架构与三类高风险债务

架构仍为Vue工作台 → FastAPI路由 → 服务/LangGraph → 外部工具与RAG → JSON/SQLite/可选PostgreSQL。入口和依赖方向见第一批，本批聚焦股票发现、新闻时效、监控指标及任务/告警契约，不改架构。

- 上游股票身份未经约束：东方财富f12被任意str转换，产生True.SS、ABC.SS和重复后缀；缺失或错误市场ID被默认为深圳，错股挤掉真实候选（第1轮）。优先修此项，因为下游研究、行情、报告均以代码作为身份。最小方案只验证文本ASCII数字、长度、非零及CN/HK市场ID，保留合法数字市场ID与港股补零。
- 时间窗口只有年龄上限：RSS未来文章优先占用限额，且带时区now与naive文章时间相减抛错（第2轮）。最小方案把now统一naive UTC，再拒绝未来日期，继续现有过去窗口逻辑；不改供应商协议或文章结构。
- 观测指标缺数值边界：监控接收bool、Infinity和坏类型会污染样本或抛错；有限延迟先求和也会溢出（第3轮）。最小方案复用safe_float，仅收正有限样本，先除样本数量再求和，成功计数不因无效延迟而丢失。

遵循KISS/YAGNI：变更集中在现有转换/解析/记录入口，复用已有数值工具，不增加抽象或依赖。新增32个参数展开用例，全部先实际运行旧代码；失败不通过skip、删用例或放宽断言规避。修复中把原有港股成交量测试的模拟行改成真实港股代码/市场ID，与新增身份约束一致，保留原成交量断言。

## 实际验证

- S：股票身份与RSS修复后，114 passed、3 warnings、2.77秒。文件test_cn_screener、test_cn_screener_filters、test_screener_fallback、test_screener_router、test_screener_tool、test_rss_parsing、test_rss_timezone、test_news_parsing、test_news_url_date、test_news_tool_error_contract，均位于backend/tests。
- M：监控修复后，68 passed、2.41秒。文件test_datasource_monitor_prometheus、test_monitoring_storage、test_monitoring_storage_concurrency、test_tencent_provider，均位于backend/tests。
- C：最终代码树6d4cef1，18个完整测试文件（下列清单），463 passed、3 warnings、8.88秒，0 skip、0 error。覆盖100轮契约及全部新增回归；warning为未修改供应商路径的datetime弃用。
- B：最终代码树6d4cef1的CI Stage2后端完整集合：8516 passed、2 skipped、13 warnings、1268.52秒（21分08秒），0失败、0错误。Windows命令：.venv/Scripts/python.exe -m pytest -q backend/tests tests/rag_quality/test_rag_quality.py tests/regression/test_mock_tools_contract.py tests/unit/test_trace_emitter.py --tb=short -r s；子进程RAG_EMBEDDING=hash。本批pytest进程串行运行，避免共享画像夹具争用。
- 两项既有skip已核对源码：backend/tests/test_conversation_experience.py:14明确退役ConversationAgent；backend/tests/test_streaming.py:12为需要运行后端服务器的手工集成。两项不承担本批修复覆盖。warnings为第三方弃用及极端数值回归刻意触发的NumPy/Pandas溢出，相关断言通过。
- diff检查、100连续编号和证据链接核验在提交前执行；统一push后核对远程HEAD与本批CI。最终消息区分本地与远程结果，不能以历史CI替代。

C文件清单（backend/tests下的.py文件）：

test_alert_providers、test_cn_screener、test_cn_screener_filters、test_daily_tasks_stale、test_datasource_monitor_prometheus、test_monitoring_storage、test_monitoring_storage_concurrency、test_news_parsing、test_news_tool_error_contract、test_news_url_date、test_rss_parsing、test_rss_timezone、test_screener_fallback、test_screener_router、test_screener_tool、test_task_generator_concentration、test_task_generator_reports、test_tencent_provider。

## 剩余风险与验证边界

- 东方财富股票代码仅验证形状与市场ID，不保证代码当前上市状态；CN筛选器仍限既有沪深市场。真实上游API可用性未算作测试通过。
- RSS未来时间严格排除，依赖服务器时钟正确；不新增时钟容差。过往合法日期、时区归一和限额后的结果格式保持现有行为。
- 无效延迟不进入样本，但仍计为成功请求；未测延迟的默认占位语义沿用现有实现。巨大数值只验证有限性，不把极端模拟样本视为现实观测。
- 97项检查结论只限列出的业务边界；告警发信使用测试替身，没有发送真实邮件或操作用户订阅。任务生成模型假设和监控SQLite跨时区兼容由所列契约验证，不推论整个模块无其他债务。
- 本地hash嵌入用于避免在线模型下载；远程检索门禁、浏览器E2E及Compose必须等实际CI终态。

## 逐轮证据

源码与测试函数经AST定位，读取实现、输入及断言；参数展开只记一个契约。

| 轮次 | 检查目标 | 源码证据 | 测试证据 | 结论与验证 |
| --- | --- | --- | --- | --- |
| 1 | 东方财富股票和市场身份 | [backend/tools/cn_screener.py:108](../../backend/tools/cn_screener.py#L108) | [backend/tests/test_cn_screener.py:93](../../backend/tests/test_cn_screener.py#L93) | 旧代码15项失败、6项对照通过；仅接受文本数字股票代码及匹配市场ID；d67891d；S通过 |
| 2 | RSS未来时间与时区窗口 | [backend/tools/news_rss_tools.py:340](../../backend/tools/news_rss_tools.py#L340) | [backend/tests/test_rss_parsing.py:14](../../backend/tests/test_rss_parsing.py#L14) | 旧代码2项失败、1项对照通过；统一now时区，拒绝未来文章；bac8620；S通过 |
| 3 | 监控延迟污染与均值溢出 | [backend/services/datasource_monitor.py:145](../../backend/services/datasource_monitor.py#L145) | [backend/tests/test_datasource_monitor_prometheus.py:25](../../backend/tests/test_datasource_monitor_prometheus.py#L25) | 旧代码6项失败、2项对照通过；过滤非法延迟并先除计数再累加；6d4cef1；M通过 |
| 4 | 每日任务报告身份 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:20](../../backend/tests/test_daily_tasks_stale.py#L20) | 未复现新缺陷；报告的symbol冲突不能阻止新分析；C通过 |
| 5 | 每日任务数字代码 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:29](../../backend/tests/test_daily_tasks_stale.py#L29) | 未复现新缺陷；非文本代码不能冒充对应报告；C通过 |
| 6 | 每日任务最新报告 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:38](../../backend/tests/test_daily_tasks_stale.py#L38) | 未复现新缺陷；输入乱序仍选最新有效报告；C通过 |
| 7 | 每日任务风险偏好 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:52](../../backend/tests/test_daily_tasks_stale.py#L52) | 未复现新缺陷；大小写与空格规范化；C通过 |
| 8 | 每日任务新闻计数 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:59](../../backend/tests/test_daily_tasks_stale.py#L59) | 未复现新缺陷；只接受非负整数计数；C通过 |
| 9 | 每日任务报告链接 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:65](../../backend/tests/test_daily_tasks_stale.py#L65) | 未复现新缺陷；坏报告ID回退工作台链接；C通过 |
| 10 | 每日任务混合坏行 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:73](../../backend/tests/test_daily_tasks_stale.py#L73) | 未复现新缺陷；坏报告行不吞有效任务；C通过 |
| 11 | 每日任务失败报告 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:84](../../backend/tests/test_daily_tasks_stale.py#L84) | 未复现新缺陷；失败报告不阻止生成新分析；C通过 |
| 12 | 每日任务未来日期 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:93](../../backend/tests/test_daily_tasks_stale.py#L93) | 未复现新缺陷；未来报告时间触发刷新；C通过 |
| 13 | 每日任务未知日期 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:105](../../backend/tests/test_daily_tasks_stale.py#L105) | 未复现新缺陷；缺失时间不假装近期报告；C通过 |
| 14 | 每日任务重复关注 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:114](../../backend/tests/test_daily_tasks_stale.py#L114) | 未复现新缺陷；规范化代码去重且复用已有报告；C通过 |
| 15 | 每日任务本地旧报告 | [backend/services/daily_tasks.py:45](../../backend/services/daily_tasks.py#L45) | [backend/tests/test_daily_tasks_stale.py:140](../../backend/tests/test_daily_tasks_stale.py#L140) | 未复现新缺陷；本地naive旧时间触发重新分析；C通过 |
| 16 | 报告本地时间年龄 | [backend/services/daily_tasks.py:15](../../backend/services/daily_tasks.py#L15) | [backend/tests/test_daily_tasks_stale.py:124](../../backend/tests/test_daily_tasks_stale.py#L124) | 未复现新缺陷；naive存储按本机时区还原；C通过 |
| 17 | 报告带时区年龄 | [backend/services/daily_tasks.py:15](../../backend/services/daily_tasks.py#L15) | [backend/tests/test_daily_tasks_stale.py:130](../../backend/tests/test_daily_tasks_stale.py#L130) | 未复现新缺陷；带时区时间保留实际年龄；C通过 |
| 18 | 报告非法时间 | [backend/services/daily_tasks.py:15](../../backend/services/daily_tasks.py#L15) | [backend/tests/test_daily_tasks_stale.py:135](../../backend/tests/test_daily_tasks_stale.py#L135) | 未复现新缺陷；坏时间返回未知；C通过 |
| 19 | 任务零限额 | [backend/services/task_generator.py:375](../../backend/services/task_generator.py#L375) | [backend/tests/test_task_generator_reports.py:6](../../backend/tests/test_task_generator_reports.py#L6) | 未复现新缺陷；非正限额返回空任务；C通过 |
| 20 | 任务调仓股票数量 | [backend/services/task_generator.py:98](../../backend/services/task_generator.py#L98) | [backend/tests/test_task_generator_reports.py:14](../../backend/tests/test_task_generator_reports.py#L14) | 未复现新缺陷；重复和坏持仓不凑调仓数量；C通过 |
| 21 | 任务失败持仓 | [backend/services/task_generator.py:98](../../backend/services/task_generator.py#L98) | [backend/tests/test_task_generator_reports.py:23](../../backend/tests/test_task_generator_reports.py#L23) | 未复现新缺陷；失败持仓不产生研究任务；C通过 |
| 22 | 任务持仓代码 | [backend/services/task_generator.py:98](../../backend/services/task_generator.py#L98) | [backend/tests/test_task_generator_reports.py:30](../../backend/tests/test_task_generator_reports.py#L30) | 未复现新缺陷；非文本持仓代码被排除；C通过 |
| 23 | 任务报告身份 | [backend/services/task_generator.py:98](../../backend/services/task_generator.py#L98) | [backend/tests/test_task_generator_reports.py:46](../../backend/tests/test_task_generator_reports.py#L46) | 未复现新缺陷；不提供其他股票报告；C通过 |
| 24 | 任务报告失败 | [backend/services/task_generator.py:98](../../backend/services/task_generator.py#L98) | [backend/tests/test_task_generator_reports.py:56](../../backend/tests/test_task_generator_reports.py#L56) | 未复现新缺陷；失败报告不能当已完成；C通过 |
| 25 | 任务报告标识 | [backend/services/task_generator.py:262](../../backend/services/task_generator.py#L262) | [backend/tests/test_task_generator_reports.py:37](../../backend/tests/test_task_generator_reports.py#L37) | 未复现新缺陷；可读任务须有效文本ID；C通过 |
| 26 | 任务正常近期报告 | [backend/services/task_generator.py:262](../../backend/services/task_generator.py#L262) | [backend/tests/test_task_generator_reports.py:120](../../backend/tests/test_task_generator_reports.py#L120) | 未复现新缺陷；有效近期报告保持可读状态；C通过 |
| 27 | 任务行情身份 | [backend/services/task_generator.py:183](../../backend/services/task_generator.py#L183) | [backend/tests/test_task_generator_reports.py:66](../../backend/tests/test_task_generator_reports.py#L66) | 未复现新缺陷；异常任务快照身份需匹配；C通过 |
| 28 | 任务行情失败 | [backend/services/task_generator.py:183](../../backend/services/task_generator.py#L183) | [backend/tests/test_task_generator_reports.py:75](../../backend/tests/test_task_generator_reports.py#L75) | 未复现新缺陷；失败快照不产价格异常；C通过 |
| 29 | 任务涨跌幅边界 | [backend/services/task_generator.py:183](../../backend/services/task_generator.py#L183) | [backend/tests/test_task_generator_reports.py:84](../../backend/tests/test_task_generator_reports.py#L84) | 未复现新缺陷；非法涨跌不伪造价格异常；C通过 |
| 30 | 任务涨跌幅别名 | [backend/services/task_generator.py:183](../../backend/services/task_generator.py#L183) | [backend/tests/test_task_generator_reports.py:95](../../backend/tests/test_task_generator_reports.py#L95) | 未复现新缺陷；主字段坏时有效别名仍提供证据；C通过 |
| 31 | 任务报告时效 | [backend/services/task_generator.py:214](../../backend/services/task_generator.py#L214) | [backend/tests/test_task_generator_reports.py:107](../../backend/tests/test_task_generator_reports.py#L107) | 未复现新缺陷；未知或过期年龄触发刷新；C通过 |
| 32 | 集中度失败持仓 | [backend/services/task_generator.py:289](../../backend/services/task_generator.py#L289) | [backend/tests/test_task_generator_concentration.py:7](../../backend/tests/test_task_generator_concentration.py#L7) | 未复现新缺陷；失败持仓不虚增权重；C通过 |
| 33 | 集中度行情身份 | [backend/services/task_generator.py:289](../../backend/services/task_generator.py#L289) | [backend/tests/test_task_generator_concentration.py:18](../../backend/tests/test_task_generator_concentration.py#L18) | 未复现新缺陷；其他股票快照回退成本估值；C通过 |
| 34 | 集中度失败行情 | [backend/services/task_generator.py:289](../../backend/services/task_generator.py#L289) | [backend/tests/test_task_generator_concentration.py:29](../../backend/tests/test_task_generator_concentration.py#L29) | 未复现新缺陷；失败快照回退成本并注明；C通过 |
| 35 | 集中度重复批次 | [backend/services/task_generator.py:289](../../backend/services/task_generator.py#L289) | [backend/tests/test_task_generator_concentration.py:39](../../backend/tests/test_task_generator_concentration.py#L39) | 未复现新缺陷；重复持仓累计不覆盖；C通过 |
| 36 | 集中度估值口径 | [backend/services/task_generator.py:289](../../backend/services/task_generator.py#L289) | [backend/tests/test_task_generator_concentration.py:49](../../backend/tests/test_task_generator_concentration.py#L49) | 未复现新缺陷；使用市值计算集中度；C通过 |
| 37 | 集中度成本回退 | [backend/services/task_generator.py:289](../../backend/services/task_generator.py#L289) | [backend/tests/test_task_generator_concentration.py:71](../../backend/tests/test_task_generator_concentration.py#L71) | 未复现新缺陷；缺快照时标明成本估算；C通过 |
| 38 | 集中度缺估值 | [backend/services/task_generator.py:289](../../backend/services/task_generator.py#L289) | [backend/tests/test_task_generator_concentration.py:90](../../backend/tests/test_task_generator_concentration.py#L90) | 未复现新缺陷；缺部分估值不伪造全集中；C通过 |
| 39 | 集中度数值溢出 | [backend/services/task_generator.py:289](../../backend/services/task_generator.py#L289) | [backend/tests/test_task_generator_concentration.py:104](../../backend/tests/test_task_generator_concentration.py#L104) | 未复现新缺陷；估值溢出告警不可用；C通过 |
| 40 | 集中度价格别名 | [backend/services/task_generator.py:289](../../backend/services/task_generator.py#L289) | [backend/tests/test_task_generator_concentration.py:116](../../backend/tests/test_task_generator_concentration.py#L116) | 未复现新缺陷；坏价格不隐藏有效收盘或成本；C通过 |
| 41 | 告警真实FastInfo接口 | [backend/services/alert_providers.py:275](../../backend/services/alert_providers.py#L275) | [backend/tests/test_alert_providers.py:11](../../backend/tests/test_alert_providers.py#L11) | 未复现新缺陷；真实FastInfo公开键提供报价；C通过 |
| 42 | 告警YFinance身份 | [backend/services/alert_providers.py:275](../../backend/services/alert_providers.py#L275) | [backend/tests/test_alert_providers.py:152](../../backend/tests/test_alert_providers.py#L152) | 未复现新缺陷；显式代码匹配请求；C通过 |
| 43 | 告警YFinance失败 | [backend/services/alert_providers.py:275](../../backend/services/alert_providers.py#L275) | [backend/tests/test_alert_providers.py:159](../../backend/tests/test_alert_providers.py#L159) | 未复现新缺陷；失败报价不提供触发价格；C通过 |
| 44 | 告警Stooq外层失败 | [backend/services/alert_providers.py:347](../../backend/services/alert_providers.py#L347) | [backend/tests/test_alert_providers.py:42](../../backend/tests/test_alert_providers.py#L42) | 未复现新缺陷；失败包不提供残留价格；C通过 |
| 45 | 告警Stooq行失败 | [backend/services/alert_providers.py:347](../../backend/services/alert_providers.py#L347) | [backend/tests/test_alert_providers.py:139](../../backend/tests/test_alert_providers.py#L139) | 未复现新缺陷；失败报价行被拒绝；C通过 |
| 46 | 告警Stooq身份缺失 | [backend/services/alert_providers.py:347](../../backend/services/alert_providers.py#L347) | [backend/tests/test_alert_providers.py:266](../../backend/tests/test_alert_providers.py#L266) | 未复现新缺陷；缺失或冲突身份不能报价；C通过 |
| 47 | 告警Stooq代码规范 | [backend/services/alert_providers.py:347](../../backend/services/alert_providers.py#L347) | [backend/tests/test_alert_providers.py:272](../../backend/tests/test_alert_providers.py#L272) | 未复现新缺陷；规范化匹配股票被接受；C通过 |
| 48 | 告警Stooq昨收 | [backend/services/alert_providers.py:347](../../backend/services/alert_providers.py#L347) | [backend/tests/test_alert_providers.py:283](../../backend/tests/test_alert_providers.py#L283) | 未复现新缺陷；旧报价采用真实前交易日收盘；C通过 |
| 49 | 告警Stooq历史顺序 | [backend/services/alert_providers.py:347](../../backend/services/alert_providers.py#L347) | [backend/tests/test_alert_providers.py:305](../../backend/tests/test_alert_providers.py#L305) | 未复现新缺陷；昨收不受CSV行序影响；C通过 |
| 50 | 告警Stooq历史日期 | [backend/services/alert_providers.py:347](../../backend/services/alert_providers.py#L347) | [backend/tests/test_alert_providers.py:326](../../backend/tests/test_alert_providers.py#L326) | 未复现新缺陷；坏历史日期不提供昨收；C通过 |
| 51 | 告警Yahoo外层失败 | [backend/services/alert_providers.py:306](../../backend/services/alert_providers.py#L306) | [backend/tests/test_alert_providers.py:48](../../backend/tests/test_alert_providers.py#L48) | 未复现新缺陷；失败包不提供残留报价；C通过 |
| 52 | 告警Yahoo行失败 | [backend/services/alert_providers.py:306](../../backend/services/alert_providers.py#L306) | [backend/tests/test_alert_providers.py:145](../../backend/tests/test_alert_providers.py#L145) | 未复现新缺陷；失败报价行被拒绝；C通过 |
| 53 | 告警Yahoo身份 | [backend/services/alert_providers.py:306](../../backend/services/alert_providers.py#L306) | [backend/tests/test_alert_providers.py:171](../../backend/tests/test_alert_providers.py#L171) | 未复现新缺陷；无身份或其他股票被拒绝；C通过 |
| 54 | 告警Yahoo选择匹配 | [backend/services/alert_providers.py:306](../../backend/services/alert_providers.py#L306) | [backend/tests/test_alert_providers.py:179](../../backend/tests/test_alert_providers.py#L179) | 未复现新缺陷；选择匹配股票而非第一行；C通过 |
| 55 | 告警图表行失败 | [backend/services/alert_providers.py:420](../../backend/services/alert_providers.py#L420) | [backend/tests/test_alert_providers.py:126](../../backend/tests/test_alert_providers.py#L126) | 未复现新缺陷；失败result不提供报价；C通过 |
| 56 | 告警图表外层失败 | [backend/services/alert_providers.py:420](../../backend/services/alert_providers.py#L420) | [backend/tests/test_alert_providers.py:132](../../backend/tests/test_alert_providers.py#L132) | 未复现新缺陷；失败chart不提供报价；C通过 |
| 57 | 告警图表身份 | [backend/services/alert_providers.py:420](../../backend/services/alert_providers.py#L420) | [backend/tests/test_alert_providers.py:222](../../backend/tests/test_alert_providers.py#L222) | 未复现新缺陷；chart股票身份需匹配；C通过 |
| 58 | 告警图表规范身份 | [backend/services/alert_providers.py:420](../../backend/services/alert_providers.py#L420) | [backend/tests/test_alert_providers.py:230](../../backend/tests/test_alert_providers.py#L230) | 未复现新缺陷；规范化匹配代码有效；C通过 |
| 59 | 告警图表空缺 | [backend/services/alert_providers.py:420](../../backend/services/alert_providers.py#L420) | [backend/tests/test_alert_providers.py:244](../../backend/tests/test_alert_providers.py#L244) | 未复现新缺陷；空缺旁有效交易收盘保留；C通过 |
| 60 | 告警图表最新坏值 | [backend/services/alert_providers.py:420](../../backend/services/alert_providers.py#L420) | [backend/tests/test_alert_providers.py:257](../../backend/tests/test_alert_providers.py#L257) | 未复现新缺陷；非法最新价格不冒用旧价；C通过 |
| 61 | 告警端到端错误股票 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:193](../../backend/tests/test_alert_providers.py#L193) | 未复现新缺陷；其他股票价格不能触发告警；C通过 |
| 62 | 告警完整报价优先 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:378](../../backend/tests/test_alert_providers.py#L378) | 未复现新缺陷；部分报价不遮蔽完整回退报价；C通过 |
| 63 | 告警回退身份 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:393](../../backend/tests/test_alert_providers.py#L393) | 未复现新缺陷；错误身份不阻止有效回退；C通过 |
| 64 | 告警报价规范 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:405](../../backend/tests/test_alert_providers.py#L405) | 未复现新缺陷；保持规范化股票身份；C通过 |
| 65 | 告警部分报价保留 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:413](../../backend/tests/test_alert_providers.py#L413) | 未复现新缺陷；全部后续失败仍保留有价数据；C通过 |
| 66 | 告警缓存错误身份 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:425](../../backend/tests/test_alert_providers.py#L425) | 未复现新缺陷；错误身份缓存淘汰后再回退；C通过 |
| 67 | 告警缓存规范匹配 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:439](../../backend/tests/test_alert_providers.py#L439) | 未复现新缺陷；匹配代码空格大小写不触发额外请求；C通过 |
| 68 | 告警报价数值 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:456](../../backend/tests/test_alert_providers.py#L456) | 未复现新缺陷；非法数值不阻止健康回退；C通过 |
| 69 | 告警涨跌溢出 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:470](../../backend/tests/test_alert_providers.py#L470) | 未复现新缺陷；涨跌幅溢出可回退健康源；C通过 |
| 70 | 告警缓存零涨跌 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:485](../../backend/tests/test_alert_providers.py#L485) | 未复现新缺陷；零或负合法涨跌保留缓存命中；C通过 |
| 71 | 告警部分缓存年龄 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:495](../../backend/tests/test_alert_providers.py#L495) | 未复现新缺陷；补涨跌失败不延长部分缓存年龄；C通过 |
| 72 | 告警部分数值可用 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:509](../../backend/tests/test_alert_providers.py#L509) | 未复现新缺陷；坏涨跌可保留有效价格；C通过 |
| 73 | 告警数值字符串 | [backend/services/alert_providers.py:46](../../backend/services/alert_providers.py#L46) | [backend/tests/test_alert_providers.py:522](../../backend/tests/test_alert_providers.py#L522) | 未复现新缺陷；数值字符串规范化不额外回退；C通过 |
| 74 | 告警缓存单调钟 | [backend/services/alert_providers.py:461](../../backend/services/alert_providers.py#L461) | [backend/tests/test_alert_providers.py:362](../../backend/tests/test_alert_providers.py#L362) | 未复现新缺陷；TTL不受墙钟跳变；C通过 |
| 75 | 告警新闻请求代码 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:25](../../backend/tests/test_alert_providers.py#L25) | 未复现新缺陷；规范化后才请求和匹配；C通过 |
| 76 | 告警AV新闻失败包 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:56](../../backend/tests/test_alert_providers.py#L56) | 未复现新缺陷；失败包不能提供残留新闻；C通过 |
| 77 | 告警新闻零窗口 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:65](../../backend/tests/test_alert_providers.py#L65) | 未复现新缺陷；非正窗口不发上游请求；C通过 |
| 78 | 告警AV新闻HTTP失败 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:75](../../backend/tests/test_alert_providers.py#L75) | 未复现新缺陷；错误状态不提供残留文章；C通过 |
| 79 | 告警新闻嵌套失败 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:86](../../backend/tests/test_alert_providers.py#L86) | 未复现新缺陷；坏嵌套content不进告警；C通过 |
| 80 | 告警AV新闻行失败 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:98](../../backend/tests/test_alert_providers.py#L98) | 未复现新缺陷；失败文章行被拒绝；C通过 |
| 81 | 告警Finnhub新闻行失败 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:107](../../backend/tests/test_alert_providers.py#L107) | 未复现新缺陷；失败新闻行被拒绝；C通过 |
| 82 | 告警新闻失败回退 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:116](../../backend/tests/test_alert_providers.py#L116) | 未复现新缺陷；失败主源不遮蔽有效回退；C通过 |
| 83 | 告警新闻未来时间 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:549](../../backend/tests/test_alert_providers.py#L549) | 未复现新缺陷；未来日期文章不进告警；C通过 |
| 84 | 告警未来主源回退 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:570](../../backend/tests/test_alert_providers.py#L570) | 未复现新缺陷；未来文章不阻止健康回退；C通过 |
| 85 | 告警无关文章回退 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:587](../../backend/tests/test_alert_providers.py#L587) | 未复现新缺陷；无关主源不阻止相关回退；C通过 |
| 86 | 告警新闻时区溢出 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:626](../../backend/tests/test_alert_providers.py#L626) | 未复现新缺陷；坏时区不吞后续有效新闻；C通过 |
| 87 | 告警AV时间格式 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:650](../../backend/tests/test_alert_providers.py#L650) | 未复现新缺陷；正确处理三种供应商时间精度；C通过 |
| 88 | 告警AV相关字段 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:670](../../backend/tests/test_alert_providers.py#L670) | 未复现新缺陷；坏相关字段不吞后续文章；C通过 |
| 89 | 告警Finnhub坏时间 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:686](../../backend/tests/test_alert_providers.py#L686) | 未复现新缺陷；坏时间逐项排除；C通过 |
| 90 | 告警Finnhub时间格式 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:702](../../backend/tests/test_alert_providers.py#L702) | 未复现新缺陷；epoch和ISO均规范成UTC；C通过 |
| 91 | 告警相关代码容器 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:727](../../backend/tests/test_alert_providers.py#L727) | 未复现新缺陷；字符串和列表均规范化；C通过 |
| 92 | 告警相关代码接线 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:752](../../backend/tests/test_alert_providers.py#L752) | 未复现新缺陷；字符串相关代码在调度路径生效；C通过 |
| 93 | 告警新闻坏标题 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:781](../../backend/tests/test_alert_providers.py#L781) | 未复现新缺陷；坏标题不吞后续有效文章；C通过 |
| 94 | 告警新闻空标题回退 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:809](../../backend/tests/test_alert_providers.py#L809) | 未复现新缺陷；空主源标题不阻止回退；C通过 |
| 95 | 告警窗口外文章回退 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:836](../../backend/tests/test_alert_providers.py#L836) | 未复现新缺陷；窗口外主源不阻止有效回退；C通过 |
| 96 | 告警默认新闻窗口 | [backend/services/alert_providers.py:113](../../backend/services/alert_providers.py#L113) | [backend/tests/test_alert_providers.py:880](../../backend/tests/test_alert_providers.py#L880) | 未复现新缺陷；默认窗口保留48小时；C通过 |
| 97 | 监控混合时区窗口 | [backend/services/monitoring_storage.py:163](../../backend/services/monitoring_storage.py#L163) | [backend/tests/test_monitoring_storage.py:37](../../backend/tests/test_monitoring_storage.py#L37) | 未复现新缺陷；窗口筛选和聚合按真实时刻；C通过 |
| 98 | 监控时间极值 | [backend/services/monitoring_storage.py:294](../../backend/services/monitoring_storage.py#L294) | [backend/tests/test_monitoring_storage.py:95](../../backend/tests/test_monitoring_storage.py#L95) | 未复现新缺陷；时间极值按实际时刻排序；C通过 |
| 99 | 监控落盘时间 | [backend/services/monitoring_storage.py:115](../../backend/services/monitoring_storage.py#L115) | [backend/tests/test_monitoring_storage.py:117](../../backend/tests/test_monitoring_storage.py#L117) | 未复现新缺陷；快照写入带时区UTC；C通过 |
| 100 | 监控数据库空间 | [backend/services/monitoring_storage.py:52](../../backend/services/monitoring_storage.py#L52) | [backend/tests/test_monitoring_storage.py:196](../../backend/tests/test_monitoring_storage.py#L196) | 未复现新缺陷；磁盘统计包含未检查点WAL；C通过 |
