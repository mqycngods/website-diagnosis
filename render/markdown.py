"""Markdown 渲染器 — ReportData → 结构化 Markdown（供 API/平台接入/快速预览）。

与 HTML 报告分工：HTML 是客户交付物（图表+排版），
Markdown 是数据摘要（分数 + findings + 行动清单），不做视觉设计。
"""
from __future__ import annotations

from pathlib import Path


def access_markdown(audit):
    """Use the same entry observations as HTML. Never quote the response body."""
    from diagnose.access import LABELS, NOTICE_REASONS
    lines = ["# 访问与正文可读性", "", audit["summary"] + "。未评分。", ""]
    entries = [o for o in audit["observations"] if not o.get("simulated")
               and o.get("is_target", o.get("url") == audit["url"])]
    for item in entries:
        code = item.get("status")
        status = code if type(code) is int and 100 <= code <= 599 else "未测"
        label = LABELS.get(item.get("state"), "待核")
        reasons = [f for f in item.get("features") or [] if f in
                   (*NOTICE_REASONS.values(),
                    "登录限制", "挑战脚本标记", "透明验证表单与可见操作提示", "Location 指向验证路径")]
        for name in ("sg-captcha", "cf-mitigated"):
            if (item.get("headers") or {}).get(name) == "challenge":
                reasons.append(name + " 标记为 challenge")
        if not reasons and item.get("features") and item.get("state") in ("suspected", "challenge"):
            reasons.append("响应含验证提示")
        lines.append(" · ".join([f"- 入口 HTTP {status}", label, *reasons]))
    if not entries:
        lines.append("- 入口 HTTP 未测")
    return "\n".join(lines) + "\n"


def render_markdown(report, output_path=None) -> str:
    lines = []
    a = lines.append

    a(f"# {report.domain} GEO 诊断报告")
    a("")
    a(f"- 诊断对象：{report.url}")
    a(f"- 诊断日期：{report.audit_date}")
    if report.site_score is not None:
        a(f"- GEO 总分：**{report.geo_score}**（{report.label_zh or report.label}）")
    if report.description:
        a(f"- 核心判断：{report.description}")
    # P0 前置修改判定：与 HTML 报告的「核心判断 / 行动清单」两处提示保持一致。
    p0_note = getattr(report.executive_summary, "p0_blocking_note", "") if report.executive_summary else ""
    if p0_note:
        a(f"- P0 前置修改判定：{p0_note}")
    a("")

    a("## 维度评分")
    a("")
    a("| 维度 | 得分 | 权重 | 说明 |")
    a("|---|---|---|---|")
    for c in report.components:
        note = (c.note or "").replace("|", "\\|")
        a(f"| {c.name} | {c.score if c.measured else '未测量'} | {c.weight:.0%} | {note} |")
    a("")

    tech = report.technical
    if tech.get("headers_measured") is not None:
        a("## 技术记录")
        a("")
        a("- " + ("HTTPS 已启用" if tech.get("https") is True else
                  "未启用 HTTPS" if tech.get("https") is False else "HTTPS 未测"))
        if tech["headers_measured"]:
            a(f"- 安全响应头已测 {tech['headers_measured']}/{tech['headers_total']} 项")
        else:
            a("- 安全响应头未测")
        for row in tech["security_matrix"]:
            a(f"  - {row['header']} {'已配置' if row['present'] else '缺失'}")
        if tech.get("headers_pending"):
            a("- 待核响应头 " + "、".join(tech["headers_pending"]) + "。记录冲突或值格式异常。")
        for key, path in (("llms_txt", "/llms.txt"), ("llms_full_txt", "/llms-full.txt")):
            value = tech["llms"][key]
            state = "已发布" if value is True else "缺失" if value is False else "未测量"
            a(f"- {path} {state}")
    dates = report.date_evidence
    if dates.get("homepage_state") == "unmeasured":
        a("- 首页内容日期未测")
    elif dates.get("homepage_state") == "absent":
        a("- 首页未检测到机器可读日期")
    if report.date_state == "dated":
        fr = dates["selected"]
        number = f" {fr['sample']}" if fr.get("sample") else ""
        where = f"抽样页{number} " + fr["sampled_from"] if fr.get("sampled_from") else "首页"
        a(f"- {where} 记录日期 {fr['best_date']}，来源为 {fr.get('source') or '未记录'}")
        if fr.get("age_pending"):
            recorded = fr.get("recorded_age_days")
            note = f"原档记录 {recorded} 天，" if recorded is not None and recorded >= 0 else ""
            a(f"- {note}天数待核，暂不分级。")
        elif fr["age_days"] < 0:
            a("- 日期晚于检查时间，请复核。")
    elif report.date_state == "absent":
        for sample in dates["samples"]:
            if sample["state"] == "absent":
                number = f" {sample['sample']} " if sample.get("sample") else ""
                a(f"- 抽样页{number}未检测到机器可读日期。页面为 {sample['url']}")
    a("")

    if report.findings:
        a("## 发现（Findings）")
        a("")
        for i, f in enumerate(report.findings, 1):
            sev = f.severity_zh or f.severity
            a(f"### {i}. {f.title}")
            a("")
            a(f"- 严重度：{sev}｜置信度：{f.confidence_zh or f.confidence}｜层级：{f.layer_zh or f.layer or '—'}")
            if f.evidence:
                a(f"- 证据：{f.evidence}")
            if f.impact:
                a(f"- 影响：{f.impact}")
            if f.fix:
                a(f"- 修复：{f.fix}")
            a("")

    review = report.blocker_review
    for label, entries in (("P0 · 确定阻塞", review["confirmed"]), ("疑似阻塞 · 待复核", review["pending"])):
        if entries:
            a(f"## {label}")
            a("")
        for item in entries:
            a(f"### {item['title']}")
            a(f"- 证据　{item['evidence']}")
            if item["actions"]:
                for action in item["actions"]:
                    step = action.action if action.action and action.action != action.title else item["step"]
                    a(f"- 修复　{step}（见发现 {action.finding_index + 1}）")
            else:
                verb = "修复" if item["confidence"] == "deterministic" else "复核"
                a(f"- {verb}　{item['step']}")
            a("")

    actions = review["unlinked"] + [pa for pa in report.priority_actions if pa.priority != "P0"]
    if actions:
        a("## 优先级行动")
        a("")
        for pa in actions:
            title = pa.title or (pa.action or "")[:40]
            a(f"- [ ] **{pa.priority}** {title}"
              f"（影响：{pa.impact_zh or pa.impact}｜工作量：{pa.effort_zh or pa.effort}｜负责：{pa.owner_zh or pa.owner}）")
        a("")

    if report.roadmap:
        a("## Roadmap")
        a("")
        for ph in report.roadmap:
            a(f"### {ph.phase} — {ph.title}")
            a("")
            for act in ph.actions:
                # actions 是 (finding_index, 短描述) 二元组
                text = act[1] if isinstance(act, (list, tuple)) and len(act) == 2 else str(act)
                a(f"- {text}")
            a("")

    md = "\n".join(lines)
    if output_path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
    return md
