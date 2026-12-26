"""C21B console contracts for the Batch Signup Pipeline, AI Commerce Matrix, and OSS docs."""

from __future__ import annotations

import re
from pathlib import Path

from test_c10b_adspower_ui import HTML, JS, run_js


ROOT = Path(__file__).resolve().parents[2]
DOM_MOCK = """
    const fields = new Map();
    const getField = (key) => {
      if (!fields.has(key)) fields.set(key, {
        value: "", valueAsNumber: 10, checked: false, disabled: false,
        textContent: "", innerHTML: "", className: "", tabIndex: 0,
        options: [{ textContent: "" }, { textContent: "" }, { textContent: "" }],
        dataset: {},
        checkValidity() { return true; },
        reportValidity() { return true; },
        querySelectorAll() { return []; },
        focus() {},
        scrollIntoView() {},
        setAttribute(k, v) { this[k] = v; },
        getAttribute(k) { return this[k] || ""; },
        removeAttribute(k) { delete this[k]; },
        classList: {
          _s: new Set(),
          toggle(c, force) {
            const on = force === undefined ? !this._s.has(c) : Boolean(force);
            if (on) this._s.add(c); else this._s.delete(c);
          },
          add(c) { this._s.add(c); },
          remove(c) { this._s.delete(c); },
          contains(c) { return this._s.has(c); },
        },
        addEventListener(name, fn) { this[name] = fn; },
      });
      return fields.get(key);
    };
    document.querySelector = (key) => getField(key);
    document.getElementById = (id) => getField("#" + id);
    document.querySelectorAll = () => [];
    toast = () => {};
"""


def check_async(body: str) -> None:
    run_js(
        DOM_MOCK
        + "\n(async () => {\n"
        + body
        + "\n})().catch(e => { console.error(e); process.exitCode = 1; });"
    )


def test_batch_signup_and_commerce_dom_panels_present():
    for elem_id in (
        "btn-batch-goto-signup",
        "rpa-sub-tabs",
        "rpa-tab-signup",
        "rpa-tab-studio",
        "batch-signup-panel",
        "signup-target-mode",
        "signup-max-per-ip",
        "signup-auto-clean-ip",
        "signup-gen-pass",
        "signup-flow-mode",
        "signup-url",
        "signup-email-sel",
        "signup-pass-sel",
        "signup-otp-sel",
        "signup-submit-sel",
        "btn-signup-check",
        "btn-signup-prepare",
        "btn-signup-save-wf",
        "btn-signup-run",
        "btn-signup-retry-failed",
        "btn-signup-export",
        "ai-sub-tabs",
        "ai-tab-commerce",
        "ai-commerce-panel",
        "comm-mode",
        "comm-target-url",
        "comm-persona-select",
        "btn-comm-collect",
        "btn-comm-export",
        "comm-items-tbody",
    ):
        assert HTML.count(f'id="{elem_id}"') == 1, f"Missing or duplicate #{elem_id}"

    assert 'data-batch="signup"' in HTML
    assert 'data-rparun="retry-failed"' in JS
    assert HTML.index('id="view-rpa"') < HTML.index('id="batch-signup-panel"') < HTML.index('id="studio-teach-panel"')


def test_batch_signup_flow_presets_prepare_compile_and_retry():
    check_async("""
        const calls = [];
        refreshAll = async () => {};
        api = async (path, opts = {}) => {
          calls.push([path, opts.method || "GET", opts.body]);
          if (path === "/rpa/batch-signup/prepare") {
            return {
              ok: true,
              applied: Boolean(opts.body.apply),
              summary: {
                total: 3, has_email_count: 3, has_email_api_count: 3,
                clean_proxy_count: 3, risky_or_missing_proxy_count: 0,
                missing_password_count: 0, proxies_bound_count: 2,
                passwords_generated_count: 3, fingerprints_rotated_count: 0,
              },
            };
          }
          if (path === "/rpa/batch-signup/compile") {
            return {
              ok: true,
              steps: [{ type: "goto", url: opts.body.signup_url }],
              workflow: { id: "wf-demo", name: opts.body.name },
              run: opts.body.run_now ? {
                id: "run-signup-1", workflow_id: "wf-demo", workflow_name: opts.body.name,
                status: "partial", profile_ids: opts.body.profile_ids,
                results: {
                  p1: { status: "succeeded", verification_status: "verified" },
                  p2: { status: "failed", verification_status: "failed" },
                },
              } : null,
            };
          }
          if (path === "/rpa/runs/run-signup-1/retry-failed") {
            return {
              ok: true,
              retried_count: 1,
              swapped_proxies: 1,
              run: {
                id: "run-signup-2", workflow_id: "wf-demo", status: "completed",
                profile_ids: ["p2"],
                results: { p2: { status: "succeeded", verification_status: "verified" } },
              },
            };
          }
          return { ok: true };
        };

        state.studioTargetIds = ["p1", "p2", "p3"];
        $("#signup-target-mode").value = "selected";
        $("#signup-max-per-ip").value = "3";
        $("#signup-auto-clean-ip").checked = true;
        $("#signup-gen-pass").checked = true;
        $("#signup-rotate-fp").checked = false;

        await runSignupPrepare(true);
        assert.deepEqual(calls.shift(), ["/rpa/batch-signup/prepare", "POST", {
          profile_ids: ["p1", "p2", "p3"],
          apply: true,
          auto_bind_clean_proxy: true,
          generate_missing_password: true,
          rotate_fingerprint: false,
          max_per_ip: 3,
        }]);
        assert.match($("#signup-prep-summary").textContent, /本次已自动绑定纯净 IP 2 个/);

        applySignupFlowPreset("otp");
        assert.equal($("#signup-send-field").classList.contains("hidden"), false);
        assert.equal($("#signup-otp-field").classList.contains("hidden"), false);
        applySignupFlowPreset("link");
        assert.equal($("#signup-send-field").classList.contains("hidden"), true);
        assert.equal($("#signup-otp-field").classList.contains("hidden"), true);
        applySignupFlowPreset("otp");

        $("#signup-wf-name").value = "站点批量入驻";
        $("#signup-url").value = "https://portal.example.org/register";
        $("#signup-concurrency").value = "4";
        $("#signup-silent").checked = true;
        $("#signup-auto-stop").checked = true;

        await submitBatchSignup(true);
        const [compilePath, compileVerb, compileBody] = calls.shift();
        assert.equal(compilePath, "/rpa/batch-signup/compile");
        assert.equal(compileVerb, "POST");
        assert.equal(compileBody.run_now, true);
        assert.equal(compileBody.flow_mode, "otp");
        assert.deepEqual(compileBody.profile_ids, ["p1", "p2", "p3"]);
        assert.equal(state.signupLastRunId, "run-signup-1");
        assert.equal($("#btn-signup-retry-failed").disabled, false);

        await retryFailedRun(state.signupLastRunId);
        const [retryPath, retryVerb, retryBody] = calls.shift();
        assert.equal(retryPath, "/rpa/runs/run-signup-1/retry-failed");
        assert.equal(retryVerb, "POST");
        assert.equal(retryBody.swap_clean_proxy, true);
        assert.equal(state.signupLastRunId, "run-signup-2");
        assert.equal($("#btn-signup-retry-failed").disabled, true);
    """)


def test_commerce_matrix_loader_and_oss_docs_zero_leak():
    check_async("""
        api = async (path) => {
          if (path.startsWith("/commerce/items?")) {
            return {
              ok: true,
              total: 1,
              items: [{
                id: "cm-1",
                kind: "lead",
                platform: "Amazon",
                title: "Wholesale inquiry",
                content_snippet: "Looking for bulk quote",
                intent_tier: "high",
                intent_score: 90,
                status: "new",
                ai_outreach_draft: "Hello, here is our catalog.",
              }],
            };
          }
          if (path === "/commerce/overview") {
            return {
              ok: true,
              counts: { products: 4, leads: 7, high_intent: 3, contacted: 2, active_throttled_profiles: 0 },
              personas: [{ id: "p-b2b", name: "跨境选品顾问" }],
            };
          }
          if (path === "/commerce/personas") {
            return { ok: true, personas: [{ id: "p-b2b", name: "跨境选品顾问" }] };
          }
          return { ok: true };
        };
        await loadCommerce(0, true);
        assert.equal($("#comm-stat-products").textContent, "4");
        assert.equal($("#comm-stat-leads").textContent, "7");
        assert.equal($("#comm-stat-high").textContent, "3");
        assert.match($("#comm-items-tbody").innerHTML, /Wholesale inquiry/);
        assert.equal($("#btn-comm-collect").disabled, false);
    """)

    for rel in ("LICENSE", ".gitignore", "README.md", "docs/AI_GUIDE.md"):
        p = ROOT / rel
        assert p.is_file(), f"Missing {rel}"
        content = p.read_text(encoding="utf-8")
        assert not re.search(
            r"[A-Za-z]:[\\/]+Users[\\/]+|dpapi:[A-Za-z0-9+/=]{16,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}",
            content,
            re.IGNORECASE,
        ), f"Sensitive string found in {rel}"
