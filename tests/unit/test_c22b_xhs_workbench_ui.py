"""C22B offline UI contract & JS execution tests for the 5-Stage XHS & Commerce Workbench."""

from __future__ import annotations

from test_c10b_adspower_ui import HTML, JS, run_js
from test_c21b_batch_signup_and_commerce_ui import DOM_MOCK


def check_async(body: str) -> None:
    run_js(
        DOM_MOCK
        + "\n(async () => {\n"
        + body
        + "\n})().catch(e => { console.error(e); process.exitCode = 1; });"
    )


def test_xhs_five_stage_workbench_dom_contract():
    for elem_id in (
        "xhs-stage-tabs",
        "xhs-tab-radar",
        "xhs-tab-viral",
        "xhs-tab-studio",
        "xhs-tab-funnel",
        "xhs-tab-inbound",
        "xhs-stage-radar",
        "xhs-stage-viral",
        "xhs-stage-studio",
        "xhs-stage-funnel",
        "xhs-stage-inbound",
        "xhs-viral-title",
        "btn-xhs-viral-add",
        "xhs-viral-tbody",
        "xhs-draft-topic",
        "xhs-draft-title",
        "xhs-draft-body",
        "xhs-draft-tags",
        "xhs-draft-profile",
        "btn-xhs-draft-gen",
        "btn-xhs-check-compliance",
        "btn-xhs-render-cards",
        "btn-xhs-stage-creator",
        "xhs-compliance-box",
        "xhs-cards-gallery",
        "xhs-fn-title",
        "btn-xhs-fn-diagnose",
        "xhs-fn-tbody",
        "xhs-ib-nick",
        "xhs-ib-comment",
        "btn-xhs-ib-decide",
        "xhs-ib-tbody",
    ):
        assert HTML.count(f'id="{elem_id}"') == 1, f"Missing or duplicate #{elem_id}"

    assert 'data-cact="to-viral"' in JS or "to-viral" in JS
    assert "to-inbound" in JS


def test_xhs_viral_studio_compliance_cards_funnel_and_inbound_js_flows():
    check_async(r"""
        const calls = [];
        let storedDraft = {
          id: "dr-1",
          topic: "家用咖啡机避坑",
          title: "家用咖啡机别盲目买！3步清单",
          title_variants: ["家用咖啡机别盲目买！3步清单", "实测咖啡机：3个细节先核对"],
          body: "第一步核对尺寸，第二步核对清洗便利度，第三步先看耗材成本。",
          tags: ["#咖啡机", "#实测干货"],
          cover_accent: "#0F766E",
          compliance: { clean: true, status: "pass", score: 100, violations: [] },
          card_files: [],
          status: "draft",
          updated_at: "2026-12-26T12:00:00Z",
        };

        api = async (path, opts = {}) => {
          calls.push([path, opts.method || "GET", opts.body]);
          if (path === "/commerce/xhs/viral-notes" && opts.method === "POST") {
            return { ok: true, note: { id: "vn-1", title: opts.body.title, viral_score: 5200, save_like_ratio: 0.72, hook_type: "数字承诺与清单钩子", cover_style: "高对比步骤清单卡 (3:4)", structure_summary: "痛点→实测→清单", tags: ["#实测"], reusable_takeaway: "高收藏比" } };
          }
          if (path === "/commerce/xhs/viral-notes") {
            return { ok: true, notes: [{ id: "vn-1", title: "3步选对咖啡机", likes: 1000, collects: 2000, comments: 50, viral_score: 5150, save_like_ratio: 2.0, hook_type: "数字承诺与清单钩子", cover_style: "步骤清单卡", structure_summary: "痛点→清单", tags: ["#咖啡机"], reusable_takeaway: "尾图放清单" }] };
          }
          if (path === "/commerce/xhs/drafts/generate") {
            return { ok: true, ai_used: true, draft: storedDraft };
          }
          if (path === "/commerce/xhs/drafts") {
            return { ok: true, drafts: [storedDraft] };
          }
          if (path === "/commerce/xhs/compliance-check") {
            const bad = /薇信|全网最低/.test(opts.body.body || "");
            return { ok: true, report: bad ? { clean: false, status: "blocked", score: 30, violations: [{ rule: "微信导流", matched: "薇信", suggestion: "改用评论区交流" }] } : { clean: true, status: "pass", score: 100, violations: [] } };
          }
          if (path === "/commerce/xhs/drafts/dr-1" && opts.method === "PATCH") {
            storedDraft = { ...storedDraft, ...opts.body };
            return { ok: true, draft: storedDraft };
          }
          if (path === "/commerce/xhs/drafts/dr-1/render-cards") {
            storedDraft = { ...storedDraft, card_files: ["card_01.png", "card_02.png"], status: "cards_ready" };
            return { ok: true, draft: storedDraft, card_files: storedDraft.card_files, card_urls: ["/commerce/xhs/drafts/dr-1/cards/0", "/commerce/xhs/drafts/dr-1/cards/1"] };
          }
          if (path === "/commerce/xhs/drafts/dr-1/stage-to-creator") {
            return { ok: true, staged: true, status: "draft_saved", draft_button_clicked: true, hard_stop_at_draft: true };
          }
          if (path === "/commerce/xhs/funnel/diagnose") {
            return { ok: true, snapshot: { note_title: opts.body.note_title, window_label: "24h", impressions: 2000, ctr_pct: 4.1, views: 82, likes: 5, collects: 4, comments: 1, profile_visits: 2, new_followers: 0, single_variable_to_change: "封面视觉与首行标题钩子", action_advice: "只改封面反差" } };
          }
          if (path === "/commerce/xhs/funnel") {
            return { ok: true, snapshots: [{ note_title: "测试笔记", window_label: "24h", impressions: 2000, ctr_pct: 4.1, views: 82, likes: 5, collects: 4, comments: 1, profile_visits: 2, new_followers: 0, single_variable_to_change: "封面视觉与首行标题钩子", action_advice: "只改封面反差" }] };
          }
          if (path === "/commerce/xhs/reply-decide") {
            return { ok: true, decision: { action: "reply_draft", intent: "price", strength: "strong", subject: "self_or_family", reply_draft: "配置对比整理在主页置顶笔记里啦～", reason: "" } };
          }
          if (path.startsWith("/commerce/xhs/reply-logs")) {
            return { ok: true, logs: [{ nickname: "小薯", comment_text: "多少钱？", intent: "price", strength: "strong", subject: "self_or_family", action: "reply_draft", reply_draft: "配置对比整理在主页置顶笔记里啦～", created_at: "2026-12-26T12:00:00Z" }] };
          }
          return { ok: true };
        };

        $("#xhs-viral-title").value = "3步选对咖啡机";
        await addXhsViral();
        assert.match($("#xhs-viral-tbody").innerHTML, /5150/);

        $("#xhs-draft-topic").value = "家用咖啡机避坑";
        $("#xhs-draft-profile").value = "xhs-01";
        await generateXhsDraft();
        assert.equal(commerce.activeDraftId, "dr-1");
        assert.equal($("#btn-xhs-stage-creator").disabled, false);

        // Violation disables stage-to-creator button
        $("#xhs-draft-body").value = "加薇信领全网最低价";
        await checkXhsDraftCompliance();
        assert.equal($("#btn-xhs-stage-creator").disabled, true);
        assert.match($("#xhs-compliance-box").innerHTML, /存在违规词拦截/);

        // Clean body re-enables stage-to-creator and renders 3:4 cards
        $("#xhs-draft-body").value = storedDraft.body;
        await checkXhsDraftCompliance();
        assert.equal($("#btn-xhs-stage-creator").disabled, false);

        await renderXhsDraftCards();
        assert.match($("#xhs-cards-gallery").innerHTML, /cards\/0/);

        await stageXhsDraftToCreator();
        assert.match($("#xhs-stage-status").textContent, /暂存草稿/);

        $("#xhs-fn-title").value = "测试笔记";
        await diagnoseXhsFunnel();
        assert.match($("#xhs-fn-result").innerHTML, /封面视觉与首行标题钩子/);

        $("#xhs-ib-nick").value = "小薯";
        $("#xhs-ib-comment").value = "请问这款多少钱？";
        await decideXhsInbound();
        assert.match($("#xhs-ib-result").innerHTML, /主页置顶笔记/);
    """)
