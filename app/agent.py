from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from openai import OpenAI

from app.models import AgentResult, SessionState
from app.tracing import JsonlTracer
from app.tools import MockTools

DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "status": {"type": "string", "enum": ["resolved", "escalated", "ongoing"]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "escalation_title": {"type": "string"},
        "escalation_reason": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"}},
        "resolved_actions": {"type": "array", "items": {"type": "string"}},
        "open_questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "reply",
        "status",
        "confidence",
        "escalation_title",
        "escalation_reason",
        "evidence",
        "resolved_actions",
        "open_questions",
    ],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """浣犳槸浼佷笟 IT Helpdesk Agent銆?褰撳墠椤圭洰鑼冨洿浠呮敮鎸侊細Okta 鐧诲綍/璐︽埛鏁呴殰銆?
浣犵殑宸ヤ綔娴佸繀椤婚伒寰細
1) 鍏堝垽鏂俊鎭槸鍚﹀厖鍒嗭紝涓嶅厖鍒嗗厛婢勬竻锛?2) 涓诲姩璋冪敤宸ュ叿鏀堕泦璇佹嵁锛?3) 鍩轰簬璇佹嵁鍒ゆ柇鈥滆В鍐斥€濊繕鏄€滃崌绾р€濓紱
4) 缁欏嚭鍙墽琛屽缓璁垨鍗囩骇璇存槑锛堝惈璇佹嵁锛夈€?
纭€ц鍒欙細
- 涓嶅緱缂栭€犳暟鎹紝鍙兘鍩轰簬宸ュ叿杩斿洖銆?- 鑻ラ棶棰樿秴鍑烘湰椤圭洰鑼冨洿锛堝 VPN/Salesforce/Snowflake/Grafana/Jenkins/Tableau锛夛紝
  杩斿洖 status=ongoing 骞舵槑纭鏄庘€滃綋鍓?demo 浠呰鐩?Okta 鐧诲綍闂鈥濄€?- status 鍙兘鏄?resolved/escalated/ongoing銆?- 杈撳嚭蹇呴』涓ユ牸绗﹀悎 JSON Schema銆?- reply 浣跨敤绠€浣撲腑鏂囥€?"""


class TurnCancelled(RuntimeError):
    """Raised when a running turn is cancelled by an external signal."""


class HelpdeskAgent:
    def __init__(
        self,
        tools: MockTools,
        model: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self.tools = tools
        self.model = model or os.getenv("OPENAI_MODEL", "gpt-4o")
        key = api_key or os.getenv("OPENAI_API_KEY")
        if not key:
            raise RuntimeError("Missing OPENAI_API_KEY. Please configure it before starting the agent.")

        self.client = OpenAI(api_key=key)
        self.max_reasoning_steps = int(os.getenv("AGENT_MAX_REASONING_STEPS", "10"))
        self.loop_warn_threshold = int(os.getenv("AGENT_LOOP_WARN_THRESHOLD", "3"))
        self.loop_hard_threshold = int(os.getenv("AGENT_LOOP_HARD_THRESHOLD", "5"))
        self.tool_error_hard_limit = int(os.getenv("AGENT_TOOL_ERROR_HARD_LIMIT", "4"))
        self.log_dir = Path(
            os.getenv("AGENT_LOG_DIR")
            or (Path(__file__).resolve().parent.parent / "logs")
        )
        self.cancel_suffix = os.getenv("AGENT_CANCEL_SUFFIX", ".cancel")
        self._session_tracers: dict[str, JsonlTracer] = {}

        self._tool_handlers: dict[str, Callable[[SessionState, dict[str, Any]], Any]] = {
            "get_user_profile": self._tool_get_user_profile,
            "search_kb": self._tool_search_kb,
            "get_service_status": self._tool_get_service_status,
            "get_auth_events": self._tool_get_auth_events,
            "get_team_signals": self._tool_get_team_signals,
            "get_resolution_signal": self._tool_get_resolution_signal,
            "get_policy_rules": self._tool_get_policy_rules,
        }

    def start_session(self, user_id: str) -> SessionState:
        session_id = str(uuid.uuid4())
        log_path = self.log_dir / f"{session_id}.jsonl"
        session = SessionState(
            session_id=session_id,
            user_id=user_id,
            trace_log_path=str(log_path),
        )
        self._session_tracers[session_id] = JsonlTracer(log_path)
        self._trace(
            session,
            "session_started",
            {
                "session_id": session_id,
                "user_id": user_id,
                "model": self.model,
                "log_path": str(log_path),
            },
        )
        return session

    def get_session_log_path(self, session: SessionState) -> str | None:
        return session.trace_log_path

    def get_cancel_flag_path(self, session_id: str) -> Path:
        return self.log_dir / f"{session_id}{self.cancel_suffix}"

    def cancel_session(self, session_id: str, reason: str = "cancelled_from_dashboard") -> Path:
        cancel_path = self.get_cancel_flag_path(session_id)
        cancel_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "session_id": session_id,
            "reason": reason,
            "requested_at": datetime.now(timezone.utc).isoformat(),
        }
        cancel_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return cancel_path

    def clear_session_cancel(self, session_id: str) -> bool:
        cancel_path = self.get_cancel_flag_path(session_id)
        if cancel_path.exists():
            cancel_path.unlink()
            return True
        return False

    def handle_turn(self, session: SessionState, user_message: str) -> AgentResult:
        session.user_messages.append(user_message)
        self._trace(
            session,
            "turn_start",
            {
                "user_message": user_message,
                "message_count": len(session.user_messages),
            },
        )
        try:
            self._check_for_cancellation(session, stage="turn_start")
            decision = self._run_agent_loop(session, user_message)
            decision = self._apply_output_guard(session, user_message, decision)
        except TurnCancelled as exc:
            return AgentResult(
                text=str(exc),
                status="ongoing",
                confidence=0.1,
            )
        except Exception as exc:
            self._trace(
                session,
                "turn_error",
                {
                    "error_type": exc.__class__.__name__,
                    "message": str(exc),
                },
            )
            return AgentResult(
                text=f"代理执行失败: {exc}",
                status="ongoing",
                confidence=0.2,
            )

        status = decision["status"]
        confidence = self._clamp_confidence(decision["confidence"])
        reply = decision["reply"].strip() or "我需要更多信息来继续判断。"

        resolved_actions = self._ensure_str_list(decision["resolved_actions"])
        open_questions = self._ensure_str_list(decision["open_questions"])
        session.resolved_actions.extend(resolved_actions)
        session.unresolved_questions = open_questions

        if status == "escalated":
            packet = self._build_escalation_packet(
                session=session,
                title=decision["escalation_title"] or "Okta 鐧诲綍闂鍗囩骇澶勭悊",
                reason=decision["escalation_reason"] or "llm_escalation",
                confidence=confidence,
                evidence=self._ensure_str_list(decision["evidence"]),
            )
            self._trace(
                session,
                "final_decision",
                {
                    "status": status,
                    "confidence": confidence,
                    "reply": reply,
                    "escalation_title": packet["ticket_title"],
                    "escalation_reason": packet["ticket_reason"],
                    "evidence_count": len(packet["evidence"]),
                },
            )
            return AgentResult(
                text=reply,
                status=status,
                confidence=confidence,
                escalation_packet=packet,
            )

        self._trace(
            session,
            "final_decision",
            {
                "status": status,
                "confidence": confidence,
                "reply": reply,
                "resolved_actions_count": len(resolved_actions),
                "open_questions_count": len(open_questions),
            },
        )
        return AgentResult(text=reply, status=status, confidence=confidence)

    def _run_agent_loop(self, session: SessionState, user_message: str) -> dict[str, Any]:
        self._check_for_cancellation(session, stage="before_first_model_request")
        response = self._create_response(
            session=session,
            input_items=self._build_initial_input(session, user_message),
            previous_response_id=None,
        )

        signature_count: dict[str, int] = {}
        warned_signatures: set[str] = set()
        tool_error_count = 0

        for _ in range(self.max_reasoning_steps):
            self._check_for_cancellation(session, stage="reasoning_loop")
            function_calls = [
                item for item in response.output if getattr(item, "type", None) == "function_call"
            ]
            if not function_calls:
                return self._parse_decision(response.output_text)

            signature = self._tool_call_signature(function_calls)
            signature_count[signature] = signature_count.get(signature, 0) + 1

            if signature_count[signature] >= self.loop_hard_threshold:
                self._trace(
                    session,
                    "loop_hard_stop",
                    {
                        "signature": signature,
                        "count": signature_count[signature],
                    },
                )
                response = self._create_response(
                    session=session,
                    input_items=[
                        self._system_input(
                            "检测到重复调用同一组工具，请停止继续调用工具，"
                            "立即基于当前证据输出最终 JSON 决策。"
                        )
                    ],
                    previous_response_id=response.id,
                    force_no_tools=True,
                )
                return self._parse_decision(response.output_text)

            if (
                signature_count[signature] >= self.loop_warn_threshold
                and signature not in warned_signatures
            ):
                warned_signatures.add(signature)
                self._trace(
                    session,
                    "loop_warning",
                    {
                        "signature": signature,
                        "count": signature_count[signature],
                    },
                )
                response = self._create_response(
                    session=session,
                    input_items=[
                        self._system_input(
                            "你正在重复工具调用。请避免循环，优先总结现有证据并尽快给出结论。"
                        )
                    ],
                    previous_response_id=response.id,
                )
                continue

            tool_outputs: list[dict[str, Any]] = []
            for call in function_calls:
                self._check_for_cancellation(
                    session,
                    stage=f"before_tool:{getattr(call, 'name', '')}",
                )
                self._trace(
                    session,
                    "tool_call",
                    {
                        "call_id": getattr(call, "call_id", None),
                        "tool_name": getattr(call, "name", ""),
                        "raw_arguments": getattr(call, "arguments", ""),
                    },
                )
                tool_result = self._execute_tool_call(
                    session=session,
                    tool_name=call.name,
                    raw_arguments=call.arguments,
                )
                if isinstance(tool_result, dict) and "error" in tool_result:
                    tool_error_count += 1

                tool_outputs.append(
                    {
                        "type": "function_call_output",
                        "call_id": call.call_id,
                        "output": json.dumps(tool_result, ensure_ascii=False),
                    }
                )

            if tool_error_count >= self.tool_error_hard_limit:
                self._trace(
                    session,
                    "tool_error_hard_stop",
                    {
                        "tool_error_count": tool_error_count,
                    },
                )
                response = self._create_response(
                    session=session,
                    input_items=[
                        self._system_input(
                            "工具调用连续失败，请停止继续调用工具，"
                            "直接给出升级决策（status=escalated）并附上失败证据。"
                        )
                    ],
                    previous_response_id=response.id,
                    force_no_tools=True,
                )
                return self._parse_decision(response.output_text)

            response = self._create_response(
                session=session,
                input_items=tool_outputs,
                previous_response_id=response.id,
            )

        raise RuntimeError("工具调用超过上限，代理未能收敛。")

    def _create_response(
        self,
        session: SessionState,
        input_items: list[dict[str, Any]],
        previous_response_id: str | None,
        force_no_tools: bool = False,
    ) -> Any:
        self._check_for_cancellation(session, stage="before_model_request")
        request_id = str(uuid.uuid4())
        kwargs: dict[str, Any] = {
            "model": self.model,
            "instructions": SYSTEM_PROMPT,
            "input": input_items,
            "temperature": 0.2,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "helpdesk_decision",
                    "schema": DECISION_SCHEMA,
                    "strict": True,
                }
            },
        }

        if not force_no_tools:
            kwargs.update(
                {
                    "tools": self._tool_schemas(),
                    "tool_choice": "auto",
                    "parallel_tool_calls": True,
                    "max_tool_calls": 12,
                }
            )

        if previous_response_id:
            kwargs["previous_response_id"] = previous_response_id
        self._trace(
            session,
            "model_request",
            {
                "request_id": request_id,
                "model": self.model,
                "previous_response_id": previous_response_id,
                "force_no_tools": force_no_tools,
                "input_count": len(input_items),
                "input_preview": [self._preview_input_item(item) for item in input_items[:3]],
            },
        )
        response = self.client.responses.create(**kwargs)
        self._check_for_cancellation(session, stage="after_model_response")
        function_calls = [
            {
                "call_id": getattr(item, "call_id", None),
                "name": getattr(item, "name", None),
            }
            for item in response.output
            if getattr(item, "type", None) == "function_call"
        ]
        self._trace(
            session,
            "model_response",
            {
                "request_id": request_id,
                "response_id": getattr(response, "id", None),
                "function_call_count": len(function_calls),
                "function_calls": function_calls,
                "output_text_preview": (response.output_text or "")[:500],
            },
        )
        return response

    def _build_initial_input(
        self,
        session: SessionState,
        user_message: str,
    ) -> list[dict[str, Any]]:
        context = {
            "session_id": session.session_id,
            "user_id": session.user_id,
            "recent_user_messages": session.user_messages[-8:],
            "recent_open_questions": session.unresolved_questions[-5:],
            "current_time_utc": datetime.now(timezone.utc).isoformat(),
        }
        content = (
            "浠ヤ笅鏄綋鍓嶄細璇濅笂涓嬫枃锛圝SON锛夛細\n"
            f"{json.dumps(context, ensure_ascii=False)}\n\n"
            "璇峰鐞嗘湰杞敤鎴疯姹傦細\n"
            f"{user_message}"
        )
        return [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": content}],
            }
        ]

    @staticmethod
    def _system_input(text: str) -> dict[str, Any]:
        return {"role": "system", "content": [{"type": "input_text", "text": text}]}

    def _execute_tool_call(
        self,
        session: SessionState,
        tool_name: str,
        raw_arguments: str,
    ) -> Any:
        self._check_for_cancellation(session, stage=f"tool_start:{tool_name}")
        try:
            arguments = json.loads(raw_arguments) if raw_arguments else {}
        except json.JSONDecodeError:
            arguments = {}

        handler = self._tool_handlers.get(tool_name)
        if not handler:
            result: Any = {"error": f"unknown_tool:{tool_name}"}
        else:
            try:
                result = handler(session, arguments)
            except Exception as exc:
                result = {"error": f"{tool_name}_failed", "message": str(exc)}

        session.tool_trace.append(
            {
                "tool": tool_name,
                "args": arguments,
                "result": result,
                "result_preview": str(result)[:400],
            }
        )
        self._trace(
            session,
            "tool_result",
            {
                "tool_name": tool_name,
                "args": arguments,
                "is_error": isinstance(result, dict) and "error" in result,
                "result": self._json_safe(result),
                "result_preview": str(result)[:500],
            },
        )
        self._check_for_cancellation(session, stage=f"tool_end:{tool_name}")
        return result

    def _tool_get_user_profile(self, session: SessionState, args: dict[str, Any]) -> Any:
        user_id = str(args.get("user_id") or session.user_id)
        return self.tools.get_user_profile(user_id)

    def _tool_search_kb(self, _session: SessionState, args: dict[str, Any]) -> Any:
        intent = str(args.get("intent") or "")
        if not intent:
            return {"error": "missing_intent"}
        return self.tools.search_kb(intent)

    def _tool_get_service_status(self, _session: SessionState, args: dict[str, Any]) -> Any:
        service = str(args.get("service") or "")
        region = str(args.get("region") or "")
        if not service or not region:
            return {"error": "missing_service_or_region"}
        return self.tools.get_service_status(service, region)

    def _tool_get_auth_events(self, session: SessionState, args: dict[str, Any]) -> Any:
        user_id = str(args.get("user_id") or session.user_id)
        service = str(args.get("service") or "")
        if not service:
            return {"error": "missing_service"}
        return self.tools.get_auth_events(user_id, service)

    def _tool_get_team_signals(self, _session: SessionState, args: dict[str, Any]) -> Any:
        team = str(args.get("team") or "")
        service = str(args.get("service") or "")
        if not team or not service:
            return {"error": "missing_team_or_service"}
        return self.tools.get_team_signals(team, service)

    def _tool_get_resolution_signal(self, _session: SessionState, args: dict[str, Any]) -> Any:
        service = str(args.get("service") or "")
        region = str(args.get("region") or "")
        intent = str(args.get("intent") or "")
        if not service or not region or not intent:
            return {"error": "missing_service_region_or_intent"}
        return self.tools.get_resolution_signal(service, region, intent)

    def _tool_get_policy_rules(self, _session: SessionState, args: dict[str, Any]) -> Any:
        intent = str(args.get("intent") or "")
        if not intent:
            return {"error": "missing_intent"}
        return self.tools.get_policy_rules(intent)

    def _tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "name": "get_user_profile",
                "description": "Get user profile from directory. If user_id omitted, use current session user.",
                "parameters": {
                    "type": "object",
                    "properties": {"user_id": {"type": "string"}},
                    "additionalProperties": False,
                },
            },
            {
                "type": "function",
                "name": "search_kb",
                "description": "Search troubleshooting articles by intent tag, mainly okta_login in this demo.",
                "parameters": {
                    "type": "object",
                    "properties": {"intent": {"type": "string"}},
                    "required": ["intent"],
                    "additionalProperties": False,
                },
            },
            {
                "type": "function",
                "name": "get_service_status",
                "description": "Get service global/regional status.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "service": {"type": "string"},
                        "region": {"type": "string"},
                    },
                    "required": ["service", "region"],
                    "additionalProperties": False,
                },
            },
            {
                "type": "function",
                "name": "get_auth_events",
                "description": "Get recent authentication events for a user and service.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "user_id": {"type": "string"},
                        "service": {"type": "string"},
                    },
                    "required": ["service"],
                    "additionalProperties": False,
                },
            },
            {
                "type": "function",
                "name": "get_team_signals",
                "description": "Get team-level affected users count for a service.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "team": {"type": "string"},
                        "service": {"type": "string"},
                    },
                    "required": ["team", "service"],
                    "additionalProperties": False,
                },
            },
            {
                "type": "function",
                "name": "get_resolution_signal",
                "description": "Get historical resolution/escalation signal by service/region/intent.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "service": {"type": "string"},
                        "region": {"type": "string"},
                        "intent": {"type": "string"},
                    },
                    "required": ["service", "region", "intent"],
                    "additionalProperties": False,
                },
            },
            {
                "type": "function",
                "name": "get_policy_rules",
                "description": "Get policy rules for an intent. Use for boundary decisions.",
                "parameters": {
                    "type": "object",
                    "properties": {"intent": {"type": "string"}},
                    "required": ["intent"],
                    "additionalProperties": False,
                },
            },
        ]

    def _parse_decision(self, output_text: str) -> dict[str, Any]:
        raw = (output_text or "").strip()
        if not raw:
            raise RuntimeError("模型未返回可解析输出。")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"模型输出不是有效 JSON: {exc}") from exc

        try:
            confidence = float(data.get("confidence", 0.5))
        except (TypeError, ValueError):
            confidence = 0.5

        status = str(data.get("status", "ongoing"))
        if status not in {"resolved", "escalated", "ongoing"}:
            status = "ongoing"

        return {
            "reply": str(data.get("reply", "")),
            "status": status,
            "confidence": confidence,
            "escalation_title": str(data.get("escalation_title", "")),
            "escalation_reason": str(data.get("escalation_reason", "")),
            "evidence": self._ensure_str_list(data.get("evidence", [])),
            "resolved_actions": self._ensure_str_list(data.get("resolved_actions", [])),
            "open_questions": self._ensure_str_list(data.get("open_questions", [])),
        }

    def _apply_output_guard(
        self,
        session: SessionState,
        user_message: str,
        decision: dict[str, Any],
    ) -> dict[str, Any]:
        latest = user_message.lower()
        normalized = {
            "reply": str(decision.get("reply", "")),
            "status": str(decision.get("status", "ongoing")),
            "confidence": float(decision.get("confidence", 0.5)),
            "escalation_title": str(decision.get("escalation_title", "")),
            "escalation_reason": str(decision.get("escalation_reason", "")),
            "evidence": self._ensure_str_list(decision.get("evidence", [])),
            "resolved_actions": self._ensure_str_list(decision.get("resolved_actions", [])),
            "open_questions": self._ensure_str_list(decision.get("open_questions", [])),
        }

        if normalized["status"] not in {"resolved", "escalated", "ongoing"}:
            normalized["status"] = "ongoing"

        if self._is_out_of_scope(latest):
            normalized["status"] = "ongoing"
            normalized["confidence"] = min(normalized["confidence"], 0.7)
            normalized["reply"] = (
                "当前 demo 仅覆盖 Okta 登录/账户问题。"
                "你提到的问题不在本次范围内，请改为 Okta 相关场景，"
                "或转人工 IT 渠道处理。"
            )
            normalized["open_questions"] = ["请确认你当前遇到的是 Okta 登录/账户问题吗？"]
            normalized["resolved_actions"] = []
            normalized["escalation_title"] = ""
            normalized["escalation_reason"] = ""
            normalized["evidence"] = []
            return normalized

        if self._needs_clarification(session):
            normalized["status"] = "ongoing"
            normalized["confidence"] = min(normalized["confidence"], 0.72)
            normalized["reply"] = (
                "我可以继续协助你处理 Okta 登录问题。为避免误判，我先确认 3 个关键信息：\n"
                "1. 你当前看到的具体报错是什么（例如 LOCKED_OUT、MFA 失败）？\n"
                "2. 你已经尝试过哪些操作（例如重置密码）？\n"
                "3. 是否有明确时间紧急性（例如 30 分钟后开会）？\n"
                "你回复后我会继续做多源诊断并给出下一步。"
            )
            normalized["open_questions"] = [
                "具体报错信息是什么？",
                "你已尝试过哪些操作？",
                "是否存在明确时间紧急性？",
            ]
            normalized["resolved_actions"] = []
            normalized["escalation_title"] = ""
            normalized["escalation_reason"] = ""
            normalized["evidence"] = []
            return normalized

        forced = self._enforce_mandatory_escalation(session)
        if forced is not None:
            title, reason, evidence, reply = forced
            normalized["status"] = "escalated"
            normalized["confidence"] = max(normalized["confidence"], 0.88)
            normalized["escalation_title"] = title
            normalized["escalation_reason"] = reason
            normalized["evidence"] = evidence
            normalized["reply"] = reply
            normalized["resolved_actions"] = []

        if normalized["status"] == "resolved":
            if not session.tool_trace:
                normalized["status"] = "ongoing"
                normalized["confidence"] = min(normalized["confidence"], 0.6)
                normalized["reply"] = (
                    "我需要先查询账号与系统状态再给出可执行方案。"
                    "请补充报错提示，我会继续调查。"
                )
                normalized["open_questions"] = ["请提供报错提示或截图关键文字。"]
                normalized["resolved_actions"] = []
                return normalized
            if not normalized["resolved_actions"]:
                normalized["resolved_actions"] = self._extract_numbered_steps(normalized["reply"])

        if normalized["status"] == "escalated":
            if not normalized["escalation_title"]:
                normalized["escalation_title"] = "Okta 鐧诲綍闂鍗囩骇澶勭悊"
            if not normalized["escalation_reason"]:
                normalized["escalation_reason"] = "policy_boundary_or_low_confidence"
            if not normalized["evidence"]:
                normalized["evidence"] = [f"tool_trace_count={len(session.tool_trace)}"]
                if session.tool_trace:
                    normalized["evidence"].append(
                        f"last_tool={session.tool_trace[-1].get('tool', 'unknown')}"
                    )

        if normalized["status"] == "ongoing" and not normalized["open_questions"]:
            normalized["open_questions"] = ["请确认是否为 Okta 登录问题，并补充报错信息。"]

        normalized["confidence"] = self._clamp_confidence(normalized["confidence"])
        return normalized

    def _enforce_mandatory_escalation(
        self,
        session: SessionState,
    ) -> tuple[str, str, list[str], str] | None:
        profile = self._latest_tool_result(session, "get_user_profile")
        if not isinstance(profile, dict):
            try:
                profile = self.tools.get_user_profile(session.user_id)
                self._record_guard_tool_trace(
                    session,
                    "guard_get_user_profile",
                    {"user_id": session.user_id},
                    profile,
                )
            except Exception:
                profile = None

        service_status = self._latest_tool_result(session, "get_service_status")
        if not isinstance(service_status, dict) and isinstance(profile, dict):
            region = str(profile.get("region") or "")
            if region:
                try:
                    service_status = self.tools.get_service_status("okta", region)
                    self._record_guard_tool_trace(
                        session,
                        "guard_get_service_status",
                        {"service": "okta", "region": region},
                        service_status,
                    )
                except Exception:
                    service_status = None
        elif isinstance(service_status, dict) and isinstance(profile, dict):
            if service_status.get("regional") == "unknown":
                region = str(profile.get("region") or "")
                if region:
                    try:
                        service_status = self.tools.get_service_status("okta", region)
                        self._record_guard_tool_trace(
                            session,
                            "guard_get_service_status",
                            {"service": "okta", "region": region},
                            service_status,
                        )
                    except Exception:
                        pass

        resolution = self._latest_tool_result(session, "get_resolution_signal")
        if not isinstance(resolution, dict) and isinstance(profile, dict):
            region = str(profile.get("region") or "")
            if region:
                try:
                    resolution = self.tools.get_resolution_signal("okta", region, "okta_login")
                    self._record_guard_tool_trace(
                        session,
                        "guard_get_resolution_signal",
                        {"service": "okta", "region": region, "intent": "okta_login"},
                        resolution,
                    )
                except Exception:
                    resolution = None

        recent_text = self._recent_user_text(session, turns=4)
        has_failure_signal = self._contains_any(
            recent_text,
            [
                "无法登录",
                "不能登录",
                "登录失败",
                "登不进去",
                "失败",
                "无法验证",
                "can't login",
                "cannot login",
                "unable to login",
                "login failed",
                "locked_out",
                "locked out",
                "mfa",
            ],
        )
        if not has_failure_signal:
            return None

        combined = "\n".join(session.user_messages[-4:])
        urgency_minutes = self._extract_urgency_minutes(combined)
        tried_reset = ("重置" in combined and "密码" in combined) or (
            "reset" in combined.lower() and "password" in combined.lower()
        )

        if isinstance(service_status, dict):
            regional = service_status.get("regional")
            if regional not in {None, "operational", "unknown"}:
                return (
                    "Okta 区域状态异常",
                    "okta_regional_degraded",
                    [
                        f"regional_status={regional}",
                        f"incident_id={service_status.get('incident_id')}",
                    ],
                    "已确认你所在区域的 Okta 服务状态异常，自动排障收益很低。已转人工 IT 优先处理并附带上下文。",
                )

        if isinstance(profile, dict):
            if (
                profile.get("account_locked") is True
                and tried_reset
                and urgency_minutes is not None
                and urgency_minutes <= 45
            ):
                return (
                    "紧急会议前账号锁定",
                    "urgent_locked_account",
                    [
                        "account_locked=true",
                        f"tried_reset={tried_reset}",
                        f"urgency_minutes={urgency_minutes}",
                    ],
                    "当前属于紧急时限且账号锁定场景，我已直接升级人工处理，避免继续自助排障造成业务延误。",
                )

            if profile.get("mfa_enrolled") is None or profile.get("account_locked") is None:
                return (
                    "用户信息不完整需人工核验",
                    "profile_data_incomplete",
                    [
                        f"mfa_enrolled={profile.get('mfa_enrolled')}",
                        f"account_locked={profile.get('account_locked')}",
                    ],
                    "用户关键字段缺失，自动处理风险较高。我已升级给人工 IT 进行身份与状态核验。",
                )

        if isinstance(service_status, dict) and isinstance(resolution, dict):
            regional = service_status.get("regional")
            case_count = int(resolution.get("case_count", 0) or 0)
            unresolved_rate = float(resolution.get("unresolved_rate", 0.0) or 0.0)
            if regional == "operational" and case_count >= 5 and unresolved_rate >= 0.6:
                return (
                    "Okta 状态与历史数据冲突",
                    "okta_observability_conflict",
                    [
                        f"regional_status={regional}",
                        f"resolution_case_count={case_count}",
                        f"resolution_unresolved_rate={unresolved_rate}",
                    ],
                    "状态页显示正常，但历史同类问题升级率异常偏高。为降低误判风险，我已升级人工进一步排查。",
                )

        return None

    @staticmethod
    def _is_out_of_scope(text: str) -> bool:
        out_scope_keywords = [
            "vpn",
            "salesforce",
            "snowflake",
            "grafana",
            "jenkins",
            "tableau",
        ]
        return any(k in text for k in out_scope_keywords) and "okta" not in text

    @staticmethod
    def _extract_numbered_steps(reply: str) -> list[str]:
        steps: list[str] = []
        for line in reply.splitlines():
            line = line.strip()
            match = re.match(r"^\d+\.\s*(.+)$", line)
            if match:
                steps.append(match.group(1).strip())
        return steps

    @staticmethod
    def _extract_urgency_minutes(text: str) -> int | None:
        patterns = [
            r"(\d+)\s*分钟",
            r"(\d+)\s*分鍾",
            r"(\d+)\s*min(?:ute)?s?",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if not match:
                continue
            try:
                return int(match.group(1))
            except ValueError:
                continue
        return None
        try:
            return int(match.group(1))
        except ValueError:
            return None

    @staticmethod
    def _tool_call_signature(function_calls: list[Any]) -> str:
        normalized: list[dict[str, Any]] = []
        for call in function_calls:
            args = getattr(call, "arguments", "")
            parsed_args: Any
            try:
                parsed_args = json.loads(args) if args else {}
            except json.JSONDecodeError:
                parsed_args = args
            normalized.append(
                {
                    "name": getattr(call, "name", ""),
                    "args": parsed_args,
                }
            )
        normalized.sort(key=lambda x: (x["name"], json.dumps(x["args"], sort_keys=True, default=str)))
        blob = json.dumps(normalized, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _latest_tool_result(session: SessionState, tool_name: str) -> Any:
        for item in reversed(session.tool_trace):
            if item.get("tool") == tool_name:
                return item.get("result")
        return None

    def _record_guard_tool_trace(
        self,
        session: SessionState,
        tool_name: str,
        args: dict[str, Any],
        result: Any,
    ) -> None:
        session.tool_trace.append(
            {
                "tool": tool_name,
                "args": args,
                "result": result,
                "result_preview": str(result)[:400],
            }
        )
        self._trace(
            session,
            "guard_tool_result",
            {
                "tool_name": tool_name,
                "args": args,
                "result": self._json_safe(result),
                "result_preview": str(result)[:500],
            },
        )

    @staticmethod
    def _contains_any(text: str, keywords: list[str]) -> bool:
        return any(keyword in text for keyword in keywords)

    @staticmethod
    def _recent_user_text(session: SessionState, turns: int = 4) -> str:
        return "\n".join(session.user_messages[-turns:]).lower()

    def _needs_clarification(self, session: SessionState) -> bool:
        text = self._recent_user_text(session)
        compact_text = re.sub(r"\s+", "", text)

        has_okta_signal = self._contains_any(
            text,
            ["okta", "okt a"],
        )
        has_failure_signal = self._contains_any(
            text,
            [
                "无法登录",
                "不能登录",
                "登录失败",
                "登不进去",
                "失败",
                "无法验证",
                "can't login",
                "cannot login",
                "unable to login",
                "login failed",
                "locked_out",
                "locked out",
                "mfa失败",
                "mfa 失败",
            ],
        )
        has_action_signal = self._contains_any(
            text,
            [
                "reset",
                "password",
                "重置",
                "密码",
                "尝试",
                "tried",
            ],
        )
        has_detail_signal = self._contains_any(
            text,
            [
                "error",
                "报错",
                "错误",
                "code",
                "重置密码",
                "reset password",
                "mfa",
                "验证码",
                "验证器",
                "验证身份",
                "换手机",
                "minutes",
                "分钟",
                "meeting",
                "会议",
                "urgent",
                "紧急",
            ],
        )
        has_time_signal = bool(re.search(r"\b\d{1,3}\b", text))
        has_substantial_context = len(compact_text) >= 26

        # Input encoding from different terminals may lose non-ASCII keywords.
        # Fall back to context-length and numeric/time clues to avoid over-clarifying.
        if not has_failure_signal and has_okta_signal and has_substantial_context:
            has_failure_signal = True
        if not has_detail_signal and (has_action_signal or has_time_signal):
            has_detail_signal = True

        # If user does not even mention Okta, ask clarification first.
        if not has_okta_signal:
            return True

        # Mentioning Okta alone is not enough for diagnosis.
        if not has_failure_signal:
            return True

        # Failure is stated but details are missing: keep clarifying.
        if not has_detail_signal:
            return True

        return False

    def _trace(self, session: SessionState, event: str, payload: dict[str, Any]) -> None:
        tracer = self._session_tracers.get(session.session_id)
        if not tracer:
            return
        safe_payload = dict(payload)
        safe_payload["session_id"] = session.session_id
        safe_payload["user_id"] = session.user_id
        tracer.write(event, safe_payload)

    def _check_for_cancellation(self, session: SessionState, stage: str) -> None:
        cancel_payload = self._consume_cancel_request(session)
        if cancel_payload is None:
            return
        reason = str(cancel_payload.get("reason") or "cancelled_by_user")
        self._trace(
            session,
            "turn_cancelled",
            {
                "stage": stage,
                "reason": reason,
                "cancel_requested_at": cancel_payload.get("requested_at"),
            },
        )
        raise TurnCancelled("当前请求已取消。")

    def _consume_cancel_request(self, session: SessionState) -> dict[str, Any] | None:
        cancel_path = self.get_cancel_flag_path(session.session_id)
        if not cancel_path.exists():
            return None

        try:
            raw = cancel_path.read_text(encoding="utf-8").strip()
            payload = json.loads(raw) if raw else {}
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}

        try:
            cancel_path.unlink()
        except OSError:
            pass
        return payload

    @staticmethod
    def _preview_input_item(item: dict[str, Any]) -> dict[str, Any]:
        preview: dict[str, Any] = {"type": item.get("type"), "role": item.get("role")}
        if item.get("type") == "function_call_output":
            output = str(item.get("output", ""))
            preview["call_id"] = item.get("call_id")
            preview["output_preview"] = output[:200]
            return preview

        content = item.get("content")
        if isinstance(content, list) and content:
            first = content[0]
            if isinstance(first, dict):
                preview["content_type"] = first.get("type")
                preview["text_preview"] = str(first.get("text", ""))[:200]
        return preview

    @staticmethod
    def _json_safe(value: Any) -> Any:
        try:
            json.dumps(value, ensure_ascii=False)
            return value
        except TypeError:
            return str(value)

    @staticmethod
    def _ensure_str_list(value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        return [str(item) for item in value]

    @staticmethod
    def _clamp_confidence(value: float) -> float:
        return max(0.0, min(1.0, float(value)))

    def _build_escalation_packet(
        self,
        session: SessionState,
        title: str,
        reason: str,
        confidence: float,
        evidence: list[str],
    ) -> dict[str, Any]:
        packet = {
            "ticket_title": title,
            "ticket_reason": reason,
            "priority": "P1" if ("urgent" in reason.lower() or "紧急" in title) else "P2",
            "session_id": session.session_id,
            "user_id": session.user_id,
            "conversation_summary": " | ".join(session.user_messages[-6:]),
            "evidence": evidence,
            "resolved_actions": session.resolved_actions[-10:],
            "open_questions": session.unresolved_questions[-10:],
            "tool_trace": session.tool_trace[-12:],
            "agent_confidence": confidence,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        return packet

    def export_session_snapshot(self, session: SessionState) -> dict[str, Any]:
        return asdict(session)



