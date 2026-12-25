import hashlib
import json
import os
from html import escape

from fastapi import FastAPI, Response, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, FileResponse

import database
import identicon
from security import (
    get_client_ip,
    is_image_rate_limited,
    is_lookup_blocked,
    is_rate_limited,
    not_found_budget_used,
    record_unknown_name,
)
from formatting import (
    BASE_URL,
    get_request_base_url,
    rewrite_invite_link,
    generate_qr_data_uri,
    to_official_invite_link,
    to_openpgp4fpr_link,
    validate_username_format,
)

# No API schema pages: they would answer ahead of /{username}
app = FastAPI(title="Delta Chat Username Service", docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/favicon.ico")
def get_favicon():
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    fav_path = os.path.join(base_dir, "favicon.ico")
    if os.path.exists(fav_path):
        return FileResponse(fav_path, media_type="image/x-icon")
    icon_path = os.path.join(base_dir, "icon.png")
    if os.path.exists(icon_path):
        return FileResponse(icon_path, media_type="image/png")
    return Response(status_code=404)


@app.get("/", response_class=HTMLResponse)
def get_index_page(request: Request):
    client_ip = get_client_ip(request)
    if is_rate_limited(client_ip):
        return HTMLResponse(
            content="""<!DOCTYPE html><html><head><title>429 Too Many Requests</title></head><body style="background:#0f172a;color:#f8fafc;font-family:sans-serif;text-align:center;padding:50px;"><h1>429 - Too Many Requests</h1><p>Please wait a minute before trying again.</p></body></html>""",
            status_code=429,
            headers={"Retry-After": "60"}
        )

    base_url = database.get_config("base_url") or BASE_URL
    bot_invite = database.get_config("bot_invite_url") or ""
    bot_addr = database.get_config("bot_addr") or ""

    qr_img = generate_qr_data_uri(bot_invite) if bot_invite else ""

    qr_html = ""
    if qr_img:
        qr_html = f'''
        <div class="qr-container">
            <img src="{qr_img}" alt="Delta Chat Bot QR Code" class="qr-code">
            <a href="{escape(bot_invite)}" class="btn-primary">💬 Start Chat in Delta Chat</a>
        </div>
        '''
    elif bot_invite:
        qr_html = f'''
        <div class="qr-container">
            <a href="{escape(bot_invite)}" class="btn-primary">💬 Start Chat in Delta Chat</a>
        </div>
        '''
    elif bot_addr:
        qr_html = f'''
        <div class="qr-container">
            <p>Send an email/message in Delta Chat to: <code>{escape(bot_addr)}</code></p>
        </div>
        '''

    total_usernames = database.get_username_count()

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Delta Chat Username & Short Link Service</title>
    <link rel="icon" type="image/x-icon" href="/favicon.ico">
    <style>
        :root {{
            --bg-color: #0f172a;
            --card-bg: rgba(30, 41, 59, 0.7);
            --border-color: rgba(255, 255, 255, 0.1);
            --text-primary: #f8fafc;
            --text-secondary: #94a3b8;
            --accent-color: #38bdf8;
            --accent-hover: #0284c7;
            --code-bg: #020617;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            background: linear-gradient(135deg, #0f172a 0%, #1e1b4b 100%);
            color: var(--text-primary);
            min-height: 100vh;
            display: flex;
            justify-content: center;
            align-items: center;
            padding: 20px;
        }}
        .container {{
            max-width: 800px;
            width: 100%;
            background: var(--card-bg);
            backdrop-filter: blur(16px);
            border: 1px solid var(--border-color);
            border-radius: 24px;
            padding: 40px;
            box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.5);
        }}
        header {{ text-align: center; margin-bottom: 30px; }}
        h1 {{ font-size: 2rem; margin-bottom: 10px; color: var(--text-primary); }}
        p.subtitle {{ color: var(--text-secondary); font-size: 1.1rem; }}
        .badge {{
            display: inline-block;
            background: rgba(56, 189, 248, 0.15);
            color: var(--accent-color);
            padding: 4px 12px;
            border-radius: 9999px;
            font-size: 0.875rem;
            margin-top: 10px;
        }}
        .qr-container {{
            display: flex;
            flex-direction: column;
            align-items: center;
            margin: 25px 0;
            padding: 20px;
            background: rgba(15, 23, 42, 0.4);
            border-radius: 16px;
            border: 1px solid var(--border-color);
        }}
        .qr-code {{
            width: 180px;
            height: 180px;
            border-radius: 12px;
            margin-bottom: 15px;
            box-shadow: 0 10px 15px -3px rgba(0,0,0,0.3);
        }}
        .btn-primary {{
            display: inline-block;
            background: var(--accent-color);
            color: #0f172a;
            font-weight: 600;
            padding: 12px 24px;
            border-radius: 12px;
            text-decoration: none;
            transition: all 0.2s ease;
        }}
        .btn-primary:hover {{
            background: var(--accent-hover);
            color: #ffffff;
            transform: translateY(-2px);
        }}
        .section-title {{
            font-size: 1.25rem;
            margin: 30px 0 15px 0;
            border-bottom: 1px solid var(--border-color);
            padding-bottom: 8px;
        }}
        .commands-grid {{
            display: grid;
            grid-template-columns: 1fr;
            gap: 12px;
        }}
        .command-card {{
            background: rgba(15, 23, 42, 0.5);
            border: 1px solid var(--border-color);
            border-radius: 12px;
            padding: 16px;
        }}
        .command-name {{
            font-family: monospace;
            font-size: 1rem;
            color: var(--accent-color);
            margin-bottom: 4px;
        }}
        .command-desc {{
            color: var(--text-secondary);
            font-size: 0.95rem;
        }}
        footer {{
            text-align: center;
            margin-top: 35px;
            font-size: 0.875rem;
            color: var(--text-secondary);
        }}
        footer a {{ color: var(--accent-color); text-decoration: none; }}
        code {{
            background: var(--code-bg);
            padding: 2px 6px;
            border-radius: 4px;
            font-family: monospace;
            color: #e2e8f0;
        }}
    </style>
</head>
<body>
    <div class="container">
        <header>
            <h1>🔗 Delta Chat Username Service</h1>
            <p class="subtitle">Short custom invite links for Delta Chat users and group chats</p>
            <span class="badge">Active Registered Usernames: {total_usernames}</span>
        </header>

        {qr_html}

        <h2 class="section-title">⚡️ How It Works</h2>
        <div class="commands-grid">
            <div class="command-card">
                <div class="command-name">/username [name]</div>
                <div class="command-desc">View your registered username, or look up direct Delta Chat invite link for any username.</div>
            </div>
            <div class="command-card">
                <div class="command-name">/link myname [link]</div>
                <div class="command-desc">Claim or update custom username (min 3 characters).
                <br>• <strong>Private Chat:</strong> Send <code>/link myname https://i.delta.chat/#...</code>
                <br>• <strong>Group Chat:</strong> Send <code>/link myname</code> to auto-generate group invite link.
                </div>
            </div>
            <div class="command-card">
                <div class="command-name">/unlink</div>
                <div class="command-desc">Unlink the current registered username from this chat.</div>
            </div>
        </div>

        <footer>
            Powered by <a href="https://github.com/mrgluek/deltachat_username" target="_blank">Delta Chat Username Bot</a> (<a href="https://git.gluek.info/gluek/deltachat_username" target="_blank">Mirror</a>)
        </footer>
    </div>
</body>
</html>
"""
    return HTMLResponse(content=html, status_code=200)


@app.get("/health")
def health_check():
    return {"status": "ok", "usernames_claimed": database.get_username_count()}


@app.get("/api/username/{username}")
def api_username_lookup(username: str, request: Request):
    """Look up a username for other bots (e.g. Bouncer Bot's @mentions): the name,
    whether it is a person, group or channel, the short link and the invite link
    on i.delta.chat (the same one /username sends), which Delta Chat apps open directly.

    Only verified claims are answered (the link carries the claimant's own key, was made by the bot
    for the group, or was set by the admin); an unverified one is "not_found" here, as the name,
    address and type in it are whatever the claimant typed. The invite link holds the owner's
    address (`a=`) and relays, as every Delta Chat invite link does."""
    client_ip = get_client_ip(request)
    if is_lookup_blocked(client_ip) or is_rate_limited(client_ip):
        return JSONResponse({"error": "rate_limited"}, status_code=429, headers={"Retry-After": "60"})

    clean_username = username.strip().lower()
    claim = database.get_username_claim(clean_username)
    if not claim or not claim.get("invite_link") or not claim.get("verified"):
        _count_unknown_name(client_ip, clean_username)
        if not_found_budget_used():
            return JSONResponse({"error": "rate_limited"}, status_code=429, headers={"Retry-After": "60"})
        return JSONResponse({"error": "not_found"}, status_code=404)

    metadata = identicon.parse_invite_metadata(claim["invite_link"], claim.get("linked_at") or "", claim.get("updated_at") or "", verified=bool(claim.get("verified")))
    base_url = (database.get_config("base_url") or BASE_URL).rstrip("/")
    return {
        "username": clean_username,
        "type": metadata.get("target_type") or "contact",
        "arcanechat_only": bool(metadata.get("arcanechat_only")),
        "display_name": metadata.get("display_name") or "",
        "url": f"{base_url}/{clean_username}",
        "invite_link": to_official_invite_link(metadata.get("canonical_link") or claim["invite_link"]),
    }


@app.get("/{username}")
@app.get("/{username}/")
def redirect_username(username: str, request: Request):
    clean_username = username.strip("/").strip().lower()

    # Rate Limit Check (10 requests per minute per IP)
    client_ip = get_client_ip(request)
    if is_lookup_blocked(client_ip) or is_rate_limited(client_ip):
        html = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>429 - Too Many Requests</title>
    <style>
        body {
            background: #0f172a; color: #f8fafc;
            font-family: system-ui, sans-serif;
            display: flex; justify-content: center; align-items: center;
            height: 100vh; margin: 0; text-align: center;
        }
        .card {
            background: rgba(30, 41, 59, 0.8); padding: 40px; border-radius: 20px;
            border: 1px solid rgba(255,255,255,0.1); max-width: 450px;
        }
        h1 { font-size: 3rem; margin-bottom: 10px; color: #f59e0b; }
        p { color: #94a3b8; font-size: 1.1rem; margin-bottom: 20px; }
        a { color: #38bdf8; text-decoration: none; font-weight: 600; }
    </style>
</head>
<body>
    <div class="card">
        <h1>429</h1>
        <p>Too many requests. Please wait a minute before trying again.</p>
        <a href="/">Go to Homepage</a>
    </div>
</body>
</html>
"""
        return HTMLResponse(content=html, status_code=429, headers={"Retry-After": "60"})

    claim = database.get_username_claim(clean_username)

    if claim and claim.get("invite_link"):
        target_link = rewrite_invite_link(claim["invite_link"])
        base_url = get_request_base_url(request)
        metadata = identicon.parse_invite_metadata(claim["invite_link"], claim.get("linked_at") or "", claim.get("updated_at") or "", verified=bool(claim.get("verified")))

        title_name = metadata.get("display_name") or clean_username
        og_title = f"{title_name} (@{clean_username}) • Delta Chat"
        fp_l1, fp_l2 = metadata.get("formatted_fp", ("", ""))
        arcanechat_only = bool(metadata.get("arcanechat_only"))
        if metadata.get("target_type") == "group":
            target_desc = f"👥 Group: {metadata.get('display_name')}"
            if arcanechat_only:
                target_desc += " (ArcaneChat only)"
        elif metadata.get("target_type") == "channel":
            target_desc = f"📢 Channel: {metadata.get('display_name')}"
        else:
            target_desc = f"📧 {metadata.get('email') or 'Delta Chat User'}"

        og_desc = (
            f"{target_desc} • "
            f"🔐 FP: {fp_l1} • "
            f"🛡️ {metadata.get('emoji_hash')} • "
            f"📅 Linked: {metadata.get('relative_time')}"
        )
        if metadata.get("updated_time"):
            og_desc += f" • 🔄 Updated: {metadata['updated_time']}"
        og_img = f"{base_url}/{clean_username}/og.png"

        # Everything below comes from the stored invite link, the URL path or request headers,
        # so it is HTML-escaped before it goes into the page (stored/reflected XSS otherwise)
        og_title = escape(og_title)
        og_desc = escape(og_desc)
        og_img = escape(og_img)
        page_url = escape(f"{base_url}/{clean_username}")
        title_name = escape(title_name)
        username_html = escape(clean_username)
        relative_time = escape(metadata.get("relative_time") or "")
        updated_html = (
            f"<p>Updated {escape(metadata['updated_time'])}</p>" if metadata.get("updated_time") else ""
        )
        if not metadata.get("verified"):
            updated_html += "<p>Not verified: the name, address and key were not checked against each other.</p>"
        emoji_hash = escape(metadata.get("emoji_hash") or "")
        fp_l1, fp_l2 = escape(fp_l1), escape(fp_l2)

        # ArcaneChat admin groups must not auto-redirect: Delta Chat would open a 1:1 chat instead.
        # The button uses the openpgp4fpr: scheme, which opens the installed ArcaneChat app directly.
        if arcanechat_only:
            button_link = escape(to_openpgp4fpr_link(target_link))
            redirect_script = ""
            notice_html = (
                '<p class="notice">⚠️ This is an ArcaneChat admin group. It opens only in ArcaneChat '
                '&mdash; Delta Chat would open a 1:1 chat with the inviter instead. '
                '<a href="https://arcanechat.me">arcanechat.me</a></p>'
            )
            button_text = "💬 Open in ArcaneChat"
        else:
            button_link = escape(target_link)
            # json.dumps makes a JS string literal; "<" is escaped so "</script>" can't end the tag
            js_link = json.dumps(target_link).replace("<", "\\u003c")
            redirect_script = f'''<script>
        if (!window.location.search.includes("preview=1")) {{
            window.location.replace({js_link});
        }}
    </script>'''
            notice_html = ""
            button_text = "💬 Open in Delta Chat"

        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{og_title}</title>
    <!-- OpenGraph / Facebook / Telegram / Discord / WebPreview -->
    <meta property="og:type" content="website">
    <meta property="og:site_name" content="Delta Chat Username Service">
    <meta property="og:title" content="{og_title}">
    <meta property="og:description" content="{og_desc}">
    <meta property="og:image" content="{og_img}">
    <meta property="og:image:width" content="1200">
    <meta property="og:image:height" content="630">
    <meta property="og:image:type" content="image/png">
    <meta property="og:url" content="{page_url}">
    <!-- Twitter Card -->
    <meta name="twitter:card" content="summary_large_image">
    <meta name="twitter:title" content="{og_title}">
    <meta name="twitter:description" content="{og_desc}">
    <meta name="twitter:image" content="{og_img}">
    <link rel="icon" type="image/x-icon" href="/favicon.ico">
    {redirect_script}
    <style>
        body {{
            background: #0f172a; color: #f8fafc;
            font-family: system-ui, sans-serif;
            display: flex; justify-content: center; align-items: center;
            min-height: 100vh; margin: 0; padding: 20px;
        }}
        .card {{
            background: rgba(30, 41, 59, 0.85); backdrop-filter: blur(16px);
            border: 1px solid rgba(255,255,255,0.1); border-radius: 24px;
            padding: 35px; max-width: 500px; width: 100%; text-align: center;
            box-shadow: 0 20px 40px rgba(0,0,0,0.5);
        }}
        h1 {{ font-size: 1.8rem; margin-bottom: 6px; }}
        p.sub {{ color: #38bdf8; font-weight: 600; margin-bottom: 20px; }}
        .fp {{ font-family: monospace; background: #020617; padding: 12px; border-radius: 10px; font-size: 0.9rem; color: #38bdf8; margin: 15px 0; word-break: break-all; }}
        .notice {{ background: rgba(245, 158, 11, 0.12); border: 1px solid rgba(245, 158, 11, 0.4); color: #fbbf24; padding: 12px; border-radius: 10px; font-size: 0.9rem; }}
        .notice a {{ color: #38bdf8; }}
        .btn {{ display: inline-block; background: #38bdf8; color: #0f172a; padding: 12px 24px; border-radius: 12px; text-decoration: none; font-weight: bold; margin-top: 20px; }}
    </style>
</head>
<body>
    <div class="card">
        <h1>{title_name}</h1>
        <p class="sub">@{username_html}</p>
        <p>Linked {relative_time}</p>
        {updated_html}
        <div class="fp">{fp_l1}<br>{fp_l2}</div>
        <p style="font-size: 1.5rem; margin: 10px 0;">{emoji_hash}</p>
        {notice_html}
        <a href="{button_link}" class="btn">{button_text}</a>
    </div>
</body>
</html>
"""
        return HTMLResponse(content=html, status_code=200)

    _count_unknown_name(client_ip, clean_username)
    if not_found_budget_used():
        return HTMLResponse(
            content="""<!DOCTYPE html><html><head><title>429 Too Many Requests</title></head><body style="background:#0f172a;color:#f8fafc;font-family:sans-serif;text-align:center;padding:50px;"><h1>429 - Too Many Requests</h1><p>Please wait a minute before trying again.</p></body></html>""",
            status_code=429,
            headers={"Retry-After": "60"},
        )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>404 - Username Not Found</title>
    <style>
        body {{
            background: #0f172a; color: #f8fafc;
            font-family: system-ui, sans-serif;
            display: flex; justify-content: center; align-items: center;
            height: 100vh; margin: 0; text-align: center;
        }}
        .card {{
            background: rgba(30, 41, 59, 0.8); padding: 40px; border-radius: 20px;
            border: 1px solid rgba(255,255,255,0.1); max-width: 450px;
        }}
        h1 {{ font-size: 3rem; margin-bottom: 10px; color: #ef4444; }}
        p {{ color: #94a3b8; font-size: 1.1rem; margin-bottom: 20px; }}
        a {{ color: #38bdf8; text-decoration: none; font-weight: 600; }}
    </style>
</head>
<body>
    <div class="card">
        <h1>404</h1>
        <p>The username <code>{escape(clean_username)}</code> is not registered or has no active invite link.</p>
        <a href="/">Go to Homepage</a>
    </div>
</body>
</html>
"""
    return HTMLResponse(content=html, status_code=404)


def _count_unknown_name(client_ip: str, name: str) -> None:
    # a name that can't be registered (favicon.png, wp-login.php) says nothing about which names exist
    if validate_username_format(name)[0]:
        record_unknown_name(client_ip)


def _image_gate_after_limit(claim, client_ip: str, name: str):
    """404 for an unknown name (counted against the unknown-name budgets, then 429), else None."""
    if not claim or not claim.get("invite_link"):
        _count_unknown_name(client_ip, name)
        if not_found_budget_used():
            return Response(status_code=429, headers={"Retry-After": "60"})
        return Response(status_code=404)
    return None


def _cacheable_image(request: Request, body: bytes, media_type: str):
    """The image with an ETag: a crawler or browser that has it gets 304 and no body."""
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    headers = {"Cache-Control": "public, max-age=86400, stale-while-revalidate=3600", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type=media_type, headers=headers)


@app.get("/{username}/og.png")
def get_username_og_png(username: str, request: Request):
    client_ip = get_client_ip(request)
    if is_lookup_blocked(client_ip) or is_image_rate_limited(client_ip):
        return Response(status_code=429, headers={"Retry-After": "60"})
    clean_username = username.strip().lower()
    claim = database.get_username_claim(clean_username)
    gate = _image_gate_after_limit(claim, client_ip, clean_username)
    if gate is not None:
        return gate

    base_url = get_request_base_url(request)
    metadata = identicon.parse_invite_metadata(claim["invite_link"], claim.get("linked_at") or "", claim.get("updated_at") or "", verified=bool(claim.get("verified")))
    png_bytes = identicon.generate_og_png_bytes(clean_username, metadata, base_url=base_url)
    if not png_bytes:
        return Response(status_code=500)

    return _cacheable_image(request, png_bytes, "image/png")


@app.get("/{username}/og.svg")
@app.get("/{username}/avatar.svg")
def get_username_avatar_svg(username: str, request: Request):
    client_ip = get_client_ip(request)
    if is_lookup_blocked(client_ip) or is_image_rate_limited(client_ip):
        return Response(status_code=429, headers={"Retry-After": "60"})
    clean_username = username.strip().lower()
    claim = database.get_username_claim(clean_username)
    gate = _image_gate_after_limit(claim, client_ip, clean_username)
    if gate is not None:
        return gate

    base_url = get_request_base_url(request)
    metadata = identicon.parse_invite_metadata(claim["invite_link"], claim.get("linked_at") or "", claim.get("updated_at") or "", verified=bool(claim.get("verified")))
    svg_text = identicon.generate_svg_card(clean_username, metadata, base_url=base_url)

    return _cacheable_image(request, svg_text.encode("utf-8"), "image/svg+xml")


@app.get("/{username}/card", response_class=HTMLResponse)
def get_username_card_page(username: str, request: Request):
    client_ip = get_client_ip(request)
    if is_lookup_blocked(client_ip) or is_rate_limited(client_ip):
        return HTMLResponse(
            content="""<!DOCTYPE html><html><head><title>429 Too Many Requests</title></head><body style="background:#0f172a;color:#f8fafc;font-family:sans-serif;text-align:center;padding:50px;"><h1>429 - Too Many Requests</h1><p>Please wait a minute before trying again.</p></body></html>""",
            status_code=429,
            headers={"Retry-After": "60"}
        )

    clean_username = username.strip().lower()
    claim = database.get_username_claim(clean_username)
    gate = _image_gate_after_limit(claim, client_ip, clean_username)
    if gate is not None:
        return gate

    base_url = get_request_base_url(request)
    target_link = rewrite_invite_link(claim["invite_link"])
    metadata = identicon.parse_invite_metadata(claim["invite_link"], claim.get("linked_at") or "", claim.get("updated_at") or "", verified=bool(claim.get("verified")))
    qr_img = generate_qr_data_uri(target_link)

    updated_badge = (
        f'<span class="badge">Updated: {escape(metadata["updated_time"])}</span>'
        if metadata.get("updated_time") else ""
    )
    if not metadata.get("verified"):
        updated_badge += '<span class="badge">Not verified</span>'
    title_name = escape(metadata.get("display_name") or clean_username)
    line1, line2 = (escape(v) for v in metadata.get("formatted_fp", ("", "")))
    username_html = escape(clean_username)
    base_html = escape(base_url)
    if metadata.get("arcanechat_only"):
        button_link = escape(to_openpgp4fpr_link(target_link))
        button_text = "💬 Open in ArcaneChat"
    else:
        button_link = escape(target_link)
        button_text = "💬 Start Chat in Delta Chat"

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title_name} (@{username_html}) • Delta Chat</title>
    <link rel="icon" type="image/x-icon" href="/favicon.ico">
    <meta property="og:title" content="{title_name} (@{username_html}) • Delta Chat">
    <meta property="og:image" content="{base_html}/{username_html}/og.png">
    <style>
        body {{
            background: linear-gradient(135deg, #0f172a 0%, #1e1b4b 100%);
            color: #f8fafc; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            min-height: 100vh; display: flex; justify-content: center; align-items: center;
            padding: 20px; box-sizing: border-box;
        }}
        .card {{
            background: rgba(30, 41, 59, 0.75); backdrop-filter: blur(16px);
            border: 1px solid rgba(255, 255, 255, 0.1); border-radius: 24px;
            padding: 40px; max-width: 540px; width: 100%; text-align: center;
            box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.5);
        }}
        .avatar {{ width: 120px; height: 120px; border-radius: 20px; margin-bottom: 15px; border: 1px solid rgba(255,255,255,0.1); }}
        h1 {{ font-size: 2rem; margin-bottom: 4px; }}
        .username {{ color: #38bdf8; font-size: 1.2rem; font-weight: 600; margin-bottom: 15px; }}
        .badge {{ display: inline-block; background: rgba(56, 189, 248, 0.15); color: #38bdf8; padding: 4px 14px; border-radius: 999px; font-size: 0.875rem; margin-bottom: 20px; }}
        .info-box {{ background: rgba(15, 23, 42, 0.6); border: 1px solid rgba(255,255,255,0.06); border-radius: 14px; padding: 16px; margin: 15px 0; text-align: left; }}
        .info-label {{ font-size: 0.8rem; font-weight: bold; color: #94a3b8; margin-bottom: 4px; text-transform: uppercase; }}
        .fp-text {{ font-family: monospace; font-size: 0.95rem; color: #38bdf8; letter-spacing: 1px; word-break: break-all; }}
        .qr-box {{ margin: 20px 0; }}
        .qr-code {{ width: 160px; height: 160px; border-radius: 12px; }}
        .btn {{ display: block; background: #38bdf8; color: #0f172a; padding: 14px 20px; border-radius: 12px; font-weight: 600; text-decoration: none; font-size: 1.05rem; transition: 0.2s; }}
        .btn:hover {{ background: #0284c7; color: white; }}
    </style>
</head>
<body>
    <div class="card">
        <img src="/{username_html}/og.svg" alt="Identicon" class="avatar">
        <h1>{title_name}</h1>
        <div class="username">@{username_html}</div>
        <span class="badge">Linked: {escape(metadata.get('relative_time') or '')}</span>
        {updated_badge}

        <div class="info-box">
            <div class="info-label">Email</div>
            <div><code>{escape(metadata.get('email') or 'Not specified')}</code></div>
        </div>

        <div class="info-box">
            <div class="info-label">Cryptographic Fingerprint</div>
            <div class="fp-text">{line1}<br>{line2}</div>
        </div>

        <div class="info-box" style="text-align: center;">
            <div class="info-label">Visual Key Badge</div>
            <div style="font-size: 1.6rem; margin-top: 4px;">{escape(metadata.get('emoji_hash') or '')}</div>
        </div>

        {f'<div class="qr-box"><img src="{qr_img}" class="qr-code"></div>' if qr_img else ''}

        <a href="{button_link}" class="btn">{button_text}</a>
    </div>
</body>
</html>
"""
    return HTMLResponse(content=html, status_code=200)
