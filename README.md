# 🔗 Delta Chat Username & Short Link Bot (`deltachat_username`)

A Delta Chat bot and FastAPI web service for registering custom usernames and generating short invite links (`https://deltachat.id/<username>`) that redirect (via HTTP 307 Temporary Redirect) to standard Delta Chat invite URLs (`https://i.delta.chat/#...`).

---

## ✨ Features

- 👤 **Custom Usernames**: Claim a short username (`/username myname`) for your personal profile or group chat.
- 🔐 **Key Fingerprint and Visual Key Art**: Cards show the 10-group formatted PGP fingerprint, a 5x5 symmetric Unicode block Identicon and a 5-emoji badge. The Identicon and badge are a memory aid made from a few bytes of the key: two keys can share them. To make sure whom you are writing to, compare the full fingerprint.
- 🖼️ **Social OpenGraph & Twitter Cards**: Smart crawler detection serving rich metadata and cached dynamic PNG cards (`1200x630`) on Telegram, Discord, Twitter, WhatsApp, etc.
- 📇 **Web Profile Cards & Avatars**: Dynamic endpoints (`/{username}/og.png`, `/{username}/avatar.svg`, and `/{username}/card`) for visual badges, QR codes, and web verification.
- ⚡️ **Group Chat Auto-Binding**: Use `/username myname` directly inside any group chat — the bot instantly generates the group's invite URL without manual link pasting.
- 🔀 **HTTP 307 Temporary Redirect**: Guarantees browsers and proxies always fetch the newest invite link without aggressive caching.
- 🌐 **Web Landing Page**: Beautiful dark-mode glassmorphism interface on `GET /` displaying bot description, QR code, and interactive command hints.
- 🔄 **Contact Sync**: A personal link follows its owner. When they write to the bot in the private chat where the link was registered, and once an hour for all personal links, the bot updates `a=` (address), `r=` (further relays, from the relay list in the contact's key) and `n=` (name). Relay changes reach the bot through the core's keyupdate messages (core 2.60+) even if the owner never writes. Only links with the contact's own key fingerprint are touched; fingerprint and invite tokens stay as they are, so a new key needs a new `/link`. Group, channel and ArcaneChat links are never rewritten. The same key comparison sets a claim's `verified` flag. A pass costs one batched contact read per 200 claims and one key check per claim, not five calls per claim. A sync does not change the claim date: cards show `📅 Linked` (when `/link` was sent) and, once the link has changed since, `🔄 Updated`.
- 🛡️ **Secure Administration**: Admin rights belong to a key, not to an address. Once a fingerprint is pinned (`/initadmin` or `set_admin.py --fingerprint`), only that key is admin, whatever address it writes from; an address alone is accepted only until the first encrypted message from it pins its key.
- ✅ **Verified Claims**: `/link` in a private chat only accepts a link that carries your own key; name, address and relays in it are replaced with what Delta Chat knows about you, so nobody can register `support` with someone else's name and address. Group names use the group's own invite link made by the bot. Cards say "Verified" only for such claims, and the lookup API answers only these. "Verified" ties the link to the claimant's key; the group or channel name in it and the profile name the claimant chose are still their own text. A few names (`admin`, `support`, `deltachat`, ...) are reserved for the admin (`RESERVED_USERNAMES` adds more).
- 🔮 **ArcaneChat Admin Groups**: Invite links of ArcaneChat admin groups (`z=` parameter) are supported and shown as groups, marked **ArcaneChat only** in the chat card, `/link` reply, web page (no auto-redirect; the "Open in ArcaneChat" button is an `openpgp4fpr:` link that opens the installed app directly), social preview cards and the API (`"arcanechat_only": true`). They open only in [ArcaneChat](https://arcanechat.me); Delta Chat would open a 1:1 chat with the inviter. The link is never rewritten when its owner writes to the bot.
- 🤝 **Lookup API for Bots** (`GET /api/username/<name>`): returns `{username, type, arcanechat_only, display_name, url, invite_link}` as JSON, or 404 `{"error": "not_found"}`. `url` is the short link, `invite_link` the invite on `i.delta.chat` (the same link `/username` sends), which Delta Chat apps open directly without a browser. Bouncer Bot uses it to point people to a mentioned user who is not in the group. Only verified claims are answered; an unverified one is `not_found`. `invite_link` holds the owner's address and relays, like every Delta Chat invite link. Shares the 10 requests/minute per client limit with profile pages (an IPv6 client is one /64); when many unknown names are asked for across all clients, or by one network, it answers 429 `{"error": "rate_limited"}`.
- 📡 **Multi-Transport**: Configure backup transports and see which relay the core sends through (`/transports`).

---

## 🚀 Quick Start & Deployment

### 1. Build Container

Clone repository and navigate to `deltachat_username`:

```bash
cd deltachat_username
cp .env.example .env
docker compose build
```

### 2. Configure Email and Admin (Optional)

Skip this step and the bot creates its account by itself at first start: the Delta Chat core (2.62+) picks the fastest chatmail relay from its built-in list and later adds further relays in the background.

To choose the account yourself, initialize it with your email and password, or with `DCACCOUNT:server.tld` for an account on a specific chatmail relay:

```bash
docker compose run --rm username_bot python bot.py init usernamebot@yourdomain.com "your_password"
docker compose run --rm username_bot python bot.py init DCACCOUNT:server.tld
```

Configure your admin email address and your cryptographic fingerprint on the server (or do it later inside the bot chat with the `/initadmin` command):

```bash
docker compose run --rm username_bot python set_admin.py --email admin@yourdomain.com
docker compose run --rm username_bot python set_admin.py --fingerprint 1234ABCD1234ABCD1234ABCD1234ABCD1234ABCD
```

### 3. Launch Bot Daemon

```bash
docker compose up -d
```

### 4. Claim Administrative Ownership

Send `/initadmin` to the bot in a private message in Delta Chat to complete admin identity verification. Do this right after the first start, or set `ADMIN_DC_FINGERPRINT` in `.env` before it. `set_admin.py --reset` clears the admin and turns `/initadmin` off until a new address or fingerprint is set with `set_admin.py`.

### 5. Updates

Run `./update.sh` (e.g. from cron) to deploy the newest release: the highest `vX.Y.Z` tag, from GitHub or, when GitHub is unreachable, from the Forgejo mirror; `-f` rebuilds the container without changes. Commits on `main` that are not released yet are not deployed. In `.env.local`, `UPDATE_REF=v1.13.0` stays on that release (to roll back; remove it to follow new releases again), `UPDATE_REF=main` follows the branch, and `MONITOR_URL` pings a healthcheck on start, success and failure.

Set `VERIFY_TAGS=1` in `.env.local` (and `ALLOWED_SIGNERS=/path/to/allowed_signers` for SSH-signed tags) to deploy only tags whose signature verifies (`git verify-tag`); it is off by default until you sign your tags.

The container runs as an unprivileged user (uid 10001) with a read-only filesystem, no capabilities and `no-new-privileges`. On the first start after an upgrade from a version that ran as root, the entrypoint hands `./data` to that user and sets it to mode 700. Dependencies are pinned exactly with hashes (`requirements.txt`, generated from `requirements.in`; `requirements-dev.txt` adds the test client) and the base image by digest; Dependabot proposes updates.

Releasing: merge, then `git tag -a vX.Y.Z -m "..." <commit> && git push origin vX.Y.Z`. Pushing the tag publishes the GitHub release with that version's `CHANGELOG.md` section (the tag must match `VERSION` in `commands.py`), then sends the ntfy notification and the Home Assistant add-on sync.

---

## 🤖 Bot Commands

| Command | Scope | Description |
|---|---|---|
| `/username` | All | Check your current chat's registered username and short link. |
| `/username <name>` | All | Look up short link for any registered username. |
| `/link <name> <url>` | Private | Bind custom username & invite link (replaces old username if present). The admin can hold several names: each name with a link that is not the admin's own is kept separately. |
| `/link <name>` | Group | Auto-generate group invite link and bind username (renaming: the member who registered it, or the admin). |
| `/unlink` | All | Unlink registered username from current chat (in a group: the member who registered it, or the admin). |
| `/unlink <name> [<name> …]` | Admin | Force-unlink registered usernames (up to 50); also removes the hold on a released name. |
| `/names [page]` | Admin (Private) | List registered usernames, newest first, 100 per page. |
| `/verify <name>` | Admin | Mark a claim as verified by hand (for claims from before 1.19.0 that the sync cannot verify). |
| `/help` | All | Show command help and bot info. |
| `/donate` | All | Support bot development. |
| `/initadmin` | Admin | Claim administrative ownership. |
| `/url <url>` | Admin | Set base domain URL (`https://deltachat.id`). |
| `/inviteurl <url>` | Admin | Set custom invite base URL/mirror (`https://i.gluek.info/#`). |
| `/stats` | Admin | Show registered usernames and database stats. |
| `/transports` | Admin | Show mail relays: relay used for sending, send queue, incoming status and storage. |
| `/addtransport <uri/creds>` | Admin (Private) | Add a backup mail transport relay. |
| `/rmtransport <addr>` | Admin | Remove a configured mail transport. |

Limits: a sender gets 8 commands a minute (20 per chat), all senders together 40 a minute (the admin excepted); over that the bot stays silent. `/link` changes are limited to 10 an hour per sender, newly taken names to 30 an hour for all senders together, and one key can hold 3 group usernames. In a group, `/link <name>` is the only form for non-admins. Only the key that made a claim in a private chat can change or remove it. A group's username can be renamed or unlinked only by the member who registered it and by the bot admin; a group username with no recorded key (registered before 1.19.0, or by the admin) is managed by the admin only. To hand it to a member, the admin sends `/unlink` in the group and the member sends `/link <name>`. See `.env.example` for all settings.

**Releasing a name.** A name its owner unlinks or renames is kept for the same key for 30 days (at most 5 names per key); others can't take it in that time, and the admin can free it with `/unlink <name>`. A name the admin takes from somebody else is free at once. When the member who registered a group's name unlinks it, the invite link the bot issued for the group is withdrawn too, so copies of that direct link stop working; the next `/link` issues a new one. The link is kept when the admin unlinks a name they did not register (for example to hand it to a member), on a rename, and while another name leads to the same group.

**New names** can't read like a reserved or registered one: `-` and `_`, `0`/`o` and `1`/`l`/`i` don't make a different name, and for reserved names neither do trailing digits. Names registered before keep working.

Relay selection and failover are handled by the Delta Chat core (2.61+): it keeps sending through the relay that last worked and moves to the next one only if it cannot connect, so the relay used for sending can differ from the account's main address. `/transports` shows which relay that is, the core's send queue, and per relay the incoming status, the last received message and mailbox storage. The former `/setprimary` and `/resilient` commands are deprecated and only reply with this explanation.

---

### Target-Specific Commands in Group Chats

In group chats where multiple bots are present, you can address this bot specifically to prevent other bots from responding. Append the `@username` (or `@user`, `@usernamebot`) suffix to any command, for example:
- `/help@username`
- `/stats@username`

A plain `/help` sent in a group chat is answered in a private 1:1 chat with the sender, so several bots don't flood the group with help texts. Use `/help@username` to show the help in the group itself.

## 🌐 Caddy Configuration

The app reads `X-Forwarded-For`, `X-Real-IP` and `X-Forwarded-Host` only from a trusted peer (`TRUSTED_PROXIES`, default: loopback and private ranges, which includes the Docker bridge gateway the proxy arrives from) and prints only `BASE_URL` and the hosts in `ALLOWED_HOSTS` on its pages. For a second domain such as the one below, set `ALLOWED_HOSTS=d.gluek.info` in `.env`.

Add to your `/etc/caddy/Caddyfile`:

```caddy
deltachat.id, d.gluek.info {
    reverse_proxy 127.0.0.1:8080
    # with PROXY_SECRET in .env:
    # reverse_proxy 127.0.0.1:8080 {
    #     header_up X-Proxy-Secret <the same value>
    # }
}

www.deltachat.id {
    redir https://deltachat.id{uri} permanent
}
```

---

## 🧪 Running Unit Tests

```bash
pip install --require-hashes -r requirements-dev.txt
python3 -m unittest discover -s tests -p "test_*.py" -v
```

`scripts/measure_sync_load.py` runs the hourly contact sync over 1,000+ generated claims and prints RPC calls, database connections and CPU time per pass.

---

## ❤️ Support & Development

If you find this bot useful, consider supporting its development:

- ⭐ **Star** this repository or bookmark it!
  - **Git Repository:** [mrgluek/deltachat_username](https://github.com/mrgluek/deltachat_username)
  - **Forgejo Mirror:** [gluek/deltachat_username](https://git.gluek.info/gluek/deltachat_username)
- **Donations:**
  - ☕️ [Ko-fi](https://ko-fi.com/gluek) (world cards, PayPal)
  - 🚀 [Tribute](https://web.tribute.tg/d/IWb) (Russian cards, SBP)
  - Or use the `/donate` command in Delta Chat.

## License

MIT, see [LICENSE](LICENSE).
