"""ReportData — 渲染前最后一个结构化对象（精简版）。

报告域 dataclass（TopPriority/PageRecommendation/PriorityAction/RoadmapPhase/
ExecutiveSummary）的唯一定义在 diagnose/models.py，这里只做 import 转发，
保持既有 `from render.model import TopPriority` 的调用不断。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict

from diagnose.models import (  # noqa: F401  (re-export)
    TopPriority, PageRecommendation, PriorityAction, RoadmapPhase, ExecutiveSummary,
)


@dataclass
class Finding:
    title: str
    evidence: str
    impact: str
    fix: str = ""
    confidence: str = "Confirmed"      # Confirmed | Likely | Hypothesis
    severity: str = "Medium"           # Critical | High | Medium | Low
    layer: str = ""                    # domain | template | editorial | page
    code_example: str = ""             # 由对应 priority_action 注入（build.py）
    owner_zh: str = ""                 # 负责人中文（build.py 注入）
    # 来源：agent（scores.json 写的）/ analyzer（服务端分析器补充）。
    # analyzer 项只进附录「服务端补充发现」，不进行动清单与执行清单对齐范围，
    # 否则报告会多出 agent 从未见过、清单里没有的条目（两份产物不同源）。
    source: str = "agent"
    # 对齐 p0_blockers 的机器可读 key（agent 从 site_analyze 返回的 blocker 复制）。
    # 替代脆弱的标题正则映射：agent 自报 kind 命中 blocker 时直接用，
    # 正则只做兜底（历史三次因措辞差异漏配导致 Critical 被误降）。
    kind: str = ""
    # 中文伴生（渲染层填，机器 key 保留英文供 CSS/逻辑）
    severity_zh: str = ""
    confidence_zh: str = ""
    layer_zh: str = ""


@dataclass
class Action:
    action: str
    impact: str = "Med"
    effort: str = "hours"
    owner: str = "developer"
    platforms: str = ""
    impact_zh: str = ""
    effort_zh: str = ""
    owner_zh: str = ""


@dataclass
class ComponentScore:
    key: str
    name: str                          # 中文维度名
    score: int = 0
    weight: float = 0.0
    measured: bool = True
    status_zh: str = ""
    note: str = ""                     # 得分理由（agent 在 scores.json 中提供，≤120 字）


# ── 报告域模型（TopPriority / PageRecommendation / PriorityAction /
#    RoadmapPhase / ExecutiveSummary）已移至 diagnose/models.py 并在顶部 re-export。


# Presentation only. Detection and confidence belong to diagnose.blockers.
_BLOCKER_STEPS = {
    "homepage_zero_jsonld": "在首页加入与可见内容一致的 JSON-LD，再从返回的 HTML 验证类型和主体字段。",
    "robots_disallow_all": "确认哪些目录应公开，核对 robots.txt 的适用分组和路径，再用站方日志验证访问情况。",
    "retrieval_bots_blocked": "按采集时间和路径核对站方访问日志及拦截策略，获准后复测公开页面。",
    "fetch_failed": "核对首页响应状态和服务日志，恢复正常响应后复测。",
    "no_ssr": "在服务端输出主要正文，检查返回的 HTML 能否直接读到正文。",
    "consistency:author_mismatch_template": "核对署名和作者字段的来源，统一模板后抽查受影响页面。",
    "thin_content": "对照页面与原始响应，确认正文是否完整。若页面确实过短，再补充读者需要的内容。",
    "no_heading_structure": "核对原始 HTML 中的正文和标题层级，确认是否缺少主标题和分节标题。",
    "no_machine_readable_date": "逐页核对实际发布日期和更新记录，再检查机器可读的日期字段。",
    "challenge_page": "对照访问日志确认是否返回验证页，获准后复测正文。",
}


@dataclass
class ReportData:
    domain: str
    url: str
    audit_date: str
    geo_score: int = 0
    label: str = ""                    # Excellent..Critical
    label_zh: str = ""
    description: str = ""
    components: list = field(default_factory=list)   # list[ComponentScore]

    # 各章原始数据（直接透传诊断 JSON + scores.json）
    citability: dict = field(default_factory=dict)
    bots: dict = field(default_factory=dict)
    robots: dict = field(default_factory=dict)
    schema: dict = field(default_factory=dict)
    fetch: dict = field(default_factory=dict)
    brand: dict = field(default_factory=dict)
    technical: dict = field(default_factory=dict)
    scores: dict = field(default_factory=dict)       # agent 评分产出

    findings: list = field(default_factory=list)     # list[Finding]
    quick_wins: list = field(default_factory=list)   # list[Action]
    medium_term: list = field(default_factory=list)
    strategic: list = field(default_factory=list)
    impact_estimate: str = ""

    # P0 阻塞判定（diagnose/blockers.py 确定性算出的清单）。
    # 报告横幅的配色与「查看 P0 清单」入口据此判断，而不是数 findings 里的
    # Critical——分析器的形式缺失可以报 Critical，但不等于 P0 阻塞。
    # 旧记录由 build 按可用证据重算。
    p0_blockers: list = field(default_factory=list)

    # ── 客户报告新增字段 ────────────────────────────────────
    executive_summary: ExecutiveSummary = field(default_factory=ExecutiveSummary)
    page_recommendations: list = field(default_factory=list)   # list[PageRecommendation]
    priority_actions: list = field(default_factory=list)       # list[PriorityAction]
    roadmap: list = field(default_factory=list)                # list[RoadmapPhase]
    chart_visibility: dict = field(default_factory=dict)       # 图表显示决策

    chart_data: dict = field(default_factory=dict)
    p0_assessed: bool = False  # 首页检查记录完整，与是否命中阻塞分开表示
    p0_coverage_note: str = ""
    score_scope: str = "site"
    score_note: str = ""
    date_state: str = "unmeasured"
    date_evidence: dict = field(default_factory=dict)

    @property
    def site_score(self):
        """Keep geo_score for existing clients, but never grade a single dimension as a site."""
        return self.geo_score if self.score_scope == "site" else None

    @property
    def blocker_review(self):
        """Bind existing P0 actions by finding kind without creating findings or changing priorities."""
        matched = {}
        unlinked = []
        for action in self.priority_actions:
            if action.priority != "P0":
                continue
            i = action.finding_index
            kind = self.findings[i].kind if 0 <= i < len(self.findings) else ""
            if kind:
                matched.setdefault(kind, []).append(action)
            else:
                unlinked.append(action)

        confirmed, pending = [], []
        for row in self.p0_blockers:
            key = row["key"]
            definite = row.get("confidence") == "deterministic"
            actions = matched.pop(key, []) if definite else []
            step = _BLOCKER_STEPS.get(key, "核对所列证据与受影响页面，修正后再次检查。")
            item = dict(row, actions=actions, step=step)
            (confirmed if definite else pending).append(item)
        for actions in matched.values():
            unlinked.extend(actions)
        return {"confirmed": confirmed, "pending": pending, "unlinked": unlinked}

    def to_dict(self):
        return dict(asdict(self), site_score=self.site_score)
