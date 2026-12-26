"""Offline startup warning, also available from the authenticated local API."""

from html import escape
from urllib.parse import quote

import aiohttp
from aiohttp import web

CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


def render(name: str, warning: str) -> str:
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{CSP}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>网络诊断 · FPBrowser</title>
<style>
:root{{color-scheme:light;--blue:light-dark(#1858D7,#93B9FF);--amber:light-dark(#974809,#FFC67C);
--line:light-dark(#E6ECF5,#2A3445);--soft:light-dark(#F6F8FC,#202836)}}
@media (prefers-color-scheme: dark){{:root{{color-scheme:dark}}}}
:root[data-theme="light"]{{color-scheme:light}}
:root[data-theme="dark"]{{color-scheme:dark}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px 14px;
background:light-dark(#EDF2FA,#0F131A);color:light-dark(#17243C,#EDF3FF);
font:15px/1.7 "Segoe UI","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}}
main{{width:100%;max-width:660px;border-radius:16px;border:1px solid var(--line);
background:light-dark(#FFFFFF,#171C26);box-shadow:0 12px 36px #182E5410;overflow-wrap:anywhere;overflow:hidden}}
header,section{{padding:clamp(18px,4vw,30px)}}
header{{display:flex;align-items:center;gap:16px;background:light-dark(#FFF6E7,#392A1A);color:var(--amber)}}
header:before{{content:"!";flex:none;text-align:center;font:bold 28px/46px "Segoe UI",sans-serif;
width:46px;border-radius:50%;background:light-dark(#FFDFAD,#5C3C1E)}}
h1{{font-size:clamp(19px,4vw,23px);line-height:1.4;margin:4px 0 0}}
strong{{display:block;border-radius:10px;background:var(--soft);border:1px solid var(--line);
border-left:3px solid #E98D29;padding:12px 16px;font-size:14px}}
p{{margin:18px 0}}ol{{list-style:none;margin:0;padding:0;counter-reset:step}}
li{{display:flex;gap:12px;margin-top:14px}}
li:before{{counter-increment:step;content:counter(step);flex:none;width:26px;height:26px;text-align:center;
border-radius:50%;background:light-dark(#ECF3FF,#203456);color:var(--blue);font:bold 14px/26px "Segoe UI",sans-serif}}
</style></head><body><main>
<header><div><small>FPBrowser · 启动时网络诊断</small>
<h1>{escape(name)} 的代理暂时不可用</h1></div></header>
<section><strong>{escape(warning)}</strong>
<p>浏览器已启动，未自动切换到直连。请回到主面板，关闭这个环境，点击「编辑」进入代理配置。</p>
<ol><li>检查代理池中的节点和账号有效期，或更换可用代理。</li>
<li>如果本机 Clash 已启动并监听 1080，可点「填入本机代理」；不需要代理时可选择「直连」。</li>
<li>保存并重开环境。切换代理或直连会改变出口 IP。</li></ol>
</section></main></body></html>"""


async def handle_network_diagnostic(request: web.Request) -> web.Response:
    from . import context

    rb = context.get_manager(request.app).get_running(request.query.get("profile_id", ""))
    if not rb or not rb.proxy_warning:
        raise web.HTTPNotFound()
    page = render(rb.profile.name, rb.proxy_warning)
    theme = request.query.get("theme")
    if theme in ("light", "dark"):
        page = page.replace('<html lang="zh-CN">', f'<html lang="zh-CN" data-theme="{theme}">', 1)
    return web.Response(
        text=page, content_type="text/html",
        headers={"Content-Security-Policy": CSP + "; frame-ancestors 'none'",
                 "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


async def open_diagnostic(ws_url: str, name: str, warning: str) -> None:
    # A standalone manager may not own an HTTP listener. Avoid embedding a
    # service token in the URL or making a profile-specific API route public.
    url = "data:text/html;charset=utf-8," + quote(render(name, warning), safe="")
    async with aiohttp.ClientSession(trust_env=False) as session:
        async with session.ws_connect(ws_url) as ws:
            await ws.send_json({"id": 1, "method": "Target.createTarget", "params": {"url": url}})
            result = await ws.receive_json()
            if not result.get("result", {}).get("targetId"):
                raise RuntimeError("Unable to display network diagnostic")
