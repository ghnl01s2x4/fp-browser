"""Industry-grade Xiaohongshu (小红书) & Social-Commerce Growth, Compliance, Card Studio, Funnel & Inbound Engine.

Safety & Platform Compliance Invariants:
1. Outbound text (titles, bodies, tags, comment replies) MUST pass the Three-Tier Compliance Engine.
2. Creator Center staging strictly enforces `hard_stop_at_draft=True` — NEVER clicks any live Publish control.
3. Comment replies are ALWAYS human-reviewed drafts (`auto_send=False`), with per-nickname daily dedupe,
   variant rotation, daily profile cap, and automatic `hold_human` on dispute/after-sales keywords.
4. Browser operations immediately stop without bypass on any CAPTCHA, Turnstile, or login gate.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import unicodedata
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from PIL import Image, ImageDraw, ImageFont

from . import ai_agent as ai
from .config import get_data_dir
from .profiles import SAFE_ID_RE
from .storage_sqlite import SQLiteStorage

DRAFT_LABELS = frozenset({"暂存离开", "存草稿", "保存草稿", "存为草稿"})
FORBIDDEN_PUBLISH_LABELS = frozenset({"发布", "立即发布", "定时发布", "确认发布", "Publish"})

_URL_STRIP_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
_SEP = r"[\s\u200b-\u200f\ufeff._·\-/*|]*"

# Benign tech / product allowlist that must NOT trigger short-token diversion false positives
_BENIGN_ALLOW_RE = re.compile(
    r"(?:qq音乐|qq浏览器|qq邮箱|qq飞车|qq炫舞|qq空间|avx512|avx2|avx|vxlan|vxworks|0x[0-9a-f]+)",
    re.I,
)

# Tier 1: Traffic diversion (station-off contact solicitation — one-vote veto)
_DIVERSION_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("微信导流", re.compile(rf"(?:微{_SEP}信|薇{_SEP}信|威{_SEP}信|绿{_SEP}泡{_SEP}泡|地球号)", re.I), "改用站内合规承接：「翻我主页置顶笔记」或「评论区聊细节」"),
    ("字母VX导流", re.compile(rf"(?:加{_SEP}[vV薇微威]|(?<![A-Za-z0-9])\+[\s._-]*[vV](?![A-Za-z0-9])|(?<![A-Za-z0-9])(?:weixin|wx号)(?![A-Za-z0-9])|(?<![A-Za-z0-9])v[\s._·\-/]+x(?![A-Za-z0-9])|(?<![A-Za-z0-9])vx(?![A-Za-z0-9]))", re.I), "移除微信号/VX暗示，改用「私信细说」或「看主页合集」"),
    ("QQ/群导流", re.compile(rf"(?:扣{_SEP}扣|加{_SEP}群|粉丝群|二维码|(?<![A-Za-z0-9])qq(?![A-Za-z0-9]))", re.I), "移除群聊/二维码引导，改为站内专栏或系列笔记承接"),
    ("站外交易导流", re.compile(rf"(?:私聊转账|直接转账|看主页联系|主页有联系方式|留个联系方式)", re.I), "禁止站外转账与留资暗示，仅在站内提供正规公开信息"),
)

# Tier 2: Ad-law & platform absolutist/exaggerated claims (distinguishing factual "第一次/第一步/最高支持")
_ABSOLUTIST_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("极限价格承诺", re.compile(r"(?:最便宜|全网最低|全网最便宜|史无前例低价|地板价)", re.I), "改为客观相对表述：「性价比不错」「同价位里配置很稳」"),
    ("绝对化排位词", re.compile(r"(?:全网第一|行业第一|销量第一|第一品牌|国家级|世界级|顶级|顶流|全网最强|最强王者|绝对第一)", re.I), "避免广告法极限排位词，改为具体实测数据或个人体验"),
    ("包过与零风险承诺", re.compile(r"(?:稳赚不赔|稳赚|包过|包成功|百分百有效|100%有效|百分百|绝对有效|零风险|永久有效|根治|特效药?)", re.I), "改为可验证的边界表述：「我实测下来挺稳」「个人经验供参考」"),
    ("秒杀夸大词", re.compile(r"(?:秒杀全网|吊打一切|闭眼无脑入)", re.I), "改为具体对比维度：「在续航和手感上提升明显」"),
)

# Tier 3: After-sales / dispute / legal complaint triggers -> freeze automation & hand off to human
_DISPUTE_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("售后退款纠纷", re.compile(r"(?:退款|退钱|不退|售后赔偿|索赔)", re.I), "命中交易售后敏感词，已暂停自动回复并转人工客服处理"),
    ("欺诈投诉指控", re.compile(r"(?:被骗|骗子|诈骗|假货|三无|投诉|举报|12315|起诉|维权)", re.I), "命中投诉或争议指控，机器不介入，必须由人工核实跟进"),
    ("负面情绪冲突", re.compile(r"(?:垃圾|坑人|太坑了|过敏烂脸|滚)", re.I), "命中负面情绪反馈，转人工真诚沟通核实"),
)

_FIRST_PERSON_RE = re.compile(r"(?:^|[，。！？!?,.!?\s])(?:我|本人|自己|我们|家里|我妈|我爸|急用|刚需)")
_THIRD_PARTY_WORDS = ("我朋友", "朋友问", "帮朋友", "我亲戚", "同事问", "别人说", "网友")
_QUESTION_RE = re.compile(r"[？?]|(?:吗|么|呢|如何|怎样|怎么|请问|求问|求教)")
_STRONG_NEED_WORDS = ("怎么买", "求链接", "多少钱", "价格", "报价", "怎么选", "求型号", "求推荐", "同款", "怎么弄", "求教程")

_INBOUND_RULES: tuple[dict[str, Any], ...] = (
    {
        "intent": "price",
        "match": ("多少钱", "价格", "费用", "怎么收费", "多少米", "报价", "预算", "贵吗"),
        "replies": (
            "不同规格和配置差挺多的，我把实测对比整理在主页置顶笔记里了，你可以按需求对一下～",
            "具体要看你选的版本和使用场景，主页最新那篇清单有详细拆解，先去翻翻避避坑～",
            "我把几种常见方案的优缺点都列在主页合集里啦，看完有拿不准的细节随时评论区喊我～",
        ),
    },
    {
        "intent": "reliability",
        "match": ("靠谱吗", "稳吗", "安全吗", "会不会封", "掉坑", "风险", "值吗", "避坑", "翻车", "好用吗"),
        "replies": (
            "确实容易踩坑，核心是先核对适用条件。我把实测踩过的雷点整理在主页避坑笔记里了，建议先看一眼～",
            "我自己实测下来只要避开那几个常见误区就挺稳，完整核对清单在主页那篇实测里～",
            "别急着盲目上手，主页那篇把优缺点和适用人群都如实写清楚了，对照完再决定更稳妥～",
        ),
    },
    {
        "intent": "howto",
        "match": ("怎么弄", "怎么操作", "求教程", "求带", "不会弄", "求链接", "同款", "型号", "求分享", "步骤", "提示词", "哪里买", "在哪"),
        "replies": (
            "评论区字数说不透，我把完整复现步骤和可直接复制的清单放在主页那篇图文里啦，照着做就行～",
            "关键就三步，我已经做成清晰的信息卡放在主页笔记里了，卡在哪一步随时回来问我～",
            "型号和实操细节都整理在主页置顶那篇里啦，翻一下就能看到完整步骤～",
        ),
    },
    {
        "intent": "thanks",
        "match": ("谢谢", "感谢", "有用", "成功", "可以了", "干货", "收藏了", "学到了"),
        "replies": (
            "有用就好～实操中遇到新问题随时来评论区交流！",
            "感谢认可！后续还会继续更新这个实测系列，欢迎常来逛逛～",
            "能帮上忙太好啦，有想看的新测评方向也可以在评论区点题～",
        ),
    },
)

_XHS_SCHEMA = """
CREATE TABLE IF NOT EXISTS xhs_viral_notes (
    id TEXT PRIMARY KEY,
    keyword TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '小红书',
    source_url TEXT NOT NULL DEFAULT '',
    note_url TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    content_snippet TEXT NOT NULL DEFAULT '',
    likes INTEGER NOT NULL DEFAULT 0,
    collects INTEGER NOT NULL DEFAULT 0,
    comments INTEGER NOT NULL DEFAULT 0,
    viral_score INTEGER NOT NULL DEFAULT 0,
    save_like_ratio REAL NOT NULL DEFAULT 0.0,
    hook_type TEXT NOT NULL DEFAULT '',
    cover_style TEXT NOT NULL DEFAULT '',
    structure_summary TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    reusable_takeaway TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_xhs_viral_score ON xhs_viral_notes(viral_score DESC, updated_at DESC);

CREATE TABLE IF NOT EXISTS xhs_funnel_snapshots (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL DEFAULT '',
    note_title TEXT NOT NULL,
    window_label TEXT NOT NULL DEFAULT '24h',
    impressions INTEGER NOT NULL DEFAULT 0,
    ctr_pct REAL NOT NULL DEFAULT 0.0,
    views INTEGER NOT NULL DEFAULT 0,
    likes INTEGER NOT NULL DEFAULT 0,
    collects INTEGER NOT NULL DEFAULT 0,
    comments INTEGER NOT NULL DEFAULT 0,
    profile_visits INTEGER NOT NULL DEFAULT 0,
    new_followers INTEGER NOT NULL DEFAULT 0,
    bottleneck TEXT NOT NULL,
    single_variable_to_change TEXT NOT NULL,
    action_advice TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_xhs_funnel_created ON xhs_funnel_snapshots(created_at DESC);

CREATE TABLE IF NOT EXISTS xhs_drafts (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL,
    title TEXT NOT NULL,
    title_variants_json TEXT NOT NULL DEFAULT '[]',
    body TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    slides_json TEXT NOT NULL DEFAULT '[]',
    cover_accent TEXT NOT NULL DEFAULT '#0F766E',
    compliance_json TEXT NOT NULL DEFAULT '{}',
    card_files_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_xhs_drafts_updated ON xhs_drafts(updated_at DESC);

CREATE TABLE IF NOT EXISTS xhs_reply_logs (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL DEFAULT '',
    day_key TEXT NOT NULL,
    nickname TEXT NOT NULL,
    comment_text TEXT NOT NULL,
    intent TEXT NOT NULL,
    strength TEXT NOT NULL,
    subject TEXT NOT NULL,
    action TEXT NOT NULL,
    reply_draft TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_xhs_reply_day ON xhs_reply_logs(day_key, profile_id);

CREATE TABLE IF NOT EXISTS xhs_warmup_plans (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL,
    playbook_id TEXT NOT NULL DEFAULT 'xhs_7d',
    niche_keywords_json TEXT NOT NULL DEFAULT '[]',
    current_day INTEGER NOT NULL DEFAULT 1,
    total_days INTEGER NOT NULL DEFAULT 7,
    cold_start_days INTEGER NOT NULL DEFAULT 3,
    trust_score INTEGER NOT NULL DEFAULT 25,
    slices_completed INTEGER NOT NULL DEFAULT 0,
    last_slice_day TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    last_summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_xhs_warmup_profile ON xhs_warmup_plans(profile_id, updated_at DESC)
"""

WARMUP_PLAYBOOKS: dict[str, dict[str, Any]] = {
    "xhs_7d": {
        "id": "xhs_7d",
        "name": "小红书 7 天破冷启动养号剧本",
        "platform": "小红书",
        "total_days": 7,
        "cold_start_days": 3,
        "initial_trust": 25,
        "daily_trust_gain": 11,
        "search_url": "https://www.xiaohongshu.com/search_result?keyword={kw}",
        "fallback_url": "https://www.xiaohongshu.com/explore",
        "stages": [
            {"days": "第 1-3 天 (冷启动静默期)", "guide": "仅搜索垂类关键词并完读停留，严禁发帖、严禁高频点赞与任何导流签名"},
            {"days": "第 4-5 天 (兴趣标签定型期)", "guide": "保持同赛道深度完读，单次时间片仅允许低频真实收藏/点赞，建立垂直人群标签"},
            {"days": "第 6-7 天 (首篇草稿解锁期)", "guide": "冷启动保护解除，可进入创作服务平台投递首篇 3:4 原创清单信息卡草稿"},
        ],
    },
    "xhs_14d": {
        "id": "xhs_14d",
        "name": "小红书 14 天高权种草主号剧本",
        "platform": "小红书",
        "total_days": 14,
        "cold_start_days": 4,
        "initial_trust": 20,
        "daily_trust_gain": 6,
        "search_url": "https://www.xiaohongshu.com/search_result?keyword={kw}",
        "fallback_url": "https://www.xiaohongshu.com/explore",
        "stages": [
            {"days": "第 1-4 天 (冷启动培育期)", "guide": "固定独立住宅 IP 每日短时完读垂类热帖，零发布零外链"},
            {"days": "第 5-9 天 (垂类权重积累期)", "guide": "围绕 3-5 个核心痛点词深度浏览评论区，打牢账号领域权重"},
            {"days": "第 10-14 天 (稳定系列化输出期)", "guide": "信任分达标，按固定栏目节奏投递原创图文草稿并复盘五步漏斗"},
        ],
    },
    "tiktok_7d": {
        "id": "tiktok_7d",
        "name": "TikTok 7 天 For-You 垂类标签预热",
        "platform": "TikTok",
        "total_days": 7,
        "cold_start_days": 3,
        "initial_trust": 25,
        "daily_trust_gain": 11,
        "search_url": "https://www.tiktok.com/search?q={kw}",
        "fallback_url": "https://www.tiktok.com/explore",
        "stages": [
            {"days": "第 1-3 天 (时区与完播定标)", "guide": "匹配目标区住宅出口与语言，搜索对标词自然滑动浏览"},
            {"days": "第 4-7 天 (垂类互动激活)", "guide": "保持稳定在线时间片，结束后自动休眠释放本机内存"},
        ],
    },
    "ecom_buyer_7d": {
        "id": "ecom_buyer_7d",
        "name": "跨境电商买家/选品号 7 天浏览轨迹预热",
        "platform": "跨境电商",
        "total_days": 7,
        "cold_start_days": 2,
        "initial_trust": 30,
        "daily_trust_gain": 10,
        "search_url": "https://www.amazon.com/s?k={kw}",
        "fallback_url": "https://www.amazon.com/",
        "stages": [
            {"days": "第 1-2 天 (Cookie 预热期)", "guide": "通过固定出口访问目标站点类目页与搜索结果，沉淀自然会话 Cookie"},
            {"days": "第 3-7 天 (商品详情深读期)", "guide": "浏览类目榜单与评价区，构建真实买家浏览历史画像"},
        ],
    },
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_cn_count(raw: Any) -> int:
    """Normalize Chinese/English social metric strings ('1.2万', '3.5w', '10万+', '赞') into integers."""
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    text = unicodedata.normalize("NFKC", str(raw or "")).strip().lower()
    if not text:
        return 0
    text = text.replace(",", "").replace("+", "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*([万w千k]?)", text)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2)
    if unit in ("万", "w"):
        val *= 10000
    elif unit in ("千", "k"):
        val *= 1000
    return max(0, int(round(val)))


def check_xhs_compliance(text: str, *, title: str = "", tags: list[str] | None = None) -> dict[str, Any]:
    """Run Three-Tier Outbound Compliance scan with anti-obfuscation and false-positive protection."""
    joined_tags = " ".join(str(t) for t in (tags or []))
    combined = "\n".join(part for part in (str(title or "").strip(), str(text or "").strip(), joined_tags.strip()) if part)
    normalized = unicodedata.normalize("NFKC", combined)
    # Strip URLs and benign product/tech identifiers before scanning so URLs/AVX2/QQ音乐 don't false-trigger
    scrubbed = _URL_STRIP_RE.sub(" ", normalized)
    scrubbed = _BENIGN_ALLOW_RE.sub(" ", scrubbed)

    violations: list[dict[str, Any]] = []
    suggestions: list[str] = []

    def _scan(tier: str, severity: str, patterns: tuple[tuple[str, re.Pattern[str], str], ...]) -> None:
        for rule_name, rx, advice in patterns:
            for match in rx.finditer(scrubbed):
                span_txt = match.group(0).strip()
                violations.append({
                    "tier": tier,
                    "severity": severity,
                    "rule": rule_name,
                    "matched": span_txt,
                    "suggestion": advice,
                })
                if advice not in suggestions:
                    suggestions.append(advice)
                break

    _scan("traffic_diversion", "high", _DIVERSION_PATTERNS)
    _scan("absolutist_claim", "high", _ABSOLUTIST_PATTERNS)
    _scan("dispute_hold", "hold", _DISPUTE_PATTERNS)

    has_diversion = any(v["tier"] == "traffic_diversion" for v in violations)
    has_absolutist = any(v["tier"] == "absolutist_claim" for v in violations)
    has_dispute = any(v["tier"] == "dispute_hold" for v in violations)

    if has_diversion or has_absolutist:
        status = "blocked"
    elif has_dispute:
        status = "hold_human"
    else:
        status = "pass"

    penalty = sum(45 if v["tier"] == "traffic_diversion" else 30 if v["tier"] == "absolutist_claim" else 25 for v in violations)
    return {
        "clean": status == "pass",
        "status": status,
        "requires_human": has_dispute,
        "score": max(0, 100 - penalty),
        "violations": violations,
        "suggestions": suggestions,
    }


def classify_viral_note_heuristics(
    title: str,
    snippet: str = "",
    *,
    likes: int = 0,
    collects: int = 0,
    comments: int = 0,
    keyword: str = "",
) -> dict[str, Any]:
    """Deterministic 5-dimension viral deconstruction (千瓜/灰豚/新红 style) without copying raw text."""
    full = f"{title} {snippet}".strip()
    if re.search(r"\d+\s*(?:步|个|条|天|分钟|元|块|%)", title):
        hook_type = "数字承诺与清单钩子"
    elif re.search(r"[？?]|为什么|怎么|还在|是不是", title):
        hook_type = "反问痛点直击"
    elif re.search(r"避坑|别再|千万别|翻车|踩雷|后悔|血泪", full):
        hook_type = "避坑警示反差"
    elif re.search(r"手把手|保姆级|全流程|攻略|模板|合集", full):
        hook_type = "保姆级实操承诺"
    else:
        hook_type = "真实结果前后对比"

    if re.search(r"清单|合集|步骤|模板|提示词", full):
        cover_style = "高对比步骤清单卡 (3:4)"
    elif re.search(r"对比|测评|实测|前后", full):
        cover_style = "真实前后对比结果图"
    elif re.search(r"报错|避坑|别|警告|坑", full):
        cover_style = "深色底大字反差警示卡"
    else:
        cover_style = "真实操作界面/实拍首图"

    viral_score = max(0, int(likes)) + max(0, int(collects)) * 2 + max(0, int(comments)) * 3
    ratio = round(max(0, int(collects)) / max(1, int(likes)), 2) if (likes or collects) else 0.0

    structure = (
        "痛点场景切入 → 真实操作/对比证据 → 可直接收藏带走的步骤清单 → 系列下期关注锚点"
        if ratio >= 0.5
        else "高频疑问开场 → 核心结论前置 → 3条避坑或选购要点 → 评论区互动提问引导"
    )
    kw_clean = re.sub(r"[^\w\u4e00-\u9fff]+", "", keyword or "")[:10] or "实测干货"
    tags = [f"#{kw_clean}", "#真实测评", "#避坑指南", "#经验分享"]
    takeaway = (
        f"收藏赞比达 {ratio}（收藏驱动明显），建议复用其「{hook_type}」结构并在尾图放可保存的核对清单。"
        if ratio >= 0.5
        else f"采用「{hook_type} + {cover_style}」吸睛，改编时补充可带走清单以进一步拉升收藏转化。"
    )
    return {
        "viral_score": viral_score,
        "save_like_ratio": ratio,
        "hook_type": hook_type,
        "cover_style": cover_style,
        "structure_summary": structure,
        "tags": tags,
        "reusable_takeaway": takeaway,
    }


def diagnose_note_funnel(payload: dict[str, Any]) -> dict[str, Any]:
    """5-Stage Creator Center Funnel Single-Variable Diagnostic Decision Tree."""
    impressions = max(0, parse_cn_count(payload.get("impressions", 0)))
    views = max(0, parse_cn_count(payload.get("views", 0)))
    likes = max(0, parse_cn_count(payload.get("likes", 0)))
    collects = max(0, parse_cn_count(payload.get("collects", 0)))
    comments = max(0, parse_cn_count(payload.get("comments", 0)))
    profile_visits = max(0, parse_cn_count(payload.get("profile_visits", 0)))
    new_followers = max(0, parse_cn_count(payload.get("new_followers", 0)))

    raw_ctr = payload.get("ctr_pct")
    if raw_ctr not in (None, ""):
        try:
            ctr_pct = round(max(0.0, min(100.0, float(str(raw_ctr).replace("%", "").strip()))), 2)
        except ValueError:
            ctr_pct = round((views / impressions) * 100.0, 2) if impressions > 0 else 0.0
    else:
        ctr_pct = round((views / impressions) * 100.0, 2) if impressions > 0 else 0.0

    engagement = likes + collects + comments
    if impressions == 0 and views == 0:
        bottleneck = "indexing_pending"
        variable = "收录与可见性核验（勿秒删重发）"
        advice = "当前无曝光与阅读记录：先回访个人主页与详情页确认审核收录状态，发布满 1 小时前切勿删改重发。"
    elif impressions > 0 and ((0 < ctr_pct < 6.0) or (ctr_pct == 0.0 and impressions >= 150 and views < impressions * 0.06)):
        bottleneck = "low_cover_ctr"
        variable = "封面视觉与首行标题钩子"
        advice = f"已有 {impressions} 曝光但点击率偏低 ({ctr_pct}%)：下一篇只改封面与标题（深色大字强反差 + 具体痛点悬念），保持正文题材不变。"
    elif views > 0 and engagement == 0:
        bottleneck = "weak_first_screen"
        variable = "前 2 秒 / 首屏信息密度"
        advice = f"已有 {views} 次观看但零互动：下一篇只改首屏承接，删掉开场铺垫，第一张图直接放实测结果或报错对比。"
    elif engagement > 0 and collects < max(1, int(likes * 0.4)) and profile_visits <= max(2, int(views * 0.01)):
        bottleneck = "low_save_value"
        variable = "内容可带走物（清单/模板）"
        advice = "有点赞但收藏与进主页偏弱：下一篇只升级结尾获得感，附上可直接复制的参数表、提示词或 3 步避坑卡。"
    elif profile_visits >= 5 and new_followers == 0:
        bottleneck = "missing_follow_reason"
        variable = "关注理由与系列连续感"
        advice = f"已有 {profile_visits} 人进主页但未转化关注：下一篇只补齐系列角标（第 N 期）与下期具体实测预告，建立明确关注预期。"
    else:
        bottleneck = "healthy_compound"
        variable = "延续同结构验证（同框架连用≤2次）"
        advice = "五步漏斗转化健康！及时通过「评论智能值守」承接高意向提问，并将高频追问沉淀为下一期选题。"

    return {
        "impressions": impressions,
        "ctr_pct": ctr_pct,
        "views": views,
        "likes": likes,
        "collects": collects,
        "comments": comments,
        "profile_visits": profile_visits,
        "new_followers": new_followers,
        "bottleneck": bottleneck,
        "single_variable_to_change": variable,
        "action_advice": advice,
    }


def _find_cjk_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        *(
            [
                r"C:\Windows\Fonts\msyhbd.ttc",
                r"C:\Windows\Fonts\simhei.ttf",
                "/System/Library/Fonts/PingFang.ttc",
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            ]
            if bold
            else []
        ),
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\Deng.ttf",
        r"C:\Windows\Fonts\simhei.ttf",
        "/System/Library/Fonts/PingFang.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _wrap_cjk_lines(text: str, max_chars: int) -> list[str]:
    lines: list[str] = []
    for para in str(text or "").splitlines():
        p = para.strip()
        if not p:
            continue
        while len(p) > max_chars:
            lines.append(p[:max_chars])
            p = p[max_chars:]
        if p:
            lines.append(p)
    return lines or [""]


def render_slide_png(
    title: str,
    blocks: list[str],
    *,
    badge: str = "实测干货系列",
    footer: str = "原创实测整理 · 建议先收藏对照核验",
    accent: str = "#0F766E",
) -> bytes:
    """Render an original watermark-free 1242x1656 (3:4) high-contrast Xiaohongshu card PNG."""
    width, height = 1242, 1656
    accent_color = accent if re.fullmatch(r"#[0-9A-Fa-f]{6}", str(accent or "")) else "#0F766E"
    img = Image.new("RGB", (width, height), "#F6F7F9")
    draw = ImageDraw.Draw(img)

    # Top dark header + left vertical accent bar
    draw.rectangle((0, 0, width, 260), fill="#141824")
    draw.rectangle((0, 260, 26, height), fill=accent_color)
    draw.rounded_rectangle((72, 42, 360, 96), radius=14, fill=accent_color)
    draw.text((94, 53), badge[:14], font=_find_cjk_font(28, bold=True), fill="#FFFFFF")

    title_lines = _wrap_cjk_lines(title, 17)[:2]
    ty = 118
    for tl in title_lines:
        draw.text((72, ty), tl, font=_find_cjk_font(54, bold=True), fill="#FFFFFF")
        ty += 64

    clean_blocks = [b.strip() for b in blocks if str(b).strip()][:4] or ["核对关键参数与真实使用场景，按步骤逐项验证。"]
    top_y = 310
    avail_h = height - 470
    gap = 26
    card_h = max(210, min(420, int((avail_h - gap * (len(clean_blocks) - 1)) / max(1, len(clean_blocks)))))

    f_num = _find_cjk_font(34, bold=True)
    f_body = _find_cjk_font(36, bold=False)
    for idx, blk in enumerate(clean_blocks):
        draw.rounded_rectangle((74, top_y, width - 64, top_y + card_h), radius=24, fill="#FFFFFF", outline="#E2E8F0", width=3)
        draw.ellipse((104, top_y + 36, 170, top_y + 102), fill=accent_color)
        draw.text((126, top_y + 46), str(idx + 1), font=f_num, fill="#FFFFFF")
        by = top_y + 36
        for line in _wrap_cjk_lines(blk, 24)[:5]:
            draw.text((196, by), line, font=f_body, fill="#1E293B")
            by += 48
        top_y += card_h + gap

    draw.rounded_rectangle((74, height - 134, width - 64, height - 56), radius=20, fill=accent_color)
    draw.text((104, height - 114), footer[:34], font=_find_cjk_font(28, bold=True), fill="#FFFFFF")

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


class XhsGrowthStore:
    """SQLite persistence for Viral Deconstruction Pool, Funnel Snapshots, Original Drafts, and Inbound Guard."""

    def __init__(self, db_path: Path | str | None = None, *, storage: SQLiteStorage | None = None):
        self.storage = storage or SQLiteStorage(db_path)
        with self.storage.write_transaction() as db:
            for stmt in _XHS_SCHEMA.split(";"):
                s = stmt.strip()
                if s:
                    db.execute(s)

    # ---- Viral Notes Pool ----
    def list_viral_notes(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        with self.storage.read_connection() as db:
            if keyword.strip():
                rows = db.execute(
                    "SELECT * FROM xhs_viral_notes WHERE keyword LIKE ? OR title LIKE ? ORDER BY viral_score DESC, updated_at DESC LIMIT ?",
                    (f"%{keyword.strip()}%", f"%{keyword.strip()}%", limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM xhs_viral_notes ORDER BY viral_score DESC, updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["tags"] = json.loads(d.pop("tags_json", "[]"))
            out.append(d)
        return out

    def save_viral_note(self, data: dict[str, Any]) -> dict[str, Any]:
        title = str(data.get("title") or "").strip()[:240]
        if not title:
            raise ValueError("title is required")
        likes = parse_cn_count(data.get("likes", 0))
        collects = parse_cn_count(data.get("collects", 0))
        comments = parse_cn_count(data.get("comments", 0))
        keyword = str(data.get("keyword") or "").strip()[:80]
        snippet = str(data.get("content_snippet") or "").strip()[:1500]
        heur = classify_viral_note_heuristics(
            title, snippet, likes=likes, collects=collects, comments=comments, keyword=keyword,
        )
        nid = str(data.get("id") or uuid.uuid4().hex)
        if not SAFE_ID_RE.fullmatch(nid):
            raise ValueError("Invalid viral note id")
        tags = data.get("tags") if isinstance(data.get("tags"), list) and data.get("tags") else heur["tags"]
        stamp = _now()
        record = {
            "id": nid,
            "keyword": keyword,
            "platform": str(data.get("platform") or "小红书").strip()[:40],
            "source_url": str(data.get("source_url") or "").strip()[:1024],
            "note_url": str(data.get("note_url") or "").strip()[:1024],
            "title": title,
            "author": str(data.get("author") or "").strip()[:120],
            "content_snippet": snippet,
            "likes": likes,
            "collects": collects,
            "comments": comments,
            "viral_score": heur["viral_score"],
            "save_like_ratio": heur["save_like_ratio"],
            "hook_type": str(data.get("hook_type") or heur["hook_type"]).strip()[:120],
            "cover_style": str(data.get("cover_style") or heur["cover_style"]).strip()[:120],
            "structure_summary": str(data.get("structure_summary") or heur["structure_summary"]).strip()[:500],
            "tags_json": json.dumps([str(t).strip()[:40] for t in tags[:8]], ensure_ascii=False),
            "reusable_takeaway": str(data.get("reusable_takeaway") or heur["reusable_takeaway"]).strip()[:600],
            "created_at": stamp,
            "updated_at": stamp,
        }
        with self.storage.write_transaction() as db:
            db.execute(
                """INSERT INTO xhs_viral_notes
                   (id,keyword,platform,source_url,note_url,title,author,content_snippet,
                    likes,collects,comments,viral_score,save_like_ratio,hook_type,cover_style,
                    structure_summary,tags_json,reusable_takeaway,created_at,updated_at)
                   VALUES (:id,:keyword,:platform,:source_url,:note_url,:title,:author,:content_snippet,
                    :likes,:collects,:comments,:viral_score,:save_like_ratio,:hook_type,:cover_style,
                    :structure_summary,:tags_json,:reusable_takeaway,:created_at,:updated_at)
                   ON CONFLICT(id) DO UPDATE SET
                    keyword=excluded.keyword, title=excluded.title, likes=excluded.likes,
                    collects=excluded.collects, comments=excluded.comments,
                    viral_score=excluded.viral_score, save_like_ratio=excluded.save_like_ratio,
                    hook_type=excluded.hook_type, cover_style=excluded.cover_style,
                    structure_summary=excluded.structure_summary, tags_json=excluded.tags_json,
                    reusable_takeaway=excluded.reusable_takeaway, updated_at=excluded.updated_at""",
                record,
            )
        out = dict(record)
        out["tags"] = json.loads(out.pop("tags_json"))
        return out

    def delete_viral_note(self, nid: str) -> bool:
        if not isinstance(nid, str) or not SAFE_ID_RE.fullmatch(nid):
            raise ValueError("Invalid id")
        with self.storage.write_transaction() as db:
            return db.execute("DELETE FROM xhs_viral_notes WHERE id=?", (nid,)).rowcount > 0

    # ---- Funnel Snapshots ----
    def record_funnel_diagnosis(self, payload: dict[str, Any]) -> dict[str, Any]:
        note_title = str(payload.get("note_title") or "").strip()[:240]
        if not note_title:
            raise ValueError("note_title is required")
        window_label = str(payload.get("window_label") or "24h").strip()[:20]
        profile_id = str(payload.get("profile_id") or "").strip()[:64]
        diag = diagnose_note_funnel(payload)
        fid = uuid.uuid4().hex
        stamp = _now()
        row = {
            "id": fid,
            "profile_id": profile_id,
            "note_title": note_title,
            "window_label": window_label,
            **diag,
            "created_at": stamp,
        }
        with self.storage.write_transaction() as db:
            db.execute(
                """INSERT INTO xhs_funnel_snapshots
                   (id,profile_id,note_title,window_label,impressions,ctr_pct,views,likes,collects,
                    comments,profile_visits,new_followers,bottleneck,single_variable_to_change,action_advice,created_at)
                   VALUES (:id,:profile_id,:note_title,:window_label,:impressions,:ctr_pct,:views,:likes,:collects,
                    :comments,:profile_visits,:new_followers,:bottleneck,:single_variable_to_change,:action_advice,:created_at)""",
                row,
            )
        return row

    def list_funnel_snapshots(self, *, profile_id: str = "", limit: int = 50) -> list[dict[str, Any]]:
        with self.storage.read_connection() as db:
            if profile_id.strip():
                rows = db.execute(
                    "SELECT * FROM xhs_funnel_snapshots WHERE profile_id=? ORDER BY created_at DESC LIMIT ?",
                    (profile_id.strip(), limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM xhs_funnel_snapshots ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    # ---- Drafts & Card Studio ----
    def _hydrate_draft(self, row: Any) -> dict[str, Any]:
        if row is None:
            raise KeyError("Draft not found")
        d = dict(row)
        d["title_variants"] = json.loads(d.pop("title_variants_json", "[]"))
        d["tags"] = json.loads(d.pop("tags_json", "[]"))
        d["slides"] = json.loads(d.pop("slides_json", "[]"))
        d["compliance"] = json.loads(d.pop("compliance_json", "{}"))
        d["card_files"] = json.loads(d.pop("card_files_json", "[]"))
        return d

    def get_draft(self, draft_id: str) -> dict[str, Any]:
        if not isinstance(draft_id, str) or not SAFE_ID_RE.fullmatch(draft_id):
            raise ValueError("Invalid draft_id")
        with self.storage.read_connection() as db:
            return self._hydrate_draft(db.execute("SELECT * FROM xhs_drafts WHERE id=?", (draft_id,)).fetchone())

    def list_drafts(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.storage.read_connection() as db:
            rows = db.execute("SELECT * FROM xhs_drafts ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
            return [self._hydrate_draft(r) for r in rows]

    def save_draft(self, data: dict[str, Any]) -> dict[str, Any]:
        did = str(data.get("id") or uuid.uuid4().hex)
        if not SAFE_ID_RE.fullmatch(did):
            raise ValueError("Invalid draft id")
        topic = str(data.get("topic") or data.get("title") or "").strip()[:200]
        title = str(data.get("title") or "").strip()[:40]
        body = str(data.get("body") or "").strip()[:4000]
        if not title or not body:
            raise ValueError("title and body are required")
        tags = [str(t).strip()[:40] for t in (data.get("tags") or []) if str(t).strip()][:8]
        variants = [str(v).strip()[:40] for v in (data.get("title_variants") or []) if str(v).strip()][:5]
        slides = data.get("slides") if isinstance(data.get("slides"), list) else []
        accent = str(data.get("cover_accent") or "#0F766E").strip()
        if not re.fullmatch(r"#[0-9A-Fa-f]{6}", accent):
            accent = "#0F766E"
        compliance = check_xhs_compliance(body, title=title, tags=tags)
        stamp = _now()
        card_files = data.get("card_files") if isinstance(data.get("card_files"), list) else []
        status = str(data.get("status") or "draft")
        with self.storage.write_transaction() as db:
            db.execute(
                """INSERT INTO xhs_drafts
                   (id,profile_id,topic,title,title_variants_json,body,tags_json,slides_json,
                    cover_accent,compliance_json,card_files_json,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                    profile_id=excluded.profile_id, topic=excluded.topic, title=excluded.title,
                    title_variants_json=excluded.title_variants_json, body=excluded.body,
                    tags_json=excluded.tags_json, slides_json=excluded.slides_json,
                    cover_accent=excluded.cover_accent, compliance_json=excluded.compliance_json,
                    card_files_json=CASE WHEN excluded.card_files_json='[]' THEN xhs_drafts.card_files_json ELSE excluded.card_files_json END,
                    status=excluded.status, updated_at=excluded.updated_at""",
                (
                    did,
                    str(data.get("profile_id") or "").strip()[:64],
                    topic,
                    title,
                    json.dumps(variants, ensure_ascii=False),
                    body,
                    json.dumps(tags, ensure_ascii=False),
                    json.dumps(slides[:6], ensure_ascii=False),
                    accent,
                    json.dumps(compliance, ensure_ascii=False),
                    json.dumps(card_files, ensure_ascii=False),
                    status,
                    stamp,
                    stamp,
                ),
            )
        return self.get_draft(did)

    def delete_draft(self, draft_id: str) -> bool:
        if not isinstance(draft_id, str) or not SAFE_ID_RE.fullmatch(draft_id):
            raise ValueError("Invalid draft_id")
        with self.storage.write_transaction() as db:
            return db.execute("DELETE FROM xhs_drafts WHERE id=?", (draft_id,)).rowcount > 0

    # ---- 7/14-Day Escalating Warmup State Machine ----
    @staticmethod
    def _hydrate_warmup(row: Any) -> dict[str, Any]:
        if row is None:
            raise KeyError("Warmup plan not found")
        d = dict(row)
        d["niche_keywords"] = json.loads(d.pop("niche_keywords_json", "[]"))
        pb = WARMUP_PLAYBOOKS.get(d["playbook_id"]) or WARMUP_PLAYBOOKS["xhs_7d"]
        d["playbook_name"] = pb["name"]
        d["platform"] = pb["platform"]
        in_cold = d["status"] != "completed" and int(d["current_day"]) <= int(d["cold_start_days"])
        d["in_cold_start"] = in_cold
        stages = pb.get("stages") or []
        if in_cold and stages:
            d["stage_guide"] = f"{stages[0]['days']}：{stages[0]['guide']}"
        elif len(stages) >= 2 and int(d["current_day"]) < int(d["total_days"]):
            d["stage_guide"] = f"{stages[min(1, len(stages) - 1)]['days']}：{stages[min(1, len(stages) - 1)]['guide']}"
        elif stages:
            d["stage_guide"] = f"{stages[-1]['days']}：{stages[-1]['guide']}"
        else:
            d["stage_guide"] = ""
        return d

    def list_warmup_playbooks(self) -> list[dict[str, Any]]:
        return [dict(pb) for pb in WARMUP_PLAYBOOKS.values()]

    def get_warmup_plan(self, plan_id: str) -> dict[str, Any]:
        if not isinstance(plan_id, str) or not SAFE_ID_RE.fullmatch(plan_id):
            raise ValueError("Invalid warmup plan id")
        with self.storage.read_connection() as db:
            return self._hydrate_warmup(db.execute("SELECT * FROM xhs_warmup_plans WHERE id=?", (plan_id,)).fetchone())

    def list_warmup_plans(self, *, profile_id: str = "") -> list[dict[str, Any]]:
        with self.storage.read_connection() as db:
            if profile_id.strip():
                rows = db.execute(
                    "SELECT * FROM xhs_warmup_plans WHERE profile_id=? ORDER BY updated_at DESC",
                    (profile_id.strip(),),
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM xhs_warmup_plans ORDER BY updated_at DESC").fetchall()
            return [self._hydrate_warmup(r) for r in rows]

    def get_active_warmup_for_profile(self, profile_id: str) -> dict[str, Any] | None:
        if not profile_id:
            return None
        with self.storage.read_connection() as db:
            row = db.execute(
                "SELECT * FROM xhs_warmup_plans WHERE profile_id=? AND status IN ('active','needs_review') ORDER BY updated_at DESC LIMIT 1",
                (profile_id,),
            ).fetchone()
            return self._hydrate_warmup(row) if row is not None else None

    def save_warmup_plan(self, data: dict[str, Any]) -> dict[str, Any]:
        wid = str(data.get("id") or f"wp-{uuid.uuid4().hex[:10]}").strip()
        if not SAFE_ID_RE.fullmatch(wid):
            raise ValueError("Invalid warmup plan id")
        pid = str(data.get("profile_id") or "").strip()
        if not pid or not SAFE_ID_RE.fullmatch(pid):
            raise ValueError("Valid profile_id is required")
        pbid = str(data.get("playbook_id") or "xhs_7d").strip()
        if pbid not in WARMUP_PLAYBOOKS:
            raise ValueError(f"Unsupported playbook_id: {pbid}")
        pb = WARMUP_PLAYBOOKS[pbid]

        raw_kws = data.get("niche_keywords")
        if isinstance(raw_kws, str):
            kws = [k.strip()[:40] for k in raw_kws.replace("，", ",").split(",") if k.strip()][:10]
        elif isinstance(raw_kws, list):
            kws = [str(k).strip()[:40] for k in raw_kws if str(k).strip()][:10]
        else:
            kws = []

        total_days = max(1, min(30, int(data.get("total_days") or pb["total_days"])))
        cold_days = max(0, min(total_days, int(data.get("cold_start_days", pb["cold_start_days"]))))
        cur_day = max(1, min(total_days, int(data.get("current_day") or 1)))
        trust = max(0, min(100, int(data.get("trust_score", pb["initial_trust"]))))
        slices = max(0, int(data.get("slices_completed") or 0))
        last_day = str(data.get("last_slice_day") or "").strip()[:20]
        status = str(data.get("status") or "active").strip()
        if status not in ("active", "paused", "completed", "needs_review"):
            raise ValueError("Invalid warmup status")
        summary = str(data.get("last_summary") or "计划已创建，等待执行今日养号时间片").strip()[:500]
        stamp = _now()
        with self.storage.write_transaction() as db:
            db.execute(
                """INSERT INTO xhs_warmup_plans
                   (id, profile_id, playbook_id, niche_keywords_json, current_day, total_days,
                    cold_start_days, trust_score, slices_completed, last_slice_day, status,
                    last_summary, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                    profile_id=excluded.profile_id,
                    playbook_id=excluded.playbook_id,
                    niche_keywords_json=excluded.niche_keywords_json,
                    current_day=excluded.current_day,
                    total_days=excluded.total_days,
                    cold_start_days=excluded.cold_start_days,
                    trust_score=excluded.trust_score,
                    slices_completed=excluded.slices_completed,
                    last_slice_day=excluded.last_slice_day,
                    status=excluded.status,
                    last_summary=excluded.last_summary,
                    updated_at=excluded.updated_at""",
                (
                    wid, pid, pbid, json.dumps(kws, ensure_ascii=False), cur_day, total_days,
                    cold_days, trust, slices, last_day, status, summary, stamp, stamp,
                ),
            )
        return self.get_warmup_plan(wid)

    def delete_warmup_plan(self, plan_id: str) -> bool:
        if not isinstance(plan_id, str) or not SAFE_ID_RE.fullmatch(plan_id):
            raise ValueError("Invalid warmup plan id")
        with self.storage.write_transaction() as db:
            return db.execute("DELETE FROM xhs_warmup_plans WHERE id=?", (plan_id,)).rowcount > 0

    # ---- Smart Inbound Comment Guard ----
    def list_reply_logs(self, *, profile_id: str = "", limit: int = 100) -> list[dict[str, Any]]:
        with self.storage.read_connection() as db:
            if profile_id.strip():
                rows = db.execute(
                    "SELECT * FROM xhs_reply_logs WHERE profile_id=? ORDER BY created_at DESC LIMIT ?",
                    (profile_id.strip(), limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM xhs_reply_logs ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def decide_inbound_reply(
        self,
        *,
        nickname: str,
        comment_text: str,
        profile_id: str = "",
        daily_cap: int = 40,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        nick = str(nickname or "").strip()[:120]
        comment = str(comment_text or "").strip()[:1000]
        if not nick or not comment:
            raise ValueError("nickname and comment_text are required")
        pid = str(profile_id or "").strip()[:64]
        cap = max(1, min(200, int(daily_cap)))
        day = date.today().isoformat()

        comp_in = check_xhs_compliance(comment)
        subject = (
            "third_party"
            if any(w in comment for w in _THIRD_PARTY_WORDS)
            else "self_or_family"
            if _FIRST_PERSON_RE.search(comment)
            else "general"
        )

        with self.storage.read_connection() as db:
            today = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM xhs_reply_logs WHERE day_key=? AND profile_id=?",
                    (day, pid),
                ).fetchall()
            ]

        replied_rows = [r for r in today if r["action"] == "reply_draft"]
        used_texts = {r["reply_draft"] for r in replied_rows if r["reply_draft"]}

        matched_rule = None
        norm_c = comment.lower()
        for rule in _INBOUND_RULES:
            if any(kw in norm_c for kw in rule["match"]):
                matched_rule = rule
                break

        if matched_rule and (_FIRST_PERSON_RE.search(comment) or any(w in norm_c for w in _STRONG_NEED_WORDS)):
            strength = "strong"
        elif matched_rule or _QUESTION_RE.search(comment):
            strength = "medium"
        else:
            strength = "weak"

        action = "hold_human"
        intent = matched_rule["intent"] if matched_rule else "unknown"
        reply_draft = ""
        reason = ""

        if comp_in["requires_human"]:
            intent = "dispute"
            reason = "命中售后/投诉敏感词，已锁定并转交人工处理"
        elif any(r["nickname"] == nick and r["action"] == "reply_draft" for r in today):
            reason = "该昵称今日已生成过回复，避免重复触达触发频控"
        elif len(replied_rows) >= cap:
            reason = f"已达当前账号单日评论回复上限 ({cap} 条)"
        elif subject == "third_party":
            reason = "第三方代问或转述，仅记录线索供人工判断"
        elif matched_rule is None:
            reason = "未命中明确咨询意图，建议人工浏览决定是否互动"
        elif strength == "weak" and intent != "thanks":
            reason = "意向信号偏弱，转人工按需互动"
        else:
            ordered = sorted(
                matched_rule["replies"],
                key=lambda x: hashlib.sha256(f"{day}|{pid}|{nick}|{x}".encode()).hexdigest(),
            )
            chosen = next((x for x in ordered if x not in used_texts), ordered[0])
            out_comp = check_xhs_compliance(chosen)
            if not out_comp["clean"]:
                reason = "候选回复命中合规拦截，需人工修订"
            else:
                action = "reply_draft"
                reply_draft = chosen

        record = {
            "id": uuid.uuid4().hex,
            "profile_id": pid,
            "day_key": day,
            "nickname": nick,
            "comment_text": comment,
            "intent": intent,
            "strength": strength,
            "subject": subject,
            "action": action,
            "reply_draft": reply_draft,
            "reason": reason,
            "auto_send": False,
            "created_at": _now(),
        }
        if not dry_run:
            with self.storage.write_transaction() as db:
                db.execute(
                    """INSERT INTO xhs_reply_logs
                       (id,profile_id,day_key,nickname,comment_text,intent,strength,subject,action,reply_draft,reason,created_at)
                       VALUES (:id,:profile_id,:day_key,:nickname,:comment_text,:intent,:strength,:subject,:action,:reply_draft,:reason,:created_at)""",
                    record,
                )
        return record


async def generate_xhs_original_draft(
    store: XhsGrowthStore,
    manager: Any,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Generate an original compliant Xiaohongshu note + 3-4 slide card specs (AI or offline fallback)."""
    topic = str(payload.get("topic") or "").strip()[:200]
    if not topic:
        raise ValueError("topic is required")
    profile_id = str(payload.get("profile_id") or "").strip()[:64]
    ref_hook = str(payload.get("reference_hook") or "反差痛点 + 可带走清单").strip()[:120]
    series_badge = str(payload.get("series_badge") or "实测避坑系列").strip()[:24]
    accent = str(payload.get("cover_accent") or "#0F766E").strip()
    offline_fallback = bool(payload.get("offline_fallback", True))

    config = ai.resolve_ai_config(manager) if manager is not None else None
    ai_used = False
    draft_data: dict[str, Any] | None = None

    if config and config.configured:
        client = ai.OpenAICompatibleClient(config)
        try:
            ans = await client.chat_json([
                {
                    "role": "system",
                    "content": (
                        "你是资深小红书原创内容策划。请根据给定主题生成完全原创、可落地的实测干货笔记 JSON："
                        "{title: string (<=20字), title_variants: [string,string,string], body: string (分段清晰，结尾含可直接保存的3步核对清单与下期系列预告), "
                        "tags: [string] (4个标签：1大流量+2精准+1场景), slides: [{title: string, bullets: [string,string,string]}]}。"
                        "严禁出现微信/VX/二维码/QQ等站外导流词，严禁出现第一/最便宜/全网最低/稳赚/百分百等极限违禁词。"
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps({"topic": topic, "hook_style": ref_hook, "series": series_badge}, ensure_ascii=False),
                },
            ])
            if isinstance(ans, dict) and ans.get("title") and ans.get("body"):
                draft_data = {
                    "title": str(ans["title"]).strip()[:20],
                    "title_variants": [str(x).strip()[:22] for x in (ans.get("title_variants") or []) if str(x).strip()][:3],
                    "body": str(ans["body"]).strip()[:3500],
                    "tags": [t if str(t).startswith("#") else f"#{t}" for t in (ans.get("tags") or []) if str(t).strip()][:6],
                    "slides": ans.get("slides") if isinstance(ans.get("slides"), list) else [],
                }
                ai_used = True
        except Exception:
            if not offline_fallback:
                raise

    if draft_data is None:
        short_topic = topic[:11]
        title = f"{short_topic}别盲目试！3步实测清单"[:20]
        variants = [
            title,
            f"实测{short_topic}：这3个细节先核对"[:20],
            f"{short_topic}怎么选不踩坑？一图看懂"[:20],
        ]
        slides = [
            {
                "title": f"{short_topic}：先看结论再动手",
                "bullets": [
                    "看到报错或参数不一致时，先暂停重复尝试",
                    "第一步先核对适用场景与版本差异，保留现场记录",
                    "按下面 3 步清单逐项排查，省时又不踩雷",
                ],
            },
            {
                "title": "实测中最容易忽略的 3 个关键点",
                "bullets": [
                    "只看宣传参数不看实际兼容条件，容易买错返工",
                    "忽略前置环境配置，导致反复重试依然失败",
                    "没有留存对比基线，出了问题难以快速定位环节",
                ],
            },
            {
                "title": "可直接收藏的 3 步自检清单",
                "bullets": [
                    "核对清单 A：确认当前账号/设备环境与目标规格匹配",
                    "核对清单 B：先做小样本单变量测试，记录真实耗时与表现",
                    "核对清单 C：确认稳定后再按标准流程复用，问题留评论区交流",
                ],
            },
        ]
        body = (
            f"最近很多朋友在问「{topic}」到底怎么上手更稳，今天把我自己实测整理的完整排查思路分享出来。\n\n"
            "1. 先定位核心卡点\n"
            "很多人一上来就盲目试错，其实先把前置条件和常见翻车点核对清楚，能省掉一大半时间。\n\n"
            "2. 实测三步走（建议先收藏对照）\n"
            "- 第一步：核对当前环境与规格说明，确认基础条件一致；\n"
            "- 第二步：每次只调整一个关键变量，观察真实反馈；\n"
            "- 第三步：按图里的自检清单逐项打钩，把经验沉淀下来。\n\n"
            f"【{series_badge}】下一期我会继续实测大家在评论区问得最多的进阶场景，遇到具体卡点欢迎在评论区一起交流～"
        )
        kw = re.sub(r"[^\w\u4e00-\u9fff]+", "", short_topic)[:8] or "实测笔记"
        draft_data = {
            "title": title,
            "title_variants": variants,
            "body": body,
            "tags": [f"#{kw}", "#实测干货", "#避坑清单", "#经验整理"],
            "slides": slides,
        }

    saved = await asyncio.to_thread(
        store.save_draft,
        {
            "profile_id": profile_id,
            "topic": topic,
            "cover_accent": accent,
            **draft_data,
        },
    )
    return {"draft": saved, "ai_used": ai_used}


def render_draft_cards_to_disk(
    store: XhsGrowthStore,
    draft_id: str,
    *,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Render 1242x1656 PNG cards for a saved XHS draft and persist card filenames."""
    draft = store.get_draft(draft_id)
    cards_root = (base_dir or (get_data_dir() / "xhs_cards")) / draft["id"]
    cards_root.mkdir(parents=True, exist_ok=True)

    slides = draft.get("slides") or []
    if not slides:
        paragraphs = [p.strip() for p in draft["body"].split("\n\n") if p.strip()]
        slides = [{"title": draft["title"], "bullets": paragraphs[:3] or [draft["body"][:180]]}]

    filenames: list[str] = []
    for idx, sl in enumerate(slides[:4]):
        sl_title = str(sl.get("title") or draft["title"]).strip()
        bullets = sl.get("bullets") if isinstance(sl.get("bullets"), list) else [str(sl.get("body") or "")]
        png_bytes = render_slide_png(
            sl_title,
            [str(b) for b in bullets],
            badge=f"第 {idx + 1}/{min(4, len(slides))} 页 · 原创实测",
            accent=draft.get("cover_accent") or "#0F766E",
        )
        fname = f"card_{idx + 1:02d}.png"
        (cards_root / fname).write_bytes(png_bytes)
        filenames.append(fname)

    updated = store.save_draft({
        **draft,
        "card_files": filenames,
        "status": "cards_ready",
    })
    return {"draft": updated, "cards_dir": str(cards_root), "card_files": filenames}


_STAGE_CREATOR_JS = r"""((titleText, bodyText, draftLabels) => {
  const gate = /captcha|turnstile|人机验证|安全验证|滑动验证/i;
  const bodyInner = document.body?.innerText || '';
  if (gate.test(document.title) || gate.test(bodyInner) ||
      document.querySelector('[class*="captcha" i],[id*="captcha" i],iframe[src*="captcha" i]')) {
    return { status: 'challenge_detected', hard_stop_at_draft: true };
  }
  if (/\/login/i.test(location.pathname) || document.querySelector('input[type="password"]') ||
      (/扫码登录|手机号登录|短信验证码登录/.test(bodyInner) && !document.querySelector('input[placeholder*="标题"], .tiptap, .ql-editor'))) {
    return { status: 'login_required', hard_stop_at_draft: true };
  }

  const titleEl = document.querySelector('input[placeholder*="填写标题"], input[placeholder*="标题"], .titleInput input, input.d-text');
  const bodyEl = document.querySelector('.tiptap.ProseMirror[contenteditable="true"], .ql-editor[contenteditable="true"], #post-textarea, [contenteditable="true"]');
  if (!titleEl && !bodyEl) {
    return { status: 'editor_not_ready', hard_stop_at_draft: true };
  }

  let titleFilled = false;
  if (titleEl) {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    if (setter) setter.call(titleEl, titleText);
    else titleEl.value = titleText;
    titleEl.dispatchEvent(new Event('input', { bubbles: true }));
    titleEl.dispatchEvent(new Event('change', { bubbles: true }));
    titleFilled = true;
  }

  let bodyFilled = false;
  if (bodyEl) {
    bodyEl.focus();
    if (bodyEl.tagName === 'TEXTAREA' || bodyEl.tagName === 'INPUT') {
      bodyEl.value = bodyText;
    } else {
      bodyEl.textContent = bodyText;
    }
    bodyEl.dispatchEvent(new Event('input', { bubbles: true }));
    bodyFilled = true;
  }

  // HARD SAFETY INVARIANT: Only consider exact-match draft controls; NEVER click any Publish control!
  const allowed = new Set(draftLabels);
  const candidates = Array.from(document.querySelectorAll('button, [role="button"]')).filter(btn => {
    if (btn.disabled || !btn.getClientRects().length) return false;
    const label = (btn.innerText || btn.textContent || '').trim();
    if (!label || /发布|publish/i.test(label)) return false;
    return allowed.has(label);
  });

  let draftClicked = false;
  if (candidates.length === 1) {
    candidates[0].click();
    draftClicked = true;
  }

  return {
    status: draftClicked ? 'draft_saved' : 'filled_awaiting_manual_save',
    title_filled: titleFilled,
    body_filled: bodyFilled,
    draft_button_clicked: draftClicked,
    hard_stop_at_draft: true,
  };
})"""


async def stage_draft_to_xhs_creator(
    manager: Any,
    store: XhsGrowthStore,
    *,
    draft_id: str,
    profile_id: str,
    silent: bool = False,
    enforce_warmup_gate: bool = False,
) -> dict[str, Any]:
    """Open XHS Creator Center in bound profile, fill compliant draft, and strictly stop at draft."""
    if manager is None or getattr(manager, "store", None) is None:
        raise ValueError("Browser manager unavailable")
    if not isinstance(profile_id, str) or not SAFE_ID_RE.fullmatch(profile_id):
        raise ValueError("Invalid profile_id")
    prof = await asyncio.to_thread(manager.store.get, profile_id)
    if prof is None:
        raise KeyError("Profile not found")

    warmup_plan = await asyncio.to_thread(store.get_active_warmup_for_profile, profile_id)
    cold_start_warning = ""
    if warmup_plan and warmup_plan.get("in_cold_start"):
        cold_start_warning = (
            f"该账号正处于养号冷启动期（第 {warmup_plan['current_day']}/{warmup_plan['cold_start_days']} 天），"
            "建议完成破冷启动前仅做垂类浏览，暂缓正式发布。"
        )
        if enforce_warmup_gate:
            raise ValueError(cold_start_warning)

    draft = await asyncio.to_thread(store.get_draft, draft_id)
    comp = check_xhs_compliance(draft["body"], title=draft["title"], tags=draft.get("tags"))
    if not comp["clean"]:
        raise ValueError("草稿包含违禁词或导流词，请先修正并通过合规预检后再送入创作中心")

    if manager.get_running(profile_id) is None:
        await manager.start(profile_id, actor="user", silent=bool(silent), rotate_fingerprint=False)

    creator_url = "https://creator.xiaohongshu.com/publish/publish"
    nav = await manager.goto(profile_id, creator_url)
    final_url = str(nav.get("url") or "")
    parsed_final = urlsplit(final_url)
    if parsed_final.scheme != "https" or (parsed_final.hostname or "").lower() != "creator.xiaohongshu.com":
        return {
            "staged": False,
            "status": "origin_changed",
            "url": final_url,
            "hard_stop_at_draft": True,
        }

    full_body = draft["body"]
    if draft.get("tags"):
        full_body = f"{full_body}\n\n{' '.join(draft['tags'])}"

    args_json = json.dumps([draft["title"], full_body, sorted(DRAFT_LABELS)], ensure_ascii=False)
    eval_res = await manager.evaluate(profile_id, f"{_STAGE_CREATOR_JS}(...{args_json})")
    result = eval_res if isinstance(eval_res, dict) else {}
    status = str(result.get("status") or "filled_awaiting_manual_save")

    if status == "challenge_detected":
        await asyncio.to_thread(
            manager.store.batch_set_health,
            [profile_id],
            "restricted",
            "XHS Creator Center requested security verification",
        )
        return {"staged": False, "status": "challenge_detected", "hard_stop_at_draft": True}

    if status == "login_required":
        await asyncio.to_thread(
            manager.store.batch_set_health,
            [profile_id],
            "needs_login",
            "Please log into creator.xiaohongshu.com in this browser window",
        )
        return {"staged": False, "status": "login_required", "hard_stop_at_draft": True}

    staged = status in ("draft_saved", "filled_awaiting_manual_save")
    if staged:
        draft = await asyncio.to_thread(store.save_draft, {**draft, "profile_id": profile_id, "status": "staged_in_creator"})

    return {
        "staged": staged,
        "status": status,
        "draft": draft,
        "title_filled": bool(result.get("title_filled")),
        "body_filled": bool(result.get("body_filled")),
        "draft_button_clicked": bool(result.get("draft_button_clicked")),
        "cold_start_warning": cold_start_warning,
        "hard_stop_at_draft": True,
    }


_WARMUP_BROWSE_JS = r"""((scrollStep) => {
  const gate = /captcha|turnstile|verify (?:that )?you are (?:a )?human|access is temporarily restricted|人机验证|安全验证|滑动验证/i;
  const body = (document.body && document.body.innerText) || '';
  if (gate.test(document.title) || gate.test(body) ||
      document.querySelector('[data-sitekey],[class*="captcha" i],[id*="captcha" i],[class*="turnstile" i],iframe[src*="captcha" i]')) {
    return { gated: 'challenge_detected', title: document.title, cards: 0 };
  }
  if (document.querySelector('input[type="password"]')) {
    return { gated: 'login_required', title: document.title, cards: 0 };
  }
  window.scrollBy({ top: scrollStep, behavior: 'smooth' });
  const cards = document.querySelectorAll('section.note-item, article, [data-e2e*="search" i], [data-asin], a[href]').length;
  return { gated: '', title: document.title || '', url: location.href, cards };
})"""


async def run_warmup_slice(
    manager: Any,
    store: XhsGrowthStore,
    plan_id: str,
    *,
    silent: bool = True,
    hibernate_after: bool = True,
    dwell_rounds: int = 2,
) -> dict[str, Any]:
    """Execute one bounded time-sliced warmup session under a WindowLease and auto-hibernate after."""
    from urllib.parse import quote

    from .hibernation import get_hibernation_coordinator

    plan = await asyncio.to_thread(store.get_warmup_plan, plan_id)
    pid = plan["profile_id"]
    prof = await asyncio.to_thread(manager.store.get, pid)
    if prof is None:
        raise KeyError(f"Profile {pid!r} not found")

    pb = WARMUP_PLAYBOOKS.get(plan["playbook_id"]) or WARMUP_PLAYBOOKS["xhs_7d"]
    kws = plan.get("niche_keywords") or []
    chosen_kw = kws[plan["slices_completed"] % len(kws)] if kws else ""
    target_url = pb["search_url"].format(kw=quote(chosen_kw)) if chosen_kw else pb["fallback_url"]

    coord = get_hibernation_coordinator(manager)
    rounds = max(1, min(5, int(dwell_rounds)))
    cards_seen = 0
    page_title = ""

    async with coord.lease_window(
        pid,
        owner=f"warmup:{plan_id}",
        ttl_sec=240.0,
        silent=bool(silent),
        hibernate_on_exit=bool(hibernate_after),
    ):
        nav = await manager.goto(pid, target_url)
        if (nav.get("status") or 200) in (401, 403, 429):
            updated = await asyncio.to_thread(
                store.save_warmup_plan,
                {
                    **plan,
                    "status": "needs_review",
                    "last_summary": f"访问受限 (HTTP {nav.get('status')})，已暂停自动养号等待人工核验",
                },
            )
            return {"ok": True, "slice_status": "challenge_detected", "plan": updated, "hibernated_after": False}

        for idx in range(rounds):
            step_px = 360 + (idx * 140)
            probe = await manager.evaluate(pid, f"{_WARMUP_BROWSE_JS}({step_px})")
            pdict = probe if isinstance(probe, dict) else {}
            gated = str(pdict.get("gated") or "")
            if gated:
                updated = await asyncio.to_thread(
                    store.save_warmup_plan,
                    {
                        **plan,
                        "status": "needs_review",
                        "last_summary": (
                            "检测到平台验证码，已立即停机保护" if gated == "challenge_detected"
                            else "检测到登录提示，请先在该环境完成人工登录后继续养号"
                        ),
                    },
                )
                return {"ok": True, "slice_status": gated, "plan": updated, "hibernated_after": False}
            cards_seen = max(cards_seen, int(pdict.get("cards") or 0))
            page_title = str(pdict.get("title") or page_title)[:120]
            if rounds > 1 and idx + 1 < rounds:
                await asyncio.sleep(0.35)

    today_str = date.today().isoformat()
    new_slices = int(plan["slices_completed"]) + 1
    cur_day = int(plan["current_day"])
    total_days = int(plan["total_days"])
    # Advance day counter once per calendar day (or on first slice)
    if plan.get("last_slice_day") and plan["last_slice_day"] != today_str:
        next_day = min(total_days, cur_day + 1)
    elif not plan.get("last_slice_day"):
        next_day = cur_day
    else:
        next_day = min(total_days, cur_day + 1)

    gain = int(pb.get("daily_trust_gain", 10))
    new_trust = min(100, int(plan["trust_score"]) + gain)
    is_done = new_slices >= total_days and next_day >= total_days
    new_status = "completed" if is_done else "active"
    kw_note = f"关键词「{chosen_kw}」" if chosen_kw else "推荐发现流"
    hib_note = "，已自动休眠释放常驻内存" if hibernate_after else ""
    summary = f"已完成第 {next_day}/{total_days} 天时间片（{kw_note}，浏览 {cards_seen} 个内容节点{hib_note}）"

    updated = await asyncio.to_thread(
        store.save_warmup_plan,
        {
            **plan,
            "current_day": next_day,
            "trust_score": new_trust,
            "slices_completed": new_slices,
            "last_slice_day": today_str,
            "status": new_status,
            "last_summary": summary,
        },
    )
    return {
        "slice_status": "completed_slice",
        "target_url": target_url,
        "keyword_used": chosen_kw,
        "cards_seen": cards_seen,
        "page_title": page_title,
        "hibernated_after": bool(hibernate_after and manager.get_running(pid) is None),
        "plan": updated,
    }
