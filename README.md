# IT Helpdesk Agent（基于 requirements01）

本项目是一个本地可运行的对话式 IT 支持代理，主范围聚焦 `密码/账户问题（Okta 登录失败）`。  
当前实现为真实 LLM Agent：使用 OpenAI Responses API + Function Tools（非 if/else 决策树）完成多轮诊断与工具调用。

## 1. 选择的具体 IT 支持问题及原因

选择问题：`Okta 登录失败`（例如“已重置密码仍无法登录，且 30 分钟后有客户会议”）。  
选择原因：
- 高频且业务影响直接，适合分钟级处理目标。
- 需要多源数据交叉验证，能体现代理能力深度。
- 能清晰展示“可自动解决 vs 必须升级人工”的边界。

## 2. 为什么采用代理式方法（vs FAQ / 规则引擎 / 简单聊天机器人）

- FAQ 检索只能返回文档，不能结合用户上下文做动态决策。
- 纯规则引擎难以处理多源冲突（如状态页正常但历史升级率异常）。
- 代理式流程可在单次会话中完成闭环：
1. 澄清问题。
2. 查询多源数据。
3. 形成假设。
4. 选择修复或升级。
5. 生成交接摘要。

## 3. 架构与设计决策

- `app/main.py`：CLI 交互入口。
- `app/agent.py`：LLM Agent 编排（Responses + tool calls）、循环防护、错误降级、解决/升级决策、升级包生成。
- `app/tools.py`：Mock 工具层，封装数据源查询。
- `app/models.py`：会话状态与结果模型。
- `data/*.json`：合成数据源。
- `eval/run_eval.py`：场景评估脚本。

关键设计：
- 用“LLM 规划 + 工具调用”实现真实 agent loop。
- 引入 deer-flow 风格安全机制：重复工具调用检测、工具错误熔断、输出守卫。
- 保留 `tool_trace`，确保升级时可无损交接上下文。
- 明确边界优先于功能广度。

## 4. 如何界定“解决”与“升级”的边界

自动解决（resolved）：
- 用户级问题，且有明确修复路径（如 MFA 未绑定、可执行的标准恢复步骤）。

必须升级（escalated）：
- 区域服务异常（`regional_status != operational`）。
- 紧急时限 + 高风险状态（如账号锁定且 45 分钟内有会议）。
- 关键资料缺失（如 `mfa_enrolled/account_locked` 缺失，自动处理风险高）。
- 多源冲突（状态页正常，但同区域同类问题历史升级率显著偏高）。

## 5. 模拟了哪些数据源及原因

当前项目使用 7 个 mock 数据源：
- `data/kb_articles.json`：知识库步骤。
- `data/user_directory.json`：用户画像与账号状态。
- `data/service_status.json`：服务全局/区域健康状态。
- `data/auth_events.json`：登录事件与错误码。
- `data/team_signals.json`：团队影响信号。
- `data/resolution_history.json`：历史同类问题结果，用于冲突判断。
- `data/policy_rules.json`：解决/升级规则与优先级。

原因：用于覆盖多源推理、冲突处理、边界决策三类核心能力。

## 6. 假设与权衡取舍

- 假设：用户身份已由上层系统识别（CLI 通过 `--user` 指定）。
- 假设：当前 mock 工具默认可用，故障处理以演示逻辑为主。
- 权衡：优先交付可运行、可评估、可解释的核心闭环，不追求全类别覆盖与复杂 UI。

## 7. 如何运行该系统

环境要求：Python 3.10+，并配置 OpenAI API Key。

```bash
# Windows PowerShell
$env:OPENAI_API_KEY="你的OpenAIKey"
$env:OPENAI_MODEL="gpt-4o"

python -m pip install -r requirements.txt

# 或在虚拟环境内安装
# .\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt

# 启动
python -m app.main --user u_001
```

也可通过参数显式传入模型：

```bash
python -m app.main --user u_001 --model gpt-4o
```

示例输入（Okta）：
- `我无法登录Okta。我已经尝试重置密码，但还是不行。我30分钟后有个客户会议，急需访问权限。`
- `今天开始我无法登录Okta，重置密码后还是失败。`

执行日志会自动写入：
- `logs/<session_id>.jsonl`

关键事件包括：
- `model_request`
- `model_response`
- `tool_call`
- `tool_result`
- `final_decision`

## 8. 如何评估系统效果

运行评估：

```bash
python eval/run_eval.py
```

当前评估重点：
- 解决/升级判定准确性。
- 冲突处理场景判定（状态正常但历史升级率高）。
- 边界场景判定（资料缺失时安全升级）。
- 澄清能力与范围控制（信息不足或超范围请求返回 ongoing）。

关键场景：
- `S1_okta_urgent_locked`：紧急锁定升级。
- `S3_okta_conflict_signal`：多源冲突升级。
- `S4_okta_profile_incomplete`：信息缺失升级。
- `S5_okta_need_clarification`：信息不足需澄清。
- `S6_out_of_scope_vpn`：超范围请求返回 ongoing。

## 9. 若有更多时间，会如何改进

- 接入真实系统：Okta API、ServiceNow、状态监控平台。
- 增加工具超时/失败注入与重试策略。
- 引入审计与观测：结构化日志、调用成本、延迟指标。
- 将规则引擎与 LLM planner 结合，提升对复杂自然语言输入的鲁棒性。
- 扩展到权限申请与复杂多系统故障场景。

## Demo 建议（面试）

建议现场顺序：
1. `S1_okta_urgent_locked`（展示紧急升级与交接包）。
2. `S3_okta_conflict_signal`（展示多源冲突处理）。
3. `S4_okta_profile_incomplete`（展示安全边界与防误判策略）。
4. `S5_okta_need_clarification`（展示对话式澄清）。

## Trace Dashboard

Run a lightweight web dashboard to inspect per-request execution flow, status, progress, and cancellation controls:

```bash
python -m pip install -r requirements.txt
python -m uvicorn app.trace_dashboard:app --host 127.0.0.1 --port 8787 --reload
```

Open `http://127.0.0.1:8787` in your browser.

Capabilities:
- Session list from `logs/*.jsonl`
- Per-turn timeline (`turn_start`, `model_request`, `model_response`, `tool_call`, `tool_result`, `final_decision`)
- Running status and computed progress
- Cancel running execution by creating `logs/<session_id>.cancel`

Cancellation note:
- Agent checks cancel flags at key checkpoints (before/after model call, before/after tool call, loop boundaries)
- If cancellation is detected, the turn writes `turn_cancelled` event and exits current turn.
