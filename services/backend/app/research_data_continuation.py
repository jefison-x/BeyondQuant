"""Durable, one-shot continuation after conversation-scoped market preparation.

The store binds a verified data-demand event to the exact ACP root and user
message that requested it. It never dispatches work; Gateway and Runtime own
the continuation transport and lifecycle.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid

from sqlalchemy.exc import SQLAlchemyError

from .data_demand import DataDemandConflict, DataDemandNotFound, DataDemandPersistenceError
from .db import PgStoreMixin, execute, fetch_one
from .domain_call_admission import (
    _FUND_NAV_TOOL, _INDEX_HISTORY_TOOL, _INDUSTRY_RESEARCH_TOOL,
    _canonical_acp_arguments, _require_research_continuation_arguments,
)

from .fund_event_research import DIVIDEND_KIND, FUND_EVENT_DISCLOSURES, FUND_EVENT_KINDS, HOLDINGS_KIND, SPLIT_KIND
from .fund_research import ETF_PRICE_SHARE_KIND, ETF_SYMBOL, FUND_NAV_KIND, FUND_RESEARCH_SYMBOLS
from .macro_releases import MACRO_KIND, MACRO_TOOL
from .user_auth import research_sync_groups
from .industry_preparation import BREADTH_REPAIR_KIND, INDUSTRY_REPAIR_KINDS, SW2021_SYMBOL


_ROOT = re.compile(r"^[0-9a-f]{32}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CONTINUATION = re.compile(r"^rdcontinuation_[0-9a-f]{32}$")


def _canonical_sha256(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _message_sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class ResearchDataContinuationStore(PgStoreMixin):
    """Persist a verified data-ready event and its single dispatch binding."""

    SCHEMA_DDL = [
        """
        CREATE TABLE IF NOT EXISTS research_data_continuations (
            continuation_id TEXT PRIMARY KEY CHECK (continuation_id ~ '^rdcontinuation_[0-9a-f]{32}$'),
            demand_id TEXT NOT NULL REFERENCES data_demands(demand_id),
            owner_principal TEXT NOT NULL,
            workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
            conversation_id TEXT NOT NULL REFERENCES product_conversations(conversation_id),
            session_id TEXT NOT NULL,
            trace_id TEXT NOT NULL,
            source_root_id TEXT NOT NULL REFERENCES agent_runtime_turns(root_run_id),
            source_boot_id TEXT NOT NULL,
            source_observation_id TEXT NOT NULL REFERENCES agent_acp_tool_ingress_observations(mcp_request_id),
            source_arguments_sha256 TEXT NOT NULL,
            source_message_id TEXT NOT NULL REFERENCES product_conversation_messages(message_id),
            source_message_sequence BIGINT NOT NULL,
            source_message_sha256 TEXT NOT NULL,
            scope_json JSONB NOT NULL,
            requirements_json JSONB NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('waiting','dispatching','bound','succeeded','failed','cancelled')),
            reason TEXT NOT NULL DEFAULT 'awaiting_verified_data',
            ready_input_sha256 TEXT,
            dispatch_boot_id TEXT,
            dispatch_content_sha256 TEXT,
            dispatch_root_id TEXT UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            claimed_at TIMESTAMPTZ,
            bound_at TIMESTAMPTZ,
            UNIQUE(demand_id,source_message_id)
        )
        """,
        """CREATE INDEX IF NOT EXISTS research_data_continuations_waiting
            ON research_data_continuations(conversation_id,owner_principal,workspace_id,created_at)
            WHERE status='waiting'""",
        """CREATE INDEX IF NOT EXISTS research_data_continuations_demand
            ON research_data_continuations(demand_id,owner_principal,workspace_id)""",
    ]

    def __init__(self, database_url: str | None = None) -> None:
        try:
            super().__init__(database_url)
        except SQLAlchemyError as error:
            raise DataDemandPersistenceError("research data continuation storage is unavailable") from error

    @staticmethod
    def _context_values(context: dict[str, str]) -> tuple[str, str, str, str]:
        values = tuple(context.get(field) for field in (
            "owner_principal", "workspace_id", "session_id", "trace_id",
        ))
        if any(not isinstance(value, str) or not value for value in values):
            raise ValueError("exact research continuation context required")
        return values  # type: ignore[return-value]

    @staticmethod
    def _require_active_conversation(connection, conversation_id: str, context: dict[str, str], *, lock=True):
        owner, workspace, session, trace = ResearchDataContinuationStore._context_values(context)
        lock_clause = "FOR UPDATE OF c FOR SHARE OF u,w,m" if lock else "FOR SHARE OF c,u,w,m"
        row = fetch_one(connection, f"""SELECT c.conversation_id,c.runtime_session_id,c.trace_id,
                c.message_count,c.status,u.status AS user_status,w.status AS workspace_status,
                m.status AS membership_status,u.role,u.research_sync_groups
            FROM product_conversations c
            JOIN users u ON u.username=c.owner_principal
            JOIN workspaces w ON w.workspace_id=c.workspace_id AND w.owner_user_id=u.user_id
            JOIN workspace_memberships m ON m.workspace_id=w.workspace_id AND m.user_id=u.user_id
            WHERE c.conversation_id=:conversation AND c.owner_principal=:owner AND c.workspace_id=:workspace
              AND c.runtime_session_id=:session AND c.trace_id=:trace
              AND c.status='active' AND u.status='active' AND w.status='active'
              AND m.status='active' AND m.role='owner' {lock_clause}""", {
            "conversation": conversation_id, "owner": owner, "workspace": workspace,
            "session": session, "trace": trace,
        })
        if row is None or "research" not in research_sync_groups(row):
            raise DataDemandNotFound("research conversation is unavailable")
        return row

    @staticmethod
    def _auto_continue_enabled(connection, owner: str) -> bool:
        row = fetch_one(connection, """SELECT o.user_id,o.options_json FROM users u
            LEFT JOIN user_agent_execution_options o ON o.user_id=u.user_id
            WHERE u.username=:owner AND u.status='active'""", {"owner": owner})
        if row is None or row.get("user_id") is None:
            return row is not None
        options = row.get("options_json")
        if not isinstance(options, dict):
            return False
        value = options.get("auto_continue", True)
        return type(value) is bool and value

    @staticmethod
    def _newer_user_message(connection, row) -> bool:
        newer = fetch_one(connection, """SELECT message_id FROM product_conversation_messages
            WHERE conversation_id=:conversation AND owner_principal=:owner AND role='user'
              AND sequence>:sequence ORDER BY sequence DESC LIMIT 1""", {
            "conversation": row["conversation_id"], "owner": row["owner_principal"],
            "sequence": row["source_message_sequence"],
        })
        return newer is not None

    @staticmethod
    def _instruction(
        scope: dict[str, object], data_version: str | None, *, continuation_id: str,
    ) -> str:
        registration = json.dumps({
            "role_id": "quant_orchestrator", "idempotency_key": continuation_id,
        }, separators=(",", ":"))
        start = (
            "继续回答本会话中原用户问题。续研是新一轮执行，第一步调用 byq_agent_run_start，"
            f"参数为 {registration}。等待注册成功，后续授权使用此次返回的 run_id。"
            "不要复用前一轮的 run_id，也不要传 parent_run_id。"
        )
        if scope.get("asset_type") == "macro":
            day = scope["as_of_date"]
            arguments = json.dumps({"as_of_date": f"{day[:4]}-{day[4:6]}-{day[6:]}", "data_version": data_version})
            return (
                start + f"授权并调用 {MACRO_TOOL}（resource_type 为 market_data，resource_id 为 CN_MACRO），"
                f"使用精确参数 {arguments}。按原截止日报告各指标的已发布数值、来源和修订阶段，"
                "明确列出不可见的指标。版本可引用前十二位，不得扩大范围或再次补数。"
            )
        if scope.get("asset_type") == "fund":
            symbol = scope["symbols"][0]
            kind = scope.get("capability_id") or (ETF_PRICE_SHARE_KIND if symbol == ETF_SYMBOL else FUND_NAV_KIND)
            arguments = {"scope_kind": kind, "data_version": data_version}
            date_fields = ("start_date", "end_date")
            if kind == FUND_NAV_KIND or kind in FUND_EVENT_DISCLOSURES:
                date_fields += ("as_of_date",)
            if kind == FUND_NAV_KIND:
                arguments["nav_basis"] = "unit_nav"
            for key in date_fields:
                day = scope[key]
                arguments[key] = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            serialized = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            checks = {
                HOLDINGS_KIND: "按原截止日核对季报公告、披露分组和以基金资产净值为分母的集中度。",
                DIVIDEND_KIND: "分开报告公告、登记、除息和发放日期，以及截至原截止日的各事件状态和每份金额。",
                SPLIT_KIND: "分别报告原始价格、拆分调整参考收益和登记日份额口径。不得从份额变化推定资金流。",
                ETF_PRICE_SHARE_KIND: (
                    "使用共同交易日的未复权收盘价与沪深300收盘点位及其区间涨跌幅。"
                    "单独报告期初、期末份额及变化，单位为万份，不从份额变化推定资金流。"
                ),
                FUND_NAV_KIND: "核对公告截止日、可见观测数、收益和最大回撤。",
            }[kind]
            return (
                start + "调用 byq_agent_authorize，action 填 byq_market_fund_research，"
                f"resource_type 填 market_data，resource_id 填 {symbol}。"
                f"然后使用该只读工具和精确参数 {serialized} 复读已核验数据。"
                + checks + "回答原问题并引用实际数据版本。"
                "若数据版本已变或读取失败，说明影响。不得扩大范围、再次补数或修改业务资产。"
            )
        if scope.get("asset_type") == "industry":
            arguments = {"data_version": data_version}
            for key in ("start_date", "end_date"):
                day = scope[key]
                arguments[key] = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            if scope["capability_id"] == BREADTH_REPAIR_KIND:
                arguments["mode"] = "breadth"
                if "industry_code" in scope:
                    arguments["industry_code"] = scope["industry_code"]
                checks = (
                    "按基期有效成分核对纳入日含、剔除日不含的边界。成分收益采用复权收盘收益，"
                    "上涨比例以参与家数为分母。披露历史成分缺口、参与与排除人数和原因。"
                )
            else:
                arguments["fields"] = scope["fields"]
                checks = (
                    "只用已返回的字段和实际交易日，核对申万一级行业及三只宽基的同收盘基期。"
                    "计算收盘涨跌幅时使用期末收盘除以基期收盘减一。行业成交额单位为万元。"
                )
            serialized = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            return (
                start + f"调用 byq_agent_authorize，action 填 {_INDUSTRY_RESEARCH_TOOL}，"
                f"resource_type 填 market_data，resource_id 填 {SW2021_SYMBOL}。"
                f"然后使用该只读工具和精确参数 {serialized} 复读核验数据。"
                + checks + "回答原问题。直接复制工具返回的完整 data_version 一次。"
                "涨跌幅保留两位小数。若数据版本已变或读取失败，说明影响。不得扩大范围、再次补数或修改业务资产。"
            )
        if scope.get("asset_type") == "index":
            arguments = {field: scope[field] for field in ("symbols", "start_date", "end_date")}
            valuation_fields = scope.get("data_requirements", {}).get("index_valuation")
            if valuation_fields is not None:
                arguments["fields"] = valuation_fields
            for field in ("start_date", "end_date"):
                day = scope[field]
                arguments[field] = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            arguments["data_version"] = data_version
            serialized = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            interpretation = (
                "工具返回 ready 时原样展示 verified_summary_markdown，包括指标口径、来源、分位与样本计数。"
                "仅在用户需要且有已核验证据时补充解读。不要另写未核实的计算公式、从分位推断估值合理性或未来收益，"
                "也不要根据这次只读工具调用断言整个研究没有访问供应商。"
                if valuation_fields is not None else
                "工具返回 ready 时原样展示 verified_summary_markdown 的核验表格和来源，随后解释用户所问内容。"
                "涨跌幅使用 close_to_close_return_pct。盘中极值使用 lowest_intraday_price 和 highest_intraday_price，"
                "收盘极值使用 lowest_close 和 highest_close。仅在用户需要时补充这些指标。"
                "描述走势顺序或最大回撤前，先读取能支持结论的按日序列。"
            )
            return (
                start
                + "调用 byq_agent_authorize，action 填 byq_market_index_daily，可省略资源类型和资源标识，"
                f"然后使用该只读工具重新读取已核验数据，参数为 {serialized}。"
                + interpretation
                + "需要明细时用 offset 和 limit 翻页，"
                "其他参数保持一致。如版本变化、读取失败或仍缺数据，说明对结论的影响。"
                "不得扩大范围、再次补数或修改业务资产。"
            )
        public_scope = {key: scope[key] for key in (
            "symbols", "start_date", "end_date", "data_requirements",
        ) if key in scope}
        serialized = json.dumps(public_scope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        data_requirements = scope.get("data_requirements", {})
        reads = [
            "byq_market_daily：只读范围内的日线行情。参数使用 ts_code 和 trade_date，"
            "或 ts_code、start_date、end_date；ts_code 只能取上方 symbols，日期不得越过已核验范围。"
        ]
        if "daily_basic" in data_requirements:
            reads.append(
                "byq_market_valuation：仅在原问题需要估值时调用，symbols 只能取上方 symbols，"
                "fields 必须与上方 data_requirements.daily_basic 完全相同，trade_date 必须在已核验日期范围内。"
            )
        if "fundamentals" in data_requirements:
            reads.append(
                "byq_market_fundamentals：仅在原问题需要财务指标时调用，symbols 只能取上方 symbols，"
                "fields 必须与上方 data_requirements.fundamentals 完全相同，as_of_date 必须在已核验日期范围内。"
            )
        read_plan = "；".join(reads)
        content = (
            start + "原问题与此前对话已在上下文中，不要替换或扩展问题。"
            f"数据中心已持久化核验以下范围：{serialized}。本轮可用只读工具为：{read_plan}。"
            "工具所涉证券只能从上方 symbols 中选择。调用每种工具前，先通过 byq_agent_authorize"
            "使用 action=工具名、resource_type=market_data、resource_id=单个证券代码分别授权，读取后通过 byq_agent_audit"
            "记录对应工具及结果。不得调用上述清单之外的数据工具。"
            "直接回答原问题，不罗列无关指标。单只沪深 A 股的日线收盘价用元表示，在数值后标明单位。股票按股计价，只写一次价格，不得使用基金的每份或元/份。"
            "读单日涨跌幅时，优先读取该日行情记录中的昨收字段。证券名称只能照抄工具实际返回的名称，"
            "没有返回名称时使用证券代码，不得根据代码猜测或改写名称。"
            "核对数据日期、指标口径、来源和缺项，再完成研究。不得发起补数、扩大范围、修改业务资产或交易。"
            "如复读后仍缺字段，明确说明缺口及其对结论的影响，不要补造数据。工具失败时不得向用户复述错误码、"
            "内部字段名或接口路径，只用简明中文说明未能核验的数据及其对结论的影响，不得声称研究已完成。"
        )
        if len(content.encode("utf-8")) > 4096:
            raise DataDemandConflict("verified research scope exceeds continuation prompt bounds")
        return content

    @staticmethod
    def _assess_ready(row, readiness_store) -> str | None:
        scope = row.get("scope_json")
        requirements = row.get("requirements_json")
        if (not isinstance(scope, dict) or scope.get("kind") != "conversation_research"
                or not isinstance(requirements, list) or not 1 <= len(requirements) <= 16):
            return None
        if scope.get("asset_type") == "macro":
            if (len(requirements) != 1 or not isinstance(requirements[0], dict)
                    or requirements[0].get("kind") != MACRO_KIND):
                return None
            assessment = readiness_store.assess(requirements[0], projection_scope=scope)
            digest = assessment.get("ready_input_sha256")
            return digest if (
                assessment.get("state") == "ready" and isinstance(digest, str) and _SHA256.fullmatch(digest)
            ) else None
        index_history = scope.get("asset_type") == "index"
        if scope.get("asset_type") == "industry":
            if (len(requirements) != 1 or not isinstance(requirements[0], dict)
                    or requirements[0].get("kind") not in INDUSTRY_REPAIR_KINDS
                    or requirements[0].get("kind") != scope.get("capability_id")):
                return None
            assessment = readiness_store.assess(requirements[0], projection_scope=scope)
            digest = assessment.get("ready_input_sha256")
            return digest if (
                assessment.get("state") == "ready" and isinstance(digest, str) and _SHA256.fullmatch(digest)
            ) else None
        if scope.get("asset_type") == "fund":
            if len(requirements) != 1 or not isinstance(requirements[0], dict):
                return None
            requirement = requirements[0]
            kind = requirement.get("kind")
            if "capability_id" in scope:
                if kind not in FUND_EVENT_KINDS or kind != scope["capability_id"]:
                    return None
                assessment = readiness_store.assess(requirement, projection_scope=scope)
                digest = assessment.get("ready_input_sha256")
                return digest if (
                    assessment.get("state") == "ready" and isinstance(digest, str) and _SHA256.fullmatch(digest)
                ) else None
            if (not isinstance(kind, str) or kind not in FUND_RESEARCH_SYMBOLS
                    or scope.get("symbols") != [FUND_RESEARCH_SYMBOLS[kind]]
                    or scope.get("start_date") != requirement.get("start_date")
                    or scope.get("end_date") != requirement.get("end_date")):
                return None
            if kind == FUND_NAV_KIND:
                if scope.get("nav_basis") != "unit_nav" or scope.get("as_of_date") != scope.get("end_date"):
                    return None
            elif {"nav_basis", "as_of_date"} & scope.keys():
                return None
            assessment = readiness_store.assess(requirement)
            digest = assessment.get("ready_input_sha256")
            return digest if (
                assessment.get("state") == "ready" and isinstance(digest, str) and _SHA256.fullmatch(digest)
            ) else None
        if index_history and len(requirements) != 1:
            return None
        if (not isinstance(scope.get("symbols"), list) or not scope["symbols"]
                or not isinstance(scope.get("start_date"), str)
                or not isinstance(scope.get("end_date"), str)
                or not isinstance(scope.get("data_requirements", {}), dict)):
            return None
        index_kind = "index_valuation" if "index_valuation" in scope.get("data_requirements", {}) else "index_history"
        identities: list[dict[str, str]] = []
        for requirement in requirements:
            if not isinstance(requirement, dict):
                return None
            if index_history and requirement.get("kind") != index_kind:
                return None
            if not index_history and requirement.get("kind") in ("index_history", "index_valuation"):
                return None
            if (requirement.get("symbols") != scope["symbols"]
                    or requirement.get("start_date") != scope["start_date"].replace("-", "")
                    or requirement.get("end_date") != scope["end_date"].replace("-", "")
                    or requirement.get("declared", {}) != scope.get("data_requirements", {})):
                return None
            assessment = readiness_store.assess(dict(requirement))
            digest = assessment.get("ready_input_sha256")
            if (assessment.get("state") != "ready" or not assessment.get("required_session_count")
                    or not assessment.get("required_cell_count") or not isinstance(digest, str)
                    or _SHA256.fullmatch(digest) is None):
                return None
            identities.append({
                "requirement_sha256": str(requirement.get("requirement_sha256", "")),
                "ready_input_sha256": digest,
            })
        return identities[0]["ready_input_sha256"] if len(identities) == 1 else _canonical_sha256(identities)

    @classmethod
    def _source_root_is_settled(cls, connection, row) -> bool:
        if not cls._source_ingress_is_settled(row):
            return False
        root = fetch_one(connection, """SELECT 1 AS settled FROM agent_runtime_turns
            WHERE root_run_id=:root AND status='completed' AND authority_status='closed'
              AND authority_boot_id=:boot AND terminal_sequence IS NOT NULL
              AND terminal_event_sha256 IS NOT NULL AND terminal_unknown_claim_count=0
              AND terminal_acp_ingress_sha256 IS NOT NULL AND terminal_acp_ingress_sequence>=:sequence""", {
            "root": row["source_root_id"], "boot": row["source_boot_id"], "sequence": row["observation_sequence"],
        })
        return root is not None

    @staticmethod
    def _source_ingress_is_settled(row) -> bool:
        settlement = row.get("observation_settlement")
        return (row.get("observation_status") == "settled" and isinstance(settlement, dict)
                and settlement.get("outcome") == "settled"
                and settlement.get("mcp_request_id") == row.get("source_observation_id")
                and settlement.get("root_run_id") == row.get("source_root_id")
                and settlement.get("runtime_boot_id") == row.get("source_boot_id")
                and settlement.get("tool_name") == "byq_data_demand_create"
                and settlement.get("sequence") == row.get("observation_sequence"))

    @staticmethod
    def _public(row, *, instruction: str | None = None) -> dict[str, object]:
        result: dict[str, object] = {
            "schema_version": "research-data-continuation.v1",
            "continuation_id": row["continuation_id"], "status": row["status"],
            "reason": row["reason"], "demand_id": row["demand_id"],
            "conversation_id": row["conversation_id"], "owner_principal": row["owner_principal"],
            "workspace_id": row["workspace_id"], "session_id": row["session_id"],
            "trace_id": row["trace_id"], "source_root_id": row["source_root_id"],
            "source_message_id": row["source_message_id"],
            "source_message_sha256": row["source_message_sha256"],
            "ready_input_sha256": row.get("ready_input_sha256"),
            "scope": dict(row.get("scope_json") or {}),
            "scope_json": dict(row.get("scope_json") or {}),
            "requirements": list(row.get("requirements_json") or []),
            "content_sha256": row.get("dispatch_content_sha256"),
        }
        if instruction is not None:
            result["instruction"] = instruction
        return result

    def read_index_history(self, scope, observation_id, arguments, read, *, foreground_tool=None):
        """Read only through the exact ingress and its sealed scope, if any."""
        digest, _ = _canonical_acp_arguments(arguments)
        params = {**scope, "observation": observation_id, "arguments": digest,
                  "tool": foreground_tool or _INDEX_HISTORY_TOOL}
        with self._transaction() as connection:
            ingress = fetch_one(connection, """SELECT i.origin,i.depth FROM agent_acp_tool_ingress_observations i
                JOIN agent_runtime_turns t ON t.root_run_id=i.root_run_id
                WHERE i.mcp_request_id=:observation AND i.root_run_id=:root AND i.runtime_boot_id=:boot_id
                  AND i.owner_principal=:owner AND i.workspace_id=:workspace AND i.session_id=:session
                  AND i.actor_principal=:actor AND i.trace_id=:trace AND i.dsh_run_id=:generation
                  AND i.tool_name=:tool AND i.arguments_sha256=:arguments AND i.status='pending'
                  AND t.status='active' AND t.authority_status='active' AND t.authority_boot_id=:boot_id
                  AND EXISTS (SELECT 1 FROM agent_runtime_authority_current a
                    WHERE a.authority_key='current' AND a.boot_id=:boot_id)""", params)
            if ingress is None:
                raise DataDemandConflict("指数行情读取没有匹配的当前会话授权。")
            continuation = fetch_one(connection, """SELECT * FROM research_data_continuations
                WHERE dispatch_root_id=:root FOR SHARE""", params)
            if foreground_tool is not None:
                conversation = fetch_one(connection, """SELECT conversation_id FROM product_conversations
                    WHERE owner_principal=:owner AND workspace_id=:workspace AND runtime_session_id=:session
                      AND trace_id=:trace AND status='active' FOR SHARE""", params)
                if ingress != {"origin": "root", "depth": 0} or conversation is None:
                    raise DataDemandConflict("前台行情研究读取仅适用于当前已授权的研究会话。")
                self._require_active_conversation(connection, conversation["conversation_id"], {
                    "owner_principal": scope["owner"], "workspace_id": scope["workspace"],
                    "session_id": scope["session"], "trace_id": scope["trace"],
                }, lock=False)
            if continuation is None:
                return read(False)
            asset_type = continuation["scope_json"].get("asset_type")
            if (continuation["status"] != "bound" or ingress != {"origin": "root", "depth": 0}
                    or not ((foreground_tool is None and asset_type == "index")
                            or (foreground_tool == _FUND_NAV_TOOL and asset_type == "fund")
                            or (foreground_tool == _INDUSTRY_RESEARCH_TOOL and asset_type == "industry")
                            or (foreground_tool == MACRO_TOOL and asset_type == "macro"))):
                raise DataDemandConflict("该续研授权未绑定此行情范围。")
            version = continuation["ready_input_sha256"]
            _require_research_continuation_arguments(
                continuation["scope_json"], params["tool"], arguments, data_version=version,
            )
            return read(True)

    def watch(self, connection, demand_id: str, acp_scope: dict[str, str],
              observation_id: str, arguments_sha256: str) -> dict[str, object]:
        """Atomically attach the exact root observation to a conversation demand."""
        if (not isinstance(demand_id, str) or not demand_id
                or not isinstance(observation_id, str) or _ROOT.fullmatch(observation_id) is None
                or not isinstance(arguments_sha256, str) or _SHA256.fullmatch(arguments_sha256) is None
                or not isinstance(acp_scope, dict)):
            raise ValueError("exact data preparation observation required")
        owner, workspace, actor = (acp_scope.get("owner"), acp_scope.get("workspace"), acp_scope.get("actor"))
        session, trace = acp_scope.get("session"), acp_scope.get("trace")
        root_id, boot_id = acp_scope.get("root"), acp_scope.get("boot_id")
        if (any(not isinstance(value, str) or not value for value in (owner, workspace, actor, session, trace))
                or actor != "byq-product-agent-" + session
                or not isinstance(root_id, str) or _ROOT.fullmatch(root_id) is None
                or not isinstance(boot_id, str) or _ROOT.fullmatch(boot_id) is None):
            raise ValueError("exact trusted ACP data preparation scope required")
        params = {"id": demand_id, "owner": owner, "workspace": workspace, "session": session, "trace": trace}
        demand = fetch_one(connection, """SELECT * FROM data_demands WHERE demand_id=:id FOR SHARE""", params)
        if (demand is None or demand["owner_principal"] != owner or demand["workspace_id"] != workspace
                or demand["session_id"] != session or demand["trace_id"] != trace
                or not isinstance(demand.get("scope_json"), dict)
                or demand["scope_json"].get("kind") != "conversation_research"):
            raise DataDemandConflict("data demand does not match the exact research conversation")
        conversation = fetch_one(connection, """SELECT conversation_id FROM product_conversations
            WHERE owner_principal=:owner AND workspace_id=:workspace AND runtime_session_id=:session
              AND trace_id=:trace AND status='active' FOR SHARE""", params)
        if conversation is None:
            raise DataDemandNotFound("research conversation is unavailable")
        self._require_active_conversation(connection, conversation["conversation_id"], {
            "owner_principal": owner, "workspace_id": workspace, "session_id": session, "trace_id": trace,
        }, lock=False)
        authority = fetch_one(connection, "SELECT boot_id FROM agent_runtime_authority_current WHERE authority_key='current'")
        root = fetch_one(connection, """SELECT * FROM agent_runtime_turns WHERE root_run_id=:root FOR SHARE""",
                         {"root": root_id})
        if (authority is None or authority["boot_id"] != boot_id or root is None
                or (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"],
                    root["status"], root["authority_status"], root["authority_boot_id"])
                   != (owner, workspace, session, trace, "active", "active", boot_id)):
            raise DataDemandConflict("source Agent root is not active under current runtime authority")
        ingress = fetch_one(connection, """SELECT * FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:observation FOR SHARE""", {"observation": observation_id})
        if (ingress is None or (ingress["owner_principal"], ingress["workspace_id"], ingress["actor_principal"],
                ingress["session_id"], ingress["trace_id"], ingress["root_run_id"], ingress["runtime_boot_id"],
                ingress["origin"], ingress["depth"], ingress["tool_name"], ingress["arguments_sha256"])
                != (owner, workspace, actor, session, trace, root_id, boot_id, "root", 0,
                    "byq_data_demand_create", arguments_sha256)
                or ingress["status"] not in {"pending", "settled"}):
            raise DataDemandConflict("data preparation does not match its exact root ingress")
        if demand["status"] == "cancelled" or not self._auto_continue_enabled(connection, owner):
            return None
        message = fetch_one(connection, """SELECT m.message_id,m.sequence,m.content FROM product_conversation_messages m
            JOIN product_conversations c ON c.conversation_id=m.conversation_id
            JOIN agent_runtime_turns t ON t.root_run_id=:root
            WHERE m.conversation_id=:conversation AND m.owner_principal=:owner AND m.role='user'
              AND m.created_at<=t.created_at ORDER BY m.created_at DESC,m.sequence DESC LIMIT 1""", {
            "root": root_id, "conversation": conversation["conversation_id"], "owner": owner,
        })
        if message is None or not isinstance(message.get("content"), str) or not message["content"].strip():
            return None
        existing = fetch_one(connection, """SELECT continuation_id,status,source_root_id FROM research_data_continuations
            WHERE demand_id=:demand AND source_message_id=:message FOR UPDATE""",
            {"demand": demand_id, "message": message["message_id"]})
        if existing is not None:
            if existing["source_root_id"] != root_id:
                return None
            return {"continuation_id": existing["continuation_id"], "status": existing["status"]}
        continuation_id = "rdcontinuation_" + uuid.uuid4().hex
        execute(connection, """INSERT INTO research_data_continuations
            (continuation_id,demand_id,owner_principal,workspace_id,conversation_id,session_id,trace_id,
             source_root_id,source_boot_id,source_observation_id,source_arguments_sha256,
             source_message_id,source_message_sequence,source_message_sha256,scope_json,requirements_json,status,reason)
            VALUES (:continuation,:demand,:owner,:workspace,:conversation,:session,:trace,:root,:boot,:observation,
             :arguments,:message,:sequence,:message_sha,:scope,:requirements,'waiting','awaiting_verified_data')""", {
            "continuation": continuation_id, "demand": demand_id, "owner": owner, "workspace": workspace,
            "conversation": conversation["conversation_id"], "session": session, "trace": trace,
            "root": root_id, "boot": boot_id, "observation": observation_id, "arguments": arguments_sha256,
            "message": message["message_id"], "sequence": message["sequence"],
            "message_sha": _message_sha256(message["content"]), "scope": demand["scope_json"],
            "requirements": demand["requirements_json"],
        })
        return {"continuation_id": continuation_id, "status": "waiting"}

    def has_waiting(self, conversation_id: str, *, owner: str, workspace: str) -> bool:
        row = self._fetch_one("""SELECT 1 AS present FROM research_data_continuations r
            JOIN product_conversations c ON c.conversation_id=r.conversation_id
            JOIN users u ON u.username=r.owner_principal
            JOIN workspaces w ON w.workspace_id=r.workspace_id AND w.owner_user_id=u.user_id
            JOIN workspace_memberships m ON m.workspace_id=w.workspace_id AND m.user_id=u.user_id
            WHERE r.conversation_id=:conversation AND r.owner_principal=:owner AND r.workspace_id=:workspace
              AND r.status='waiting' AND c.status='active' AND u.status='active' AND w.status='active'
              AND m.status='active' AND m.role='owner'
              AND (u.research_sync_groups IS NULL OR jsonb_exists(u.research_sync_groups,'research')) LIMIT 1""", {
            "conversation": conversation_id, "owner": owner, "workspace": workspace,
        })
        return row is not None

    def _candidate(self, connection, conversation_id: str, continuation_id: str | None,
                   context: dict[str, str]):
        params = {"conversation": conversation_id, "owner": context["owner_principal"],
                  "workspace": context["workspace_id"], "session": context["session_id"],
                  "trace": context["trace_id"], "id": continuation_id}
        suffix = " AND r.continuation_id=:id" if continuation_id is not None else " AND r.status='waiting'"
        return fetch_one(connection, """SELECT r.*,i.sequence AS observation_sequence,
                i.status AS observation_status,i.settlement_json AS observation_settlement
            FROM research_data_continuations r
            JOIN agent_acp_tool_ingress_observations i ON i.mcp_request_id=r.source_observation_id
            WHERE r.conversation_id=:conversation AND r.owner_principal=:owner AND r.workspace_id=:workspace
              AND r.session_id=:session AND r.trace_id=:trace""" + suffix + " ORDER BY r.created_at,r.continuation_id LIMIT 1 FOR UPDATE OF r", params)

    def _cancel_row(self, connection, row, reason: str) -> None:
        execute(connection, """UPDATE research_data_continuations SET status='cancelled',reason=:reason,updated_at=now()
            WHERE continuation_id=:id AND status IN ('waiting','dispatching') AND dispatch_root_id IS NULL""", {
            "reason": reason, "id": row["continuation_id"],
        })

    def peek(self, conversation_id: str, context: dict[str, str], readiness_store) -> dict[str, object] | None:
        with self._transaction() as connection:
            self._require_active_conversation(connection, conversation_id, context)
            row = self._candidate(connection, conversation_id, None, context)
            if row is None:
                return None
            if not self._auto_continue_enabled(connection, context["owner_principal"]):
                self._cancel_row(connection, row, "auto_continue_disabled")
                return None
            if self._newer_user_message(connection, row):
                self._cancel_row(connection, row, "superseded_by_new_user_message")
                return None
            if not self._source_root_is_settled(connection, row):
                source = fetch_one(connection, "SELECT status,authority_status FROM agent_runtime_turns WHERE root_run_id=:root",
                                   {"root": row["source_root_id"]})
                if source is not None and (source["status"] != "active" or source["authority_status"] != "active"):
                    self._cancel_row(connection, row, "source_root_not_settled")
                return None
            demand = fetch_one(connection, """SELECT scope_json,requirements_json,status FROM data_demands
                WHERE demand_id=:demand AND owner_principal=:owner AND workspace_id=:workspace
                  AND session_id=:session""", {"demand": row["demand_id"], "owner": context["owner_principal"],
                "workspace": context["workspace_id"], "session": context["session_id"]})
            if demand is None or demand["status"] == "cancelled":
                self._cancel_row(connection, row, "data_preparation_cancelled")
                return None
            if demand["status"] in {"failed", "partial"}:
                execute(connection, """UPDATE research_data_continuations SET status='failed',reason=:reason,
                    updated_at=now() WHERE continuation_id=:id AND status='waiting'""", {
                    "reason": "data_preparation_" + str(demand["status"]), "id": row["continuation_id"],
                })
                return None
            if demand["scope_json"] != row["scope_json"] or demand["requirements_json"] != row["requirements_json"]:
                self._cancel_row(connection, row, "frozen_data_scope_changed")
                return None
            if demand["status"] != "ready":
                return None
            ready_input_sha256 = self._assess_ready(row, readiness_store)
            if ready_input_sha256 is None:
                return None
            if row.get("ready_input_sha256") != ready_input_sha256:
                execute(connection, """UPDATE research_data_continuations SET ready_input_sha256=:hash,
                    reason='verified_data_ready',updated_at=now() WHERE continuation_id=:id AND status='waiting'""", {
                    "hash": ready_input_sha256, "id": row["continuation_id"],
                })
                row["ready_input_sha256"] = ready_input_sha256
                row["reason"] = "verified_data_ready"
            return self._public(row)

    def claim(self, conversation_id: str, continuation_id: str, context: dict[str, str], readiness_store,
              *, boot_id: str | None = None) -> dict[str, object] | None:
        if not isinstance(continuation_id, str) or _CONTINUATION.fullmatch(continuation_id) is None:
            raise ValueError("continuation_id is invalid")
        if not isinstance(boot_id, str) or _ROOT.fullmatch(boot_id) is None:
            raise ValueError("current runtime boot is required")
        with self._transaction() as connection:
            self._require_active_conversation(connection, conversation_id, context)
            authority = fetch_one(connection, "SELECT boot_id FROM agent_runtime_authority_current WHERE authority_key='current'")
            if authority is None or authority["boot_id"] != boot_id:
                return None
            row = self._candidate(connection, conversation_id, continuation_id, context)
            if (row is None or row["status"] != "waiting" or row["dispatch_root_id"] is not None):
                return None
            if not self._auto_continue_enabled(connection, context["owner_principal"]):
                self._cancel_row(connection, row, "auto_continue_disabled")
                return None
            if self._newer_user_message(connection, row):
                self._cancel_row(connection, row, "superseded_by_new_user_message")
                return None
            if not self._source_root_is_settled(connection, row):
                return None
            demand = fetch_one(connection, """SELECT scope_json,requirements_json,status FROM data_demands
                WHERE demand_id=:demand AND owner_principal=:owner AND workspace_id=:workspace
                  AND session_id=:session FOR SHARE""", {"demand": row["demand_id"], "owner": context["owner_principal"],
                "workspace": context["workspace_id"], "session": context["session_id"]})
            if (demand is None or demand["status"] == "cancelled"
                    or demand["scope_json"] != row["scope_json"]
                    or demand["requirements_json"] != row["requirements_json"]):
                self._cancel_row(connection, row, "data_preparation_cancelled")
                return None
            if demand["status"] in {"failed", "partial"}:
                execute(connection, """UPDATE research_data_continuations SET status='failed',reason=:reason,
                    updated_at=now() WHERE continuation_id=:id AND status='waiting'""", {
                    "reason": "data_preparation_" + str(demand["status"]), "id": continuation_id,
                })
                return None
            if demand["status"] != "ready":
                return None
            ready_input_sha256 = self._assess_ready(row, readiness_store)
            if ready_input_sha256 is None:
                return None
            instruction = self._instruction(
                dict(row["scope_json"]), ready_input_sha256, continuation_id=continuation_id,
            )
            content_sha256 = _message_sha256(instruction)
            updated = fetch_one(connection, """UPDATE research_data_continuations SET status='dispatching',
                reason='dispatch_claimed',ready_input_sha256=:ready,dispatch_boot_id=:boot,
                dispatch_content_sha256=:content,claimed_at=now(),updated_at=now()
                WHERE continuation_id=:id AND status='waiting' AND dispatch_root_id IS NULL RETURNING *""", {
                "ready": ready_input_sha256, "boot": boot_id, "content": content_sha256,
                "id": continuation_id,
            })
            if updated is None:
                return None
            return {**self._public(updated, instruction=instruction), "dispatch_boot_id": boot_id}

    def bind(self, continuation_id: str, payload: dict[str, str]) -> dict[str, str]:
        if not isinstance(continuation_id, str) or _CONTINUATION.fullmatch(continuation_id) is None:
            raise ValueError("continuation_id is invalid")
        if not isinstance(payload, dict) or set(payload) != {
                "owner_principal", "workspace_id", "session_id", "trace_id", "root_run_id", "boot_id", "content_sha256"}:
            raise ValueError("exact runtime binding is required")
        if (not isinstance(payload.get("root_run_id"), str) or _ROOT.fullmatch(payload["root_run_id"]) is None
                or not isinstance(payload.get("boot_id"), str) or _ROOT.fullmatch(payload["boot_id"]) is None
                or not isinstance(payload.get("content_sha256"), str) or _SHA256.fullmatch(payload["content_sha256"]) is None):
            raise ValueError("runtime binding identity is invalid")
        context = {key: payload[key] for key in ("owner_principal", "workspace_id", "session_id", "trace_id")}
        with self._transaction() as connection:
            source = fetch_one(connection, """SELECT conversation_id FROM research_data_continuations
                WHERE continuation_id=:id AND owner_principal=:owner AND workspace_id=:workspace
                  AND session_id=:session AND trace_id=:trace""", {
                "id": continuation_id, "owner": context["owner_principal"], "workspace": context["workspace_id"],
                "session": context["session_id"], "trace": context["trace_id"],
            })
            if source is None:
                raise DataDemandNotFound("research continuation is unavailable")
            conversation_id = source["conversation_id"]
            self._require_active_conversation(connection, conversation_id, context)
            row = self._candidate(connection, conversation_id, continuation_id, context)
            if row is None:
                raise DataDemandNotFound("research continuation is unavailable")
            if self._newer_user_message(connection, row):
                raise DataDemandConflict("research continuation was superseded")
            if not self._auto_continue_enabled(connection, context["owner_principal"]):
                raise DataDemandConflict("automatic continuation is disabled")
            existing = row.get("dispatch_root_id")
            if existing is not None:
                if (existing, row.get("dispatch_boot_id"), row.get("dispatch_content_sha256")) == (
                        payload["root_run_id"], payload["boot_id"], payload["content_sha256"]):
                    return {"continuation_id": continuation_id, "root_run_id": existing}
                raise DataDemandConflict("research continuation is already bound to another runtime root")
            if (row["status"] != "dispatching" or row.get("dispatch_boot_id") != payload["boot_id"]
                    or row.get("dispatch_content_sha256") != payload["content_sha256"]):
                raise DataDemandConflict("runtime binding differs from the claimed continuation")
            authority = fetch_one(connection, "SELECT boot_id FROM agent_runtime_authority_current WHERE authority_key='current'")
            root = fetch_one(connection, "SELECT 1 FROM agent_runtime_turns WHERE root_run_id=:root",
                             {"root": payload["root_run_id"]})
            if (authority is None or authority["boot_id"] != payload["boot_id"] or root is not None
                    or not self._source_root_is_settled(connection, row)):
                raise DataDemandConflict("dispatch requires a fresh root under current runtime authority")
            updated = fetch_one(connection, """UPDATE research_data_continuations SET status='bound',reason='bound',
                dispatch_root_id=:root,bound_at=now(),updated_at=now()
                WHERE continuation_id=:id AND status='dispatching' AND dispatch_root_id IS NULL RETURNING *""", {
                "root": payload["root_run_id"], "id": continuation_id,
            })
            if updated is None:
                raise DataDemandConflict("research continuation binding lost its one-shot claim")
            return {"continuation_id": continuation_id, "root_run_id": payload["root_run_id"]}

    def reject_unbound(self, conversation_id: str, continuation_id: str, context: dict[str, str],
                       *, boot_id: str) -> bool:
        if _CONTINUATION.fullmatch(continuation_id) is None or _ROOT.fullmatch(boot_id) is None:
            raise ValueError("exact dispatch identity required")
        with self._transaction() as connection:
            self._require_active_conversation(connection, conversation_id, context)
            row = self._candidate(connection, conversation_id, continuation_id, context)
            if (row is None or row["status"] != "dispatching" or row["dispatch_root_id"] is not None
                    or row["dispatch_boot_id"] != boot_id):
                return False
            self._finish(connection, row, "failed", "runtime_rejected_before_acceptance")
            return True

    def cancel(self, conversation_id: str, context: dict[str, str], *, demand_id: str | None = None) -> bool:
        with self._transaction() as connection:
            self._require_active_conversation(connection, conversation_id, context)
            params: dict[str, object] = {"conversation": conversation_id,
                "owner": context["owner_principal"], "workspace": context["workspace_id"]}
            demand_clause = ""
            if demand_id is not None:
                demand_clause = " AND demand_id=:demand"
                params["demand"] = demand_id
            rows = execute(connection, """UPDATE research_data_continuations SET status='cancelled',
                reason='cancelled_by_user',updated_at=now() WHERE conversation_id=:conversation
                AND owner_principal=:owner AND workspace_id=:workspace""" + demand_clause + """
                AND status IN ('waiting','dispatching') AND dispatch_root_id IS NULL
                RETURNING continuation_id""", params)
            return bool(rows)

    @staticmethod
    def _finish(connection, row, status: str, reason: str):
        return fetch_one(connection, """UPDATE research_data_continuations SET status=:status,
            reason=:reason,updated_at=now() WHERE continuation_id=:id AND status=:previous RETURNING *""", {
            "status": status, "reason": reason, "id": row["continuation_id"], "previous": row["status"],
        }) or row

    def _bound_outcome(self, connection, row):
        terminal = fetch_one(connection, """SELECT status,terminal_sequence FROM agent_runtime_turns
            WHERE root_run_id=:root AND owner_principal=:owner AND workspace_id=:workspace
              AND session_id=:session AND trace_id=:trace AND authority_status='closed'
              AND terminal_sequence IS NOT NULL AND terminal_event_sha256 IS NOT NULL
              AND terminal_unknown_claim_count=0""", {
            "root": row["dispatch_root_id"], "owner": row["owner_principal"], "workspace": row["workspace_id"],
            "session": row["session_id"], "trace": row["trace_id"],
        })
        if terminal is None:
            return row
        outcome = terminal["status"]
        if outcome in {"failed", "interrupted", "cancelled"}:
            return self._finish(connection, row, "cancelled" if outcome == "cancelled" else "failed",
                                "runtime_" + outcome)
        if outcome != "completed":
            return row
        asset_type = row["scope_json"].get("asset_type")
        read = fetch_one(connection, """SELECT 1 AS present FROM agent_acp_tool_ingress_observations
            WHERE root_run_id=:root AND origin='root' AND status='settled'
              AND settlement_json->>'outcome'='settled'
              AND ((:asset_type='index' AND tool_name=:index_tool
                    AND settlement_json->>'index_data_version'=:version)
                   OR (:asset_type='fund' AND tool_name=:fund_tool
                    AND settlement_json->>'fund_data_version'=:version)
                   OR (:asset_type='industry' AND tool_name=:industry_tool
                    AND settlement_json->>'industry_data_version'=:version)
                   OR (:asset_type='macro' AND tool_name=:macro_tool
                    AND settlement_json->>'macro_data_version'=:version)
                   OR (:asset_type NOT IN ('index','fund','industry','macro') AND tool_name IN
                       ('byq_market_daily','byq_market_valuation','byq_market_fundamentals'))) LIMIT 1""",
            {"root": row["dispatch_root_id"], "asset_type": asset_type or "stock",
             "index_tool": _INDEX_HISTORY_TOOL, "fund_tool": _FUND_NAV_TOOL,
             "industry_tool": _INDUSTRY_RESEARCH_TOOL, "macro_tool": MACRO_TOOL, "version": row.get("ready_input_sha256")})
        if read is None:
            return self._finish(connection, row, "failed", "no_verified_market_read")
        answer = fetch_one(connection, """SELECT 1 AS present FROM product_conversation_messages m
            WHERE m.conversation_id=:conversation AND m.owner_principal=:owner AND m.workspace_id=:workspace
              AND m.role='assistant' AND m.workflow_sequence<:terminal
              AND m.workflow_sequence>(SELECT min(a.sequence) FROM agent_runtime_receipts a
                WHERE a.owner_principal=:owner AND a.workspace_id=:workspace AND a.session_id=:session
                  AND a.trace_id=:trace AND a.receipt_json->>'root_run_id'=:root)
            LIMIT 1""", {
            "conversation": row["conversation_id"], "owner": row["owner_principal"], "workspace": row["workspace_id"],
            "session": row["session_id"], "trace": row["trace_id"], "root": row["dispatch_root_id"],
            "terminal": terminal["terminal_sequence"],
        })
        return self._finish(connection, row, "succeeded", "verified_answer_persisted") if answer else row

    def status_for_demand(self, demand_id: str, context: dict[str, str]) -> dict[str, object] | None:
        owner, workspace, session, trace = self._context_values(context)
        params = {"demand": demand_id, "owner": owner, "workspace": workspace, "session": session, "trace": trace}
        with self._transaction() as connection:
            identity = fetch_one(connection, """SELECT conversation_id FROM research_data_continuations
                WHERE demand_id=:demand AND owner_principal=:owner AND workspace_id=:workspace
                  AND session_id=:session AND trace_id=:trace LIMIT 1""", params)
            if identity is None:
                return None
            self._require_active_conversation(connection, identity["conversation_id"], context)
            row = fetch_one(connection, """SELECT r.*,d.status AS demand_status FROM research_data_continuations r
                JOIN data_demands d ON d.demand_id=r.demand_id
                WHERE r.demand_id=:demand AND r.owner_principal=:owner AND r.workspace_id=:workspace
                  AND r.session_id=:session AND r.trace_id=:trace
                ORDER BY r.source_message_sequence DESC LIMIT 1 FOR UPDATE OF r""", params)
            if row is None:
                return None
            if row["status"] in {"waiting", "dispatching"}:
                if self._newer_user_message(connection, row):
                    row = self._finish(connection, row, "cancelled", "superseded_by_new_user_message")
                elif not self._auto_continue_enabled(connection, owner):
                    row = self._finish(connection, row, "cancelled", "auto_continue_disabled")
                elif row["status"] == "waiting" and row["demand_status"] in {"failed", "partial", "cancelled"}:
                    row = self._finish(connection, row, "failed", "data_preparation_not_ready")
            if row["status"] == "bound":
                row = self._bound_outcome(connection, row)
            if row["status"] == "waiting" and row.get("demand_status") == "ready":
                unresolved = fetch_one(connection, """SELECT 1 FROM agent_runtime_turns t
                    JOIN agent_acp_tool_ingress_observations i ON i.root_run_id=t.root_run_id
                    WHERE t.root_run_id=:root AND t.authority_boot_id=:boot
                      AND t.status='active' AND t.authority_status='active' AND i.status='unknown'
                    LIMIT 1""", {"root": row["source_root_id"], "boot": row["source_boot_id"]})
                if unresolved:
                    return {"status": "waiting", "wait_reason": "tool_outcome_unknown"}
            return {"status": row["status"]}
