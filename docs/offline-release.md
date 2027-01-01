# 本地离线验收 · SG-42 至 SG-45

在 SpendGuard 根目录运行。准备项目原有 Python 3.12 虚拟环境、requirements.txt 中的依赖、pytest、Git、Node 和完整 PostgreSQL 服务端工具。PG 工具目录由操作者指定。Windows 可把下面的 pg_config 命令改成已安装工具的绝对 bin 路径。

```powershell
$python = '.venv/Scripts/python.exe'
$pg = (pg_config --bindir)
& $python scripts/sg_inventory.py --pg-bin $pg
# 将第一轮打印的相对目录保存在 $prior
& $python scripts/sg_inventory.py --pg-bin $pg --compare "$prior/inventory.json"
& $python scripts/offline_gate.py --pg-bin $pg --mode fast
& $python scripts/offline_gate.py --pg-bin $pg --mode ci
& $python scripts/offline_gate.py --pg-bin $pg --mode release
```

每条命令独立执行。非零退出时查看该次目录，修复后另跑，保留原记录。清点和检查不依赖本机 build 里的旧脚本。统一入口清除继承的数据库、代理和模型配置，创建随机端口、临时口令、回环绑定的 PostgreSQL，退出时停止并清理本次实例。所有运行摘要保存在忽略目录 `build/offline/<模式>-<随机串>/`。避免公开运行目录、原始输出、连接串、用户原件或数据库备份。

| 入口 | 运行范围 | 输出 |
|---|---|---|
| sg_inventory | Git 跟踪和未跟踪工程文件、冻结样本、测试收集、PDF 前提及环境版本 | inventory.json。带 --compare 时另有 diff.json，差异返回 1 |
| fast | 团队、工作区、审批、资金、Web、离线检查及两企业 HTTP 回归，全部前端脚本 | report.json 与按 ID 记录的 pytest.json |
| ci | 全量 pytest、全部前端脚本、离线交付、严格红队、合同留出、协同消融各一次 | 同上，含评测计数 |
| release | 与 ci 同范围，各评测运行三次并比较极差 | 同上，另需下方的浏览器记录和恢复演练才能验收本批 |

稳定摘要只含文件相对路径、字节摘要及排序后的测试 ID。参数括号内容以摘要替代，环境、时间、Git 暂存状态和输出目录不参与。清点仅覆盖源码、文档等允许的路径和扩展名。新增源码目录或文件类型时核对是否漏记。依赖声明以 requirements.txt 和 pyproject.toml 指纹为准。

`scripts/sg_checks.json` 登记应存在的前端脚本和冻结集 SHA-256。实际执行取 tests/showcase_*.cjs 全集，新脚本会自动加入，验收后再登记防漏跑清单。禁止用当前数据自动覆写冻结摘要。CI 工作流共用 ci 入口。收集为空、缺少必需脚本、任一子进程异常、评测偏移、数据库工具缺失均不能判为通过。只允许 test_parse_real.py 原有的整组缺素材跳过。查看 report.json 的 commands、exit、reason 和 pytest.json 的失败 ID 定位。仅对子进程返回码和已解析指标留档，输出不包含原始报文。多轮结果发现异常立即停止。

## 五岗对照

```powershell
& $python scripts/sg_role_matrix.py --pg-bin $pg
& $python scripts/sg_role_matrix.py --pg-bin $pg --browser
```

第一条使用独立 HTTP 会话写出 http.json。第二条启动全新的合成企业环境，仅监听 127.0.0.1，输出演练目录和随机端口。用浏览器打开打印的 /enterprise。测试身份生成规则在 tests/test_role_matrix.py 的 credentials 中，仅限这次合成夹具。两家企业代号 a、b，五个角色键 admin、operator、approver、cashier、auditor。second 是单独的第二审批人。每个角色使用独立登录，检查企业成员、付款审批、受控财务助手和资金中心。分别登记以下控件的可见、可用和业务反馈情况。

| 区域 | 验证步骤 |
|---|---|
| 企业成员与操作审计 | 展开后核对最近操作 |
| 付款审批与个人待办 | 刷新审批，用 REQ-3 检查提交、REQ-2 检查首审、REQ-1 检查登记。登记放在最后，避免改变其他申请的账本版本 |
| 受控财务助手 | 空查询加载制度，切换提醒模块，载入调度记录并只读比较可行场景，核对发布、扫描和确认入口 |
| 企业资金中心 | 月结底稿，分别加载截止日预览、v1、v2，核对导出按钮与下载内容 |

可在本次目录新建空文件 revoke-a 或 revoke-b 令对应经办失效，再从旧页面请求，验证 401 后清理。切企时另测旧响应和筛选不串用。不要留存登录名、口令、Cookie、邀请、完整请求或导出原件。完成后在该目录新建空文件 done 停止服务，最长约 25 分钟自动退出，ui-audit.json 仅存每家最近 100 项操作名、角色和状态。未实际观察的格子标待验。Node 的模拟 DOM 与直接 HTTP 结果分栏保留。

## 数据库迁移与恢复

```powershell
$flags = @('--pg-bin',$pg,'--finance','--treasury','--assistant')
& $python scripts/sg28_restore_drill.py @flags
& $python scripts/sg28_restore_drill.py @flags --populated
& $python scripts/sg28_restore_drill.py @flags --populated --coverage
```

每种执行三轮，分别留存标准输出 JSON 和退出码。空库初始化顺序由 workspace.Database 定义。先建工作区与 OCR、对账、应收、现金流、排程、账本、收款账户、合同、预算表，再建团队表并补成员，迁移审批，最后建发票、报销、供应商风险、资金、汇率、底稿及助手表。旧版样本由当前合成库在审批前排除新增表导出，适用于兼容性演练。中断注入后核对 DDL 和旧账本回退，再正常升级并重复升级。覆盖模式先核对未启动应用前的恢复库目录，再比较全部表内容。验证后仅清除恢复副本中的会话、邀请和 OCR 临时任务，要求重新登录，重新核对使用量和成员版本。程序不接收业务库地址。演练没有启动识别工作线程，不能直接将演练策略当成生产恢复功能。
