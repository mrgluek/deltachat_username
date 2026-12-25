#!/usr/bin/env python3
import io
import os
import sys
import threading
import time

import uvicorn

import contact_sync
import database
import dc_fingerprint
from web.routes import app
from security import (
    RATE_LIMIT_REQUESTS,
    RATE_LIMIT_WINDOW,
    get_client_ip,
    is_rate_limited,
    clear_rate_limits,
    prune_rate_limits,
)
from formatting import (
    BASE_URL,
    get_request_base_url,
    format_username_card_text,
    get_invite_base_url,
    rewrite_invite_link,
    validate_username_format,
    validate_invite_link,
    extract_invite_link,
    generate_qr_data_uri,
)
from dc_helpers import (
    configure_bot_profile,
    setup_custom_command_parser,
    is_group_chat,
    _is_private_chat,
    _is_dc_admin,
    _get_contact_fingerprint,
    _dc_send_msg_with_stats,
    prune_command_limits,
)

try:
    import qrcode
except ImportError:
    qrcode = None

from commands import (
    VERSION,
    dc_cli,
    get_help_text,
    help_command,
    donate_command,
    initadmin_command,
    username_command,
    link_command,
    unlink_command,
    names_command,
    verify_command,
    on_new_message,
    url_command,
    inviteurl_command,
    stats_command,
    transports_command,
    addtransport_command,
    rmtransport_command,
    setprimary_command,
    resilient_command,
)


# --- LIFECYCLE HOOKS ---


def run_fastapi(host: str = "0.0.0.0", port: int = 8080):
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="info",
        # Forwarding headers are read by security.get_client_ip() and formatting.get_request_base_url(),
        # and only from trusted peers (TRUSTED_PROXIES); uvicorn must not rewrite the peer from them
        proxy_headers=False,
    )


def ensure_configured_account(bot, args) -> None:
    """On `serve` without a configured account, let the core create one on a relay it picks.

    init_transports (core 2.62+) with no QR code probes the core's built-in chatmail relay list,
    configures the fastest one and later adds further relays in the background, so a new bot needs
    no `init` step. An explicit `bot.py init <addr|DCACCOUNT:...>` still works and takes precedence."""
    if getattr(getattr(args, "cmd", None), "__name__", "") != "_serve_cmd":
        return
    accids = [args.account] if getattr(args, "account", None) else bot.rpc.get_all_account_ids()
    if any(bot.rpc.is_configured(a) for a in accids):
        return
    accid = accids[0] if accids else bot.rpc.add_account()
    bot.logger.info("No configured account: creating one on a chatmail relay chosen by the core...")
    try:
        bot.rpc.set_config(accid, "bot", "1")
        bot.rpc.init_transports(accid, None)
        addr = dc_fingerprint.get_self_addr(bot.rpc, accid)
        bot.logger.info(f"Account created: {addr}")
    except Exception as e:
        # serve then exits with "no configured accounts" and the container restart retries
        bot.logger.error(f"Automatic account creation failed: {e}")


@dc_cli.on_init
def on_init(bot, args):
    ensure_configured_account(bot, args)

    port = int(os.getenv("PORT", "8080"))
    web_thread = threading.Thread(target=run_fastapi, kwargs={"port": port}, daemon=True)
    web_thread.start()

    accounts = bot.rpc.get_all_account_ids()
    for accid in accounts:
        configure_bot_profile(bot, accid)


@dc_cli.on_start
def on_start(bot, _args):
    database.enable_config_cache()
    setup_custom_command_parser(bot, ["user", "usernamebot"])
    bot.logger.info(f"🚀 Delta Chat Username Bot v{VERSION} is now fully running. Waiting for events...")

    def _bg_cleanup_worker():
        while True:
            try:
                time.sleep(60)
                database.flush_transport_stats()
                database.cleanup_old_records()
                prune_rate_limits()
                prune_command_limits()
            except Exception as e:
                bot.logger.error(f"Error in background cleanup worker: {e}")

    threading.Thread(target=_bg_cleanup_worker, daemon=True).start()

    def _bg_contact_sync_worker():
        # Relay changes arrive as core keyupdates that fire no message event,
        # so personal links are re-checked against the core's contact data periodically
        time.sleep(120)
        while True:
            try:
                for accid in bot.rpc.get_all_account_ids():
                    changed = contact_sync.sync_all_claims(bot, accid)
                    if changed:
                        bot.logger.info(f"Contact sync: {changed} invite link(s) updated")
            except Exception as e:
                bot.logger.error(f"Error in contact sync worker: {e}")
            time.sleep(contact_sync.SYNC_INTERVAL_SECONDS)

    threading.Thread(target=_bg_contact_sync_worker, daemon=True).start()

    accounts = bot.rpc.get_all_account_ids()
    if accounts:
        accid = accounts[0]
        configure_bot_profile(bot, accid)

        admin_email = database.get_admin_email()
        admin_fp = database.get_admin_fingerprint()
        if admin_email:
            fp_suffix = f" ({admin_fp[-8:].upper()})" if admin_fp else ""
            print(f"👑 Bot Administrator: {admin_email}{fp_suffix}")

        try:
            addr = dc_fingerprint.get_self_addr(bot.rpc, accid)
            if addr:
                database.set_config("bot_addr", addr)
        except Exception:
            pass

        try:
            transports = bot.rpc.list_transports(accid)
            print("\n" + "=" * 50)
            print("📡 Configured Bot Transports (Relays):")
            for t in transports:
                t_addr = t.get("addr", "") if isinstance(t, dict) else getattr(t, "addr", "")
                print(f" - {t_addr}")
        except Exception:
            pass

        try:
            qrdata = bot.rpc.get_chat_securejoin_qr_code(accid, None)
            qrdata = rewrite_invite_link(qrdata)
            database.set_config("bot_invite_url", qrdata)
            print("\nTo add this bot, scan the QR code or copy the link below:\n")

            if qrcode:
                qr = qrcode.QRCode(version=1, box_size=1, border=2)
                qr.add_data(qrdata)
                qr.make(fit=True)
                f = io.StringIO()
                qr.print_ascii(out=f)
                print(f.getvalue())

            print(qrdata)
            print("\n" + "=" * 50 + "\n")
        except Exception as e:
            bot.logger.error(f"Failed to generate QR code: {e}")


# --- MAIN RUNNER ---


if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.argv.append("serve")
    dc_cli.start()
