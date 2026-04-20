# 需求描述

## 1. 项目背景与目标

本任务旨在设计并构建一个具备代理能力（agentic）的 AI IT 帮助台系统。重点不在于 UI 精美程度，而在于工程判断力、产品思维以及系统的实用性与可靠性。  
目标是替代传统工单流转模式，让员工通过自然语言对话快速解决常见 IT 问题，并将整体处理时长从“数小时/数天”缩短到“分钟级”。

## 2. 本次选题与范围（已选）

本项目聚焦：`密码/账户问题（Okta 登录失败）`。  
示例场景：  
“我无法登录 Okta。我已经尝试重置密码，但还是不行。我 30 分钟后有个客户会议，急需访问权限。”

范围边界如下：
- 支持：登录失败诊断、多轮澄清、知识库检索、状态判断、分步修复引导、必要时升级人工。
- 不强制支持：软件性能类、复杂多系统故障、完整权限审批流等全部类别。
- 原则：通过聚焦单一高价值场景，体现代理行为深度，而非追求功能面铺得很广。

## 3. 系统能力要求

系统应具备以下能力：
- 通过自然语言理解员工问题，并进行多轮澄清。
- 调用后端数据源进行调查（而非一次性回答）。
- 在可处理范围内给出可执行的分步方案。
- 当超出能力边界时，执行升级（escalation）并输出完整上下文摘要，避免员工重复描述。

## 4. 数据与环境要求

需模拟或 mock 至少 2-3 个后端数据源，并提供逼真合成数据。  
针对本项目（Okta 登录问题）建议直接落地 5 个数据源，并按以下字段准备：

| Source | 作用 | 关键字段（建议） | 最小规模（建议） |
|---|---|---|---|
| Knowledge Base | 提供可执行修复步骤 | `id` `title` `tags` `symptom` `steps[]` `requires_approval` `updated_at` | 6-10 篇 |
| System Status | 判断是否平台级故障 | `service` `region` `status` `incident_id` `severity` `started_at` | 2-3 服务 x 3 区域 |
| User Directory | 判断用户状态与权限边界 | `user_id` `email` `team` `role` `region` `mfa_enrolled` `account_locked` | 10-20 用户 |
| Resolution History | 辅助相似案例与置信度判断 | `case_id` `symptom` `root_cause` `actions[]` `resolved` `duration_min` | 20-50 条 |
| Policy / Rules | 决定“可解/升级”边界 | `rule_id` `condition` `allow_action` `escalate_if` `priority` | 8-15 条规则 |

为体现代理能力，mock 数据中必须包含以下异常样本：
- 信息冲突：`System Status=operational`，但 `Resolution History` 显示同类失败率升高。
- 信息缺失：`User Directory` 缺少某用户关键字段（例如 `mfa_enrolled`）。
- 高优先级场景：紧急业务时限（如 30 分钟后会议）+ 账号锁定。
- 权限边界场景：命中规则要求“必须人工审批”。
- 工具故障场景：某数据源查询超时或返回空结果。

建议文件组织（可直接用于实现）：
- `data/kb_articles.json`
- `data/service_status.json`
- `data/user_directory.json`
- `data/resolution_history.json`
- `data/policy_rules.json`

示例记录（JSON）：

```json
{
  "user_id": "u_001",
  "email": "alex.chen@company.com",
  "team": "sales",
  "role": "account_executive",
  "region": "us-central",
  "mfa_enrolled": true,
  "account_locked": true
}
```

```json
{
  "service": "okta",
  "region": "us-central",
  "status": "degraded",
  "incident_id": "INC-2026-0419-77",
  "severity": "SEV2",
  "started_at": "2026-04-19T23:40:00Z"
}
```

```json
{
  "rule_id": "R-ESC-URGENT-LOCKED",
  "condition": "account_locked == true && urgency_minutes <= 45",
  "allow_action": "collect_context_only",
  "escalate_if": "true",
  "priority": "P1"
}
```

数据量无需大，但需足够展示多源推理、冲突处理与边界决策能力；重点是“数据类型覆盖”与“边界样本完整性”。

## 5. 关键质量关注点

- 对话式诊断：主动追问而非被动接收单轮输入。
- 多步推理：跨数据源形成与修正假设。
- 工具调用：在推理链路中有效使用查询工具。
- 状态/记忆：保持上下文一致，记录已查与未解事项。
- 解决 vs 升级：边界清晰、决策可解释。
- 可靠性：能处理信息缺失、冲突、工具故障。
- 安全性：不编造、不越权、透明表达置信度。
- 可评估：可衡量“解得对不对、该不该升”。
- 生产化思维：考虑可观测性、成本、延迟、可维护性。


# 交付说明

## 1. 必交内容

- 代码仓库：可本地运行，含清晰安装与启动说明。
- README：需覆盖以下内容：
1. 选择的具体 IT 问题与原因。
2. 为什么采用代理式方法（对比 FAQ / 规则引擎 / 简单聊天机器人）。
3. 架构与关键设计决策。
4. “解决”与“升级”的判定边界。
5. 模拟了哪些数据源及其理由。
6. 核心假设与权衡取舍。
7. 运行方式。
8. 评估方式与结果。
9. 若有更多时间的改进方向。
- Demo：可现场演示，或提供录屏演示。

## 2. 推荐附加说明（可选）

- 产品化路线：如 Slack/Teams 接入、SSO 身份识别、审计日志、对接 ServiceNow 等。

## 3. 技术约束

- 可使用任意框架、库、模型或 API。
- 方案必须可本地运行。
- 外部依赖应合理且文档清晰。
- 强调工程清晰度与可解释性，而非功能堆砌。


# 面试说明

## 1. 面试讲解内容

面试中需重点讲解：
- 你选择的 IT 问题与范围边界。
- 架构设计与关键实现细节。
- 现场输入新问题并进行对话演示。
- 对模糊、不完整、超范围请求的处理策略。
- 升级机制如何运作，以及保留了哪些可交接上下文。
- 评估结果与失败案例分析。
- 后续改进与产品化计划。

## 2. 优秀提交的特征（评估参考）

- 范围定义清晰，面向员工体验明确。
- 体现对话式诊断流程，而非单次 LLM 调用。
- 能主动提问并推动问题向“解决”收敛。
- 能有意义地编排多工具协作。
- 清晰区分可解决与需升级情形。
- 能处理边缘情况（信息缺失、冲突、文档不足等）。
- 有具体测试对话与预期结果。
- 明确说明取舍与未实现项。
