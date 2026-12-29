"""本地样本的复核优先级。模拟访问、篇幅和静态观察均保留为推断。"""
from __future__ import annotations

_RETRIEVAL_CLASSES = ("live-retrieval", "search-index")
# 篇幅阈值只提示人工检查。
_THIN_WORDS = 50
_THIN_WORDS_WITH_NO_HEADINGS = 150
_CONSISTENCY_BLOCKER_KINDS = {"author_mismatch_template"}

_P0_WHITELIST = {
    "fetch_failed",
    "author_mismatch_template",
    "robots_disallow_all",
}

# 每条规则的排除边界（原则 5：评审时逐条核对「什么时候不该触发」）。

# key 为 blocker key，value 为该规则明确排除、不升 P0 的情形。
RULE_EXCLUSIONS = {
    "fetch_failed": ["DNS/网络瞬时抖动由上层重试吸收；这里只认最终抓取结果"],
    "challenge_page": ["间歇性挑战（偶发拦一次）不算——evidence 标注 inferred，报告端软化措辞"],
    "no_ssr": ["has_ssr_content 字段缺失（未探测）不算"],
    "retrieval_bots_blocked": ["训练类爬虫被拦不算（不切断检索通路）"],
    "robots_disallow_all": ["robots.txt 不存在（404）或无法解析不算——无法确认配置意图"],
    "thin_content": ["有实质正文但可引用性低不算（内容质量，High）",
                     "no_ssr 命中时抑制（同根因）"],
    "no_heading_structure": ["词数 ≥150 不算；no_ssr 命中时抑制"],
    "consistency:*": ["非白名单 kind 一律 High，不升 P0（原则 1）"],
    "homepage_zero_jsonld": ["不以标记缺失判阻断"],
    "no_machine_readable_date": ["日期按内容类型复核"],


}


def _ok(d) -> bool:
    return isinstance(d, dict) and not d.get("error")


def _fetch_ok(fetch: dict) -> bool:
    return _ok(fetch) and isinstance(fetch.get("status_code"), int) \
        and 200 <= fetch["status_code"] < 400


def _flat_issues(issues: dict) -> list:
    """issues 是 {analyzer_name: [issue, ...]}，拍平成列表。"""
    out = []
    if isinstance(issues, dict):
        for lst in issues.values():
            if isinstance(lst, list):
                out.extend(i for i in lst if isinstance(i, dict))
    return out


def _blocker(key: str, class_key: str, class_name: str, title: str,
             evidence: str, confidence: str) -> dict:
    """confidence: deterministic（直检命中即判）| inferred（推断，报告端软化措辞）。"""
    assert confidence in ("deterministic", "inferred")
    return {"key": key, "class_key": class_key, "class_name": class_name,
            "title": title, "evidence": evidence, "confidence": confidence}


def compute_p0_blockers(*, fetch: dict, bots: dict, schema: dict,
                        issues: dict, articles: dict, robots: dict = None) -> list:
    """从实测数据计算 P0 阻塞清单。输入缺失/报错时对应类别跳过（不误判）。

    抓取失败或静态正文不足时不重复推断篇幅问题。
    """
    blockers = []

    # ── ① 样本访问待核 ─────────────────────────────────────
    fetch_failed = False
    if isinstance(fetch, dict) and fetch.get("error"):
        fetch_failed = True
        blockers.append(_blocker(
            "fetch_failed", "access", "样本访问待核",
            "首页抓取失败",
            f"fetch 返回错误：{fetch.get('error')}",
            "deterministic"))
    elif isinstance(fetch, dict) and fetch.get("status_code") is None \
            and fetch.get("errors"):
        # 历史数据形状：fetch_page 早期只把异常写进 errors 列表、不写顶层
        # error。若不识别，报告会显示「可进行 GEO 优化」+ 30 分堪忧（2026-11 修）。
        fetch_failed = True
        blockers.append(_blocker(
            "fetch_failed", "access", "样本访问待核",
            "首页抓取失败",
            f"fetch 未取得响应：{fetch.get('errors')[-1]}",
            "deterministic"))
    elif isinstance(fetch, dict) and isinstance(fetch.get("status_code"), int) \
            and fetch["status_code"] >= 400:
        fetch_failed = True
        blockers.append(_blocker(
            "fetch_failed", "access", "样本访问待核",
            f"首页返回 HTTP {fetch['status_code']}",
            f"首页 {fetch.get('url') or ''} 状态码 {fetch['status_code']}",
            "deterministic"))

    challenge = _ok(fetch) and fetch.get("challenge_detected")
    if challenge:
        blockers.append(_blocker(
            "challenge_page", "access", "样本访问待核",
            "首页返回人机验证/挑战页",
            "challenge_detected=true，正文被验证页替代"
            "（单次探测结果，可能为间歇性挑战，建议复测确认）",
            "inferred"))

    no_ssr = _ok(fetch) and fetch.get("has_ssr_content") is False
    if no_ssr:
        wc = fetch.get("word_count") or 0
        blockers.append(_blocker(
            "no_ssr", "access", "样本访问待核",
            "首页需复核脚本渲染",
            f"静态正文线索有限（word_count={wc}），"
            "静态样本不足以确定渲染结果，需另核渲染和抓取证据",
            "inferred"))

    # ── ① 样本访问待核：声明层（robots.txt）+ 实测层（UA 重放）────────
    # 仅按检索类规则列本地优先复核项。
    robots_disallow_all = False
    robots_blocked_names = []
    if _ok(robots) and robots.get("exists"):
        from .crawlers import AI_CRAWLERS
        classes = {name.casefold(): item["class"] for name, item in AI_CRAWLERS.items()}
        for bot, status in (robots.get("ai_crawler_status") or {}).items():
            if (status in ("BLOCKED", "BLOCKED_BY_WILDCARD") and
                    classes.get(bot.casefold()) in ("live-retrieval","search-index","traditional-search")):
                robots_blocked_names.append(bot)
        if robots_blocked_names:
            robots_disallow_all = True

    # 实测层：UA 重放真的被拦
    blocked_retrieval = []
    if _ok(bots):
        blocked_retrieval = [p.get("bot") for p in bots.get("probes") or []
                             if isinstance(p, dict) and p.get("blocked")
                             and p.get("class") in _RETRIEVAL_CLASSES and p.get("bot")]

    if robots_disallow_all:
        blockers.append(_blocker(
            "robots_disallow_all", "access", "robots.txt 声明限制",
            "robots.txt 限制部分搜索或检索爬虫的全部路径",
            "涉及 " + "、".join(robots_blocked_names) + "。" +
            ("本批模拟检索 UA 受限：" + "、".join(blocked_retrieval) if blocked_retrieval else
             "本批模拟 UA 未见阻断" if _ok(bots) and bots.get("probes") else "模拟访问未测") +
            "。平台实际访问需核对站方日志。",
            "deterministic"))
    elif blocked_retrieval:
        blockers.append(_blocker(
            "retrieval_bots_blocked", "access", "样本访问待核",
            f"模拟检索 UA 受限（{len(blocked_retrieval)} 个）",
            "被拦：" + "、".join(blocked_retrieval),
            "inferred"))

    # fetch 失败时 ②④⑤ 均无从谈起——短路，只报抓取类（原则 2）
    if not fetch_failed:

        # ── ② 抓到了但读不出内容（no_ssr 命中时抑制：避免重复检查）──
        if (_fetch_ok(fetch) and not no_ssr and type(fetch.get("word_count")) is int
                and fetch["word_count"] >= 0):
            wc = fetch["word_count"]
            has_headings = bool(fetch.get("heading_structure")) or bool(fetch.get("h1_tags"))
            if wc < _THIN_WORDS:
                blockers.append(_blocker(
                    "thin_content", "readability", "正文深度待核",
                    "首页正文极薄",
                    f"首页 word_count={wc}（阈值 <{_THIN_WORDS}），需人工确认短文是否已解决读者问题",
                    "inferred"))
            elif (wc < _THIN_WORDS_WITH_NO_HEADINGS and not has_headings
                  and isinstance(fetch.get("heading_structure"), list)
                  and isinstance(fetch.get("h1_tags"), list)):
                blockers.append(_blocker(
                    "no_heading_structure", "readability", "正文深度待核",
                    "首页正文薄且无任何标题层级",
                    f"首页 word_count={wc}（阈值 <{_THIN_WORDS_WITH_NO_HEADINGS}）、"
                    "heading_structure 与 h1 均为空",
                    "inferred"))

        # ── ③ 待核实体冲突（consistency 白名单 Critical）────────
        for it in _flat_issues(issues):
            if it.get("category") == "consistency" \
                    and it.get("severity") == "Critical" \
                    and it.get("kind") in _CONSISTENCY_BLOCKER_KINDS:
                blockers.append(_blocker(
                    f"consistency:{it.get('kind')}", "trust", "待核实体冲突",
                    it.get("title") or "身份数据自相矛盾",
                    str((it.get("evidence") or {}))[:300],
                    "deterministic"))


    # 按 key 去重（同 key 可能被直检与 issue 双路命中）
    seen, out = set(), []
    for b in blockers:
        if b["key"] not in seen:
            seen.add(b["key"])
            out.append(b)
    return out


def p0_blocking_note(blockers: list) -> str:
    """报告/清单共用的前置判定文案。blockers=None 表示无数据（走旧兜底）。

    只有确定性（deterministic）阻塞才进入「不可直接优化」文案；
    推断类（inferred）降级为「疑似」提示，不阻断、不定 P0（原则 3/4：
    推断需多信号佐证，拿不准的一律降级）。inferred 项单独列出供人工复核。
    """
    if not blockers:
        return "本次样本未发现明确的优先阻塞项。"

    confirmed = [b for b in blockers if b.get("confidence") != "inferred"]
    suspected = [b for b in blockers if b.get("confidence") == "inferred"]

    if confirmed:
        titles = "；".join(b["title"] for b in confirmed[:3])
        more = f" 等 {len(confirmed)} 项" if len(confirmed) > 3 else ""
        note = (f"本次样本有 {len(confirmed)} 项 P0 级阻塞需前置修复："
                f"{titles}{more}；请核对范围后按同一条件复测。")
        if suspected:
            s_titles = "；".join(b["title"] for b in suspected[:2])
            note += f" 另有 {len(suspected)} 项疑似阻塞（{s_titles}），建议复测确认。"
        return note

    # 仅有疑似项：不阻断，提示复测
    s_titles = "；".join(b["title"] for b in suspected[:3])
    more = f" 等 {len(suspected)} 项" if len(suspected) > 3 else ""
    return (f"本次有 {len(suspected)} 项疑似阻塞待确认："
            f"{s_titles}{more}——建议复测后再定优先级。")


def cap_severity_p0(severity: str, kind: str, blockers: "list | None" = None) -> str:
    """把 P0 白名单之外的问题从 Critical 降到 High（评分卡口径的唯一出口）。

    背景：agent 的 scores.json 与分析器都可以写 Critical，而报告横幅、
    P0 清单、执行计划前置判定三处口径必须一致——`compute_p0_blockers`
    的规则是唯一裁判。凡是它明确排除、不升 P0 的情形（RULE_EXCLUSIONS），
    即使上游写成 Critical，也不能以「P0 立即修复」出现在行动清单里，
    否则同一份报告会出现「可进行 GEO 优化」横幅 + 红色 P0 清单（
    creativehit.ai 报告即此）。

    「唯一裁判」的落地方式（2026-11 修）：传了 blockers 时，只有**实际
    命中**的确定性 blocker key 才放行 Critical——而不是查白名单常量。
    历史问题：旧实现接受 agent 自报的 kind（`f.get("kind")`）并且用标题
    正则猜 kind，两处都可绕过：
      · 标题含「结构化数据」的产品页 schema 问题被猜成 homepage_zero_jsonld
        → 横幅写「可动工」却出现 P0 卡；
      · agent 自写 kind="no_ssr"（站点 SSR 正常）同样进 P0。
    现在 kind 只用于「映射到 blocker key」，最终裁判是 blockers 集合。

    未传 blockers（旧数据/调用方未算）时退回白名单常量，保持向后兼容。
    """
    if severity != "Critical":
        return severity
    allowed = _P0_WHITELIST
    if blockers is not None:
        allowed = {b.get("key") for b in blockers
                   if isinstance(b, dict) and b.get("confidence") != "inferred"}
    return severity if kind in allowed else "High"

