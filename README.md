<div align="center">
  <img src="static/img/logo.svg" width="96" alt="FeedEcho logo: RSS arcs doubling as echo waves">
  <h1>FeedEcho</h1>
  <p><em>Your feeds, echoed everywhere.</em></p>
</div>

Self-hosted RSS feed cross-poster. Route items from RSS, Atom, and JSON feeds to Mastodon, Bluesky, micro.blog, Tumblr, Matrix, Discord, Telegram, generic webhooks, GitHub repositories, and email using configurable templates.

Inspired by, and built as a replacement for [Echofeed](https://rknight.me/blog/shutting-down-echofeed/), which began shutting down in August 2026.

A hosted version with accounts, plans, and a 14-day free trial is live at [feedecho.net](https://feedecho.net). The self-hosted, single-tenant mode documented here is the complete cross-posting product.

## Features

- **RSS/Atom/JSON feed support** via feedparser
- **Mastodon OAuth** — connect accounts with one click, no manual token creation
- **Bluesky support** — connect via native AT Protocol OAuth 2.1 (automatic when `FEEDECHO_BASE_URL` is a public `https://` origin) or with an App Password; posts get auto-detected link and hashtag facets (links clickable, hashtags as real, searchable tags), 300-grapheme truncation, link cards with the linked page's Open Graph title and image, and image embeds with alt text
- **micro.blog support** — connect with a Micropub app token; FeedEcho discovers every blog the token can post to and posts with the item's image attached
- **Matrix support** — connect a room with an access token; posts go in as `m.room.message` events with clickable links, uploaded images, and homeserver-side de-duplication on retries (optionally with full-HTML formatted bodies via the render_html echo flag)
- **Discord support** — connect a channel with a webhook URL; posts land in the channel with an embed carrying the title, link, and image
- **Telegram support** — connect a bot token + chat; posts land in the chat (public channels get a t.me link in post history)
- **Generic webhooks** — POST items as JSON to any HTTP endpoint: Slack and Mattermost incoming webhooks, ntfy, Gotify, Zapier, n8n, push services like brrr, or anything you run yourself (optional custom JSON body template per endpoint)
- **GitHub** — connect via OAuth (with a live repository and branch picker when `FEEDECHO_GITHUB_CLIENT_ID` / `FEEDECHO_GITHUB_CLIENT_SECRET` are set) or a fine-grained personal access token; write each item as a markdown file into a repository through the contents API: a static-site content folder, a link log, or a feed backup. Each echo carries a file-path template (with the `| slug` filter for filename-safe titles) and an optional commit-message template; your echo template becomes the file body, so front matter is just template text
- **Tumblr support** — connect via OAuth 2.0 (`FEEDECHO_TUMBLR_CLIENT_ID` / `FEEDECHO_TUMBLR_CLIENT_SECRET`); FeedEcho discovers every blog on the account, refreshes short-lived access tokens automatically, and posts using Tumblr's Neue Post Format (NPF) with per-echo post state (`published`, `draft`, `queue`, `private`), optional tags template, up to 4 uploaded images with alt text, and HTML-to-NPF rich formatting when templates use `{{ content_html }}`
- **Template engine** — sandboxed Jinja2 templates with conditionals, filters, multi-destination tabbed live Preview (showing per-platform limits and truncation before saving), inline validation, and an HTML preset guard: `{{ title }}`, `{{ link }}`, `{{ content_link }}`, `{{ summary }}`, `{{ content }}`, `{{ content_html }}` (sanitized HTML passthrough for markup-aware destinations), `{{ author }}`, `{{ date }}`, `{{ date_iso }}`, `{{ date_short }}`, `{{ tags }}`, `{{ hashtags }}`, `{{ categories }}` (RSS/Atom category domains), `{{ image_url }}`, `{{ image_alt }}`, `{{ feed_name }}`, and the full `{{ item }}` dict
- **Multiple accounts & fan-out echoes** — post to multiple Mastodon instances, Bluesky accounts, micro.blog blogs, Tumblr blogs, Matrix rooms, Discord channels, Telegram chats, webhook endpoints, and GitHub repositories; create up to 5 echoes at once from one form or duplicate an existing echo
- **Per-feed poll intervals** — each feed checked on its own schedule
- **Built-in feed reader** — read items in place instead of a third-party app: folders with inline OPML preview and selective feed import/export, unread and starred tracking with CSV/JSON export of starred items, saved searches, keyboard shortcuts (`v`, `c`, `/`, `Shift+A`), persistent full-text mode, inline sidebar feed/folder management, and a compose desk that turns any item into a post without leaving FeedEcho
- **Post history** with keyset pagination, full-text search across titles and error messages, local-timezone date-range filters (with automatic UTC fallback), per-feed / per-destination / status filtering, and bulk **Retry** / **Give up** outage recovery
- **Crosspost feeds (JSON Feed 1.1 & RSS 2.0)** — opt-in per-feed secret URLs exposing a flat list of successful crosspost links (mapping original item URLs to their Mastodon, Bluesky, micro.blog, Tumblr, Telegram, Matrix, or GitHub URLs) for static-site generators, blog plugins, or client-side widgets
- **Visibility settings** — public, unlisted, private, direct (Mastodon)
- **Drip mode** — cap an echo at N posts per hour; bursts queue up and release as the sliding window allows instead of flooding your timeline
- **Auto-queue & review-first modes** — send new items into the curation queue as scheduled posts or review drafts, with state-aware row/bulk actions, live grapheme/character counters, and DST-safe browser-detected IANA timezone + weekday cadence scheduling
- **Filter field prefixes** — echo filter keywords accept field scoping: plain text matches title and summary, while `tag:`, `author:`, `url:` (or `link:`), and `content:` match that field
- **Content warnings** — per-echo CW text applied as Mastodon spoiler text
- **Markdown posting** — per-echo flag on Mastodon destinations that sends `content_type=text/markdown`, so GoToSocial and other Markdown-capable servers render `**bold**` and `[links](url)`; stock Mastodon ignores the field and treats the body as plain text
- **Image attachments** — automatically attach the feed item's images: up to 4 per post on Mastodon and Bluesky, up to 4 inline on email, and the first image on Matrix, micro.blog, Discord, and Telegram
- **AI alt text** — optionally generate image descriptions via an OpenAI-compatible vision API. Feed-provided descriptions win by default; a per-feed override prefers the generated description instead, with the feed's version retained if the API is disabled, returns nothing, or fails
- **Digest mode** — batch email deliveries into hourly digests instead of one email per item
- **Mobile-responsive** — tables convert to cards, forms stack, 44px touch targets
- **Idempotent posting** — failed posts are retried, duplicates are prevented
- **Auto-initialization** — feeds set their baseline on first fetch, no manual init needed
- **Import/export** — back up or move your whole setup (feeds, echoes, and per-destination accounts) as one JSON file; import is idempotent and re-links echoes to the recreated rows
- **Email destination** — echo to email via SMTP in addition to Mastodon, Bluesky, micro.blog, Matrix, Discord, and webhooks, with optional full-HTML rendering (instant mode) and inline image embedding

## Tech Stack

- **Backend**: Python + FastAPI
- **Database**: SQLite (WAL mode) or Postgres
- **Frontend**: Jinja2 server-rendered templates + vanilla JS
- **Feed parsing**: feedparser (RSS/Atom) + native JSON Feed parser
- **Scheduler**: APScheduler (background feed checker)
- **HTTP client**: httpx

## Quick Start

### Docker (recommended)

Pre-built multi-arch images (amd64 + arm64) are published to GHCR on every release — no local build needed:

```bash
mkdir feedecho && cd feedecho

cat > .env <<'EOF'
FEEDECHO_AUTH_TOKEN=change-me-to-a-long-random-string
FEEDECHO_CALLBACK_URL=http://localhost:8453/oauth/callback
EOF

curl -O https://raw.githubusercontent.com/jcrabapple/feedecho/master/docker-compose.yml
# Then edit docker-compose.yml: comment out `build: .` and uncomment the `image:` line
docker compose up -d
```

Or clone the repo and build locally:

```bash
git clone https://github.com/jcrabapple/feedecho.git
cd feedecho

# Set your access token (required) and public URL (for Mastodon OAuth)
cat > .env <<'EOF'
FEEDECHO_AUTH_TOKEN=change-me-to-a-long-random-string
FEEDECHO_CALLBACK_URL=http://localhost:8453/oauth/callback
EOF

docker compose up -d
```

Open `http://localhost:8453` and log in with your `FEEDECHO_AUTH_TOKEN`.

Data lives in the `feedecho-data` volume (`/app/data` in the container) — your feeds, accounts, and history survive `docker compose up -d --build` rebuilds.

Plain Docker without compose:

```bash
docker build -t feedecho .
docker run -d --name feedecho \
  -p 8453:8453 \
  -v feedecho-data:/app/data \
  -e FEEDECHO_AUTH_TOKEN=change-me-to-a-long-random-string \
  -e FEEDECHO_CALLBACK_URL=http://localhost:8453/oauth/callback \
  feedecho
```

Updating later? A running install does not pick up new releases by itself. See [Updating](#updating).

### Environment variables

| Variable | Required | Purpose |
|----------|----------|---------|
| `FEEDECHO_AUTH_TOKEN` | yes | Shared-secret login for the web UI. **The app refuses to start without it** unless you set `FEEDECHO_ALLOW_INSECURE=1` (no auth at all — only sane behind your own authenticated reverse proxy). |
| `FEEDECHO_ALLOW_INSECURE` | no | Set to `1` to boot single-user mode with no `FEEDECHO_AUTH_TOKEN` and no authentication. Logs a loud warning at startup. |
| `FEEDECHO_CALLBACK_URL` | for Mastodon OAuth | Public callback URL, e.g. `https://feedecho.example.com/oauth/callback`. Must match the URL reachable by your browser. Derived from `FEEDECHO_BASE_URL` when unset. |
| `FEEDECHO_BASE_URL` | no | Public base URL of your install. Used to derive the OAuth callback and the app website shown on posts. |
| `FEEDECHO_APP_WEBSITE` | no | Link behind the "FeedEcho" application name on Mastodon posts. Defaults to `FEEDECHO_BASE_URL`, then to the project repo. |
| `FEEDECHO_DB_PATH` | no | SQLite path (default `/app/data/feedecho.db` in Docker, `./feedecho.db` otherwise) |
| `FEEDECHO_STATE_SECRET` | required in multi mode (32+ chars) | OAuth state signing secret. In multi mode the app refuses to start without it. Single mode falls back to `FEEDECHO_AUTH_TOKEN`, then a random per-process value. |
| `FEEDECHO_ALLOW_BACKDATED_ENTRIES` | no | Set to `1` to deliver feed items that appear positionally older than the cursor but whose publish date is within `FEEDECHO_MAX_BACKDATED_ENTRY_DAYS` of now. Off by default. |
| `FEEDECHO_MAX_BACKDATED_ENTRY_DAYS` | no | How many days back to accept backdated entries (default `3`). Only consulted when `FEEDECHO_ALLOW_BACKDATED_ENTRIES=1`. |
| `FEEDECHO_BOOSTER_URL` / `FEEDECHO_BOOSTER_TOKEN` | no | FeedBooster service URL and shared token. When both are set, Mastodon destinations get a Boost toggle — per account on /accounts and per echo on /echoes (echoed posts are announced by the booster's fediverse account). Without them, the feature is hidden and inert. |
| `FEEDECHO_TUMBLR_CLIENT_ID` / `FEEDECHO_TUMBLR_CLIENT_SECRET` | for Tumblr OAuth | Tumblr OAuth 2.0 application credentials from `https://www.tumblr.com/oauth/apps` (with callback URL `<BASE_URL>/oauth/tumblr/callback`). When both are set, `/accounts` offers one-click **Connect with Tumblr**. |
| `FEEDECHO_TUMBLR_CALLBACK_URL` | no | Override the Tumblr OAuth 2.0 callback URL. Defaults to `<FEEDECHO_BASE_URL>/oauth/tumblr/callback` (or the request origin if `FEEDECHO_BASE_URL` is unset). |
| `FEEDECHO_GITHUB_CLIENT_ID` / `FEEDECHO_GITHUB_CLIENT_SECRET` | for GitHub OAuth | GitHub OAuth App credentials from `https://github.com/settings/developers` (with callback URL `<BASE_URL>/oauth/github/callback`). When both are set, `/accounts` offers one-click **Connect with GitHub** with a live repository and branch picker. |
| `FEEDECHO_GITHUB_CALLBACK_URL` | no | Override the GitHub OAuth callback URL. Defaults to `<FEEDECHO_BASE_URL>/oauth/github/callback` (or the request origin if `FEEDECHO_BASE_URL` is unset). |

Behind a reverse proxy (nginx, Caddy, Traefik), point the proxy at port `8453` and set `FEEDECHO_CALLBACK_URL` to the public HTTPS URL.

### From source

```bash
git clone https://github.com/jcrabapple/feedecho.git
cd feedecho
python -m venv .venv
source .venv/bin/activate
pip install fastapi "uvicorn[standard]" jinja2 python-multipart feedparser httpx apscheduler cryptography pillow nh3
FEEDECHO_AUTH_TOKEN=your-token python -m uvicorn app:app --host 0.0.0.0 --port 8453
```

### NixOS

FeedEcho ships a Nix flake and a NixOS module. See [`nix/README.md`](nix/README.md) for full instructions.

```nix
{
  inputs.feedecho.url = "github:jcrabapple/feedecho";
  outputs = { self, nixpkgs, feedecho, ... }: {
    nixosConfigurations.myhost = nixpkgs.lib.nixosSystem {
      modules = [
        feedecho.nixosModules.default
        {
          services.feedecho = {
            enable = true;
            authTokenFile = "/run/secrets/feedecho-token";
            callbackUrl = "https://feedecho.example.com/oauth/callback";
          };
        }
      ];
    };
  };
}
```

### Updating

FeedEcho does not update itself. A container keeps running the image it was created from, and `docker compose up -d` does not check the registry for a newer `latest`, so an install stays on the version it started with until you update it. Your version is in the footer of every page once you are logged in, and it links to the [release notes](https://github.com/jcrabapple/feedecho/releases). Check it after an update to confirm the new build is the one running.

Your data lives in the `feedecho-data` volume (or wherever `FEEDECHO_DB_PATH` points) and survives every update below. You do not need to re-add feeds, accounts, or echoes.

If you use the pre-built image (the `image:` line is active in your compose file), pull the new image and recreate the container:

```bash
docker compose pull
docker compose up -d
```

To have every `up` check the registry for you, uncomment `pull_policy: always` in `docker-compose.yml`, or run `docker compose up -d --pull always`.

If you build from a clone (`build: .` is active), there is no image to pull. Update the code and rebuild:

```bash
git pull
docker compose up -d --build
```

With plain Docker, update the code, rebuild the image, and recreate the container with the same `docker run` options you used the first time. The named volume keeps your data:

```bash
git pull
docker build -t feedecho .
docker rm -f feedecho
# then run your original `docker run ...` command again
```

If you manage the container through a NAS or container-manager UI, the mechanics are the same: pull the new image, then recreate the container.

From source, run `git pull`, re-run the `pip install` line under [From source](#from-source) (releases occasionally add a dependency), and restart the process. If you run it as the systemd user service under [Deployment](#deployment), that is `systemctl --user restart <your unit name>`.

On NixOS, see [`nix/README.md`](nix/README.md).

## Usage

1. **Add a Mastodon account** — Go to `/accounts`, enter your instance URL, click "Connect Account". OAuth handles the rest.
2. **Add a Bluesky account** — Create an App Password in Bluesky (Settings → Privacy & Security → App Passwords), then enter your handle and the app password on `/accounts`. FeedEcho verifies the credentials, resolves your PDS, and caches a session.
3. **Add a micro.blog blog** — Create an app token at [micro.blog/account/apps](https://micro.blog/account/apps), then paste it under Connect Micro.blog on `/accounts`. FeedEcho discovers every blog the token can post to and connects each one.
4. **Add a Matrix room** — Copy the access token of the account that should post (Element: Settings → Help & About → Access Token), then enter the homeserver, token, and room ID or alias under Connect Matrix on `/accounts`. That account must already be in the room.
5. **Add a Discord channel** — In Discord, open the channel you want FeedEcho to post to, then Server Settings (or channel settings) → Integrations → Webhooks → New Webhook → Copy Webhook URL, and paste it under Connect Discord on `/accounts`.
6. **Add a Telegram chat** — Create a bot with @BotFather (`/newbot` and copy the API token), add the bot to the target chat (for channels, make it an admin), then paste the token and the chat ID or `@channelname` under Connect Telegram on `/accounts`.
7. **Add a webhook** — Under Connect Webhook on `/accounts`, enter any HTTP endpoint and optional custom headers (one per line, `Authorization: Bearer ...`). Each item arrives as one JSON object.
8. **Add a GitHub repository** — Create a fine-grained [personal access token](https://github.com/settings/personal-access-tokens/new) with access to the repository and the `Contents: Read and write` permission, then paste it with the repository (`owner/repo`) and branch under Connect GitHub on `/accounts`. FeedEcho verifies the token, the repository, and the branch with read-only calls before saving.
9. **Add a feed** — Go to `/feeds`, paste an RSS/Atom/JSON feed URL. A site home-page or article URL works too: FeedEcho autodiscovers the site's feed link via HTML `<link rel="alternate">` tags (and offers a bookmarklet that prefills the form from any page).
10. **Create an echo** — Go to `/echoes`, select a feed + destination, write a template like `{{ title }} {{ link }}`. For a GitHub destination also pick a file path template like `content/blog/{{ title | slug }}_{{ date_iso }}.md`; your template becomes the file body, so write any front matter there.
11. **Watch it run** — The scheduler checks feeds every 2 minutes and posts new items.

### Bluesky details

- Accounts connect via **App Passwords**, which are scoped to creating posts (and other app activity) and can be revoked individually without changing your main password.
- Sessions are cached per account (access + refresh JWTs in SQLite) and refreshed automatically; expired tokens trigger a transparent re-login and one retry.
- Posts are truncated to **300 graphemes** (Unicode-aware) and, separately, to Bluesky's 3000-byte limit on the post text; URLs and #hashtags in the text get proper richtext facets, so links are clickable and hashtags become real, searchable Bluesky tags.
- **Link cards**: when a post has no image embed, the first link in it (a template `{{ content_link }}`/rich anchor wins over a trailing bare URL) gets a real Bluesky link card — FeedEcho fetches the page's Open Graph metadata, attaches the title/description, and uploads the `og:image` as the card thumbnail (downscaled to Bluesky's 1 MB card limit; a missing or broken thumbnail just means a card without the image, and a page that won't fetch means a cardless post — never a failed one). Each post that is eligible for a card logs what happened at the default log level: `attached Bluesky link card …` (it says whether a thumbnail went with it) or `no link card …`. Set `FEEDECHO_LOG_LEVEL=DEBUG` to see why a page was unreadable.
- Image attachments upload through the PDS blob API with an `app.bsky.embed.images` embed carrying **up to 4 images** per post; each image's alt text uses the feed's own description by default, otherwise your AI vision config when enabled. The per-feed AI alt override reverses that priority, with the feed's description kept as the fallback if AI generation is unavailable or fails. Images are capped at 2 MB each and jpeg/png/webp/gif (Bluesky's limits); oversized JPEG/PNG/WebP sources are downscaled or re-encoded to fit automatically, and one image that fails to fetch or upload is skipped without dropping the rest of the post.
- Content warnings and visibility settings are Mastodon-only and are ignored for Bluesky posts.

### Matrix details

- Authentication is an **access token** for the account that posts. FeedEcho never logs in with a password and never joins rooms: the account must already be a member of the target room, which keeps a stolen token from silently spreading into new rooms.
- `/.well-known/matrix/client` delegation is followed at connect time, so a server name that delegates its client API (`example.com` → `matrix.example.com`) works; the resolved base URL is stored per account.
- Room aliases are resolved to canonical room IDs at connect time, because aliases can be repointed at another room later.
- Messages are sent as `m.room.message` / `m.text` with an `org.matrix.custom.html` body so links are clickable in every client, and the transaction ID is derived from the echo and feed item — a retry after a lost response is de-duplicated by the homeserver instead of double-posting.
- Attached images are uploaded to the homeserver's media repo and sent as a second `m.image` event with alt text in `body` (Matrix has no combined text+image message). An image failure never fails the item: the text has already been delivered.
- Post history links to the message via `matrix.to`. Content warnings and visibility settings are Mastodon-only and are ignored for Matrix.

### Discord details

- Accounts connect via a **webhook URL**, which is the credential and the posting endpoint in one. Anyone with the URL can post to that channel, so treat it like a token; FeedEcho never renders it back in the UI.
- The webhook URL is verified at connect time with a read-only metadata request, and the webhook's own name pre-fills the display name.
- Posts send the rendered template as the message content (truncated to Discord's 2000-character limit). When image attachments are on and the item has one, a single embed carries the title, link, and image — Discord fetches the embed image itself, so an unusable image simply renders the post without the picture.
- Webhooks reply with no message ID and no guild link, so post history has no per-message URL for Discord. Content warnings and visibility settings are Mastodon-only and are ignored for Discord.
- Deleted or revoked webhooks fail permanently until reconnected; Discord's 30-messages-per-minute rate limit is treated as a transient error and rides the normal retry pipeline.

### Telegram details

- Accounts connect via a **bot token** (from @BotFather) plus a chat ID or `@channelname`. The bot must already be in the target chat; connect time verifies the token (`getMe`) and the chat (`getChat`) without posting anything, and stores Telegram's canonical numeric chat ID — so a channel rename can't break delivery and reconnecting via the number can't duplicate the row.
- The token is encrypted at rest and never rendered back in the UI. Reconnecting the same chat updates the stored row instead of duplicating it.
- Templates without `{{ content_html }}` send with no parse mode: Telegram auto-links URLs and hashtags, and raw prose can never break entity parsing. Templates embedding `{{ content_html }}` send as HTML, with the sanitized article reduced to Telegram's supported tags (links, bold/italic/underline/strikethrough, code, pre, blockquote; other markup degrades to text, and all text is entity-escaped). If the reduced HTML doesn't fit Telegram's 4096-character message cap (or the 1024-character photo caption cap), the send falls back to plain text so truncation can never leave a broken tag behind.
- With image attachments on, the first image goes out as a photo with the text as the caption (Telegram's 1024-character caption cap); a failed image fetch degrades to a text-only message.
- Public-channel posts get a `t.me` link in post history; private chats and groups have no public URL. Content warnings and visibility settings are Mastodon-only and are ignored for Telegram.
- A rejected token or a chat the bot can no longer see fails permanently until reconnected; Telegram rate limits (429 with `retry_after`) are transient and ride the normal retry pipeline.

### Webhook details

- Each item is POSTed as one flat JSON object: `text` (your template output), `id`, `title`, `link`, `summary`, `content`, `content_link`, `author`, `published`, `tags`, `image_url`, `image_alt`, and `feed_name`. Receivers map whatever shape they need; FeedEcho never downloads the image, the consumer fetches `image_url` itself if it wants it.
- **Custom JSON body (optional):** paste a JSON template to replace the default flat payload entirely — same variables as echo templates, and it must render to a JSON object (validated at connect time against a sample item containing quotes and newlines). Embed text values with the `tojson` filter and no surrounding quotes — `{{ title | tojson }}`, never `"{{ title }}"` — or any real item with a quote or newline breaks the JSON. Handy for push services: the shape brrr (brrr.now) expects is `{"title": {{ title | tojson }}, "message": {{ (summary or title) | tojson }}, "open_url": {{ link | tojson }}, "thread_id": {{ feed_name | tojson }}}`. Blank keeps any stored template on reconnect; `{}` clears one. A template that fails to render at dispatch time is a permanent delivery failure, like a rejected payload.
- Custom headers are optional and entered one per line (`Authorization: Bearer ...`). Header values are stored like credentials — never rendered back in the UI and never written to logs or error history.
- Connect stores the endpoint without posting to it. The Test button sends a real test delivery — a generic webhook has no read-only check.
- Self-hosted mode allows http and LAN/loopback targets (post to ntfy on your own network). The hosted service requires https and validates every URL against the SSRF guard, then sends through the pinned-IP transport, so a URL can never reach private addresses from our servers — and your header credentials never go out in cleartext.
- Redirects are never followed. Auth failures (401/403), vanished endpoints (404/410), and rejected payloads (400/422) fail permanently until you reconnect; rate limits and 5xx ride the retry pipeline. No per-message URL in post history, and visibility/content-warning settings don't apply.

### GitHub details

- Accounts connect with a **personal access token** (a [fine-grained token](https://github.com/settings/personal-access-tokens/new) with access to the repository and the `Contents: Read and write` permission is the least-privilege shape), plus the repository as `owner/repo` and a branch. Connect runs two read-only calls — `GET /repos/{repo}` (which also refuses a read-only token up front) and `GET /repos/{repo}/branches/{branch}` — so a credential that cannot write fails at save time, not at 6am inside the scheduler. Reconnecting the same repo+branch updates the stored row; a blank token field keeps the stored token; `{}` clears it.
- The token is encrypted at rest, never rendered back in the UI, and never appears in logs or delivery error messages. All calls go to the fixed `https://api.github.com` host — there is no user-supplied base URL, so GitHub delivery adds no new SSRF surface.
- Each echo to a GitHub destination writes **one file per item** through the contents API. The per-echo **file path template** renders to the repo-relative path (validated at save time against a sample item, so a path that would permanently fail — bad syntax, a `..` segment, an over-limit segment — is refused with a pointer to the `| slug` filter). A file that already exists at the path is overwritten, so re-echoes and corrections update in place; nothing is ever deleted. The per-echo **commit message template** defaults to `Add {{ title }}`.
- Your echo template **is the file body** — write any front matter directly in it. A typical blog shape:

  ```
  ---
  title: "{{ title }}"
  date: {{ date_iso }}
  tags: {{ tags }}
  ---
  {{ content }}
  {{ link }}
  ```

  with the path template `content/blog/{{ title | slug }}_{{ date_iso }}.md`.
- Optional committer name/email on the account control the commit author line; with both blank, commits are authored by the token's own GitHub user.
- The file body is capped at 1 MB (base64-encoded): an over-cap item is a **permanent** failure rather than a silent truncation — truncating a backup file would corrupt it. Render/validation failures and GitHub refusals (401, non-rate-limit 403, 404, 409, 422) are permanent; rate limits (403/429 with a depleted budget or `Retry-After`) and 5xx ride the normal retry pipeline.
- Success records the file's `html_url`, so post history links straight to the file on GitHub. Visibility, content-warning, and digest settings don't apply. Delivery happens in two steps — a read of the file's current blob, then the write — with the dispatch claim re-validated between them, so a paused or reconfigured echo can never half-write.
- GitHub is deliberately **not offered in the Reader's Compose/Shout picker**: a compose post has no per-echo file path template, so there is no filename to write to. Use an echo (or the queue, for a github echo) to deliver to a repository.
- A github account whose token was cleared with the `{}` sentinel on the connect form is **omitted from exports**, together with every echo pointing at it — a cleared token cannot pass import validation, and one blank required field would make the whole export document unimportable.

### Tumblr details

- Tumblr uses **OAuth 2.0** (`basic write offline_access`). Register an application at [tumblr.com/oauth/apps](https://www.tumblr.com/oauth/apps) with the OAuth 2 redirect URL set to `<your-base-url>/oauth/tumblr/callback`, and set `FEEDECHO_TUMBLR_CLIENT_ID` and `FEEDECHO_TUMBLR_CLIENT_SECRET`.
- Click **Connect with Tumblr** under the Tumblr section on `/accounts`. FeedEcho discovers every blog on the authorized account via `GET /v2/user/info` and stores one row per blog keyed by Tumblr's immutable blog UUID (`t:...`), so blog renames and custom domains never break echoes.
- Tumblr access tokens are short-lived (~42 minutes). FeedEcho proactively refreshes expiring tokens before posting, retries once on 401, and syncs rotated refresh tokens across all sibling blogs belonging to the same Tumblr user. Access and refresh tokens are encrypted at rest whenever `FEEDECHO_CREDENTIAL_KEY` is set and are never rendered in the UI or logged.
- Posts use Tumblr's **Neue Post Format (NPF)** (`POST /v2/blog/{uuid}/posts`). Plain-text templates split into paragraph blocks with bare `http(s)://` URLs auto-linked; templates using `{{ content_html }}` automatically convert sanitized HTML into NPF blocks (headings, blockquotes, lists, bold, italic, strikethrough, inline links). Feed item links are passed as `source_url`.
- Each Tumblr echo supports a **Post State** (`published`, `draft`, `queue`, `private`), an optional comma-separated **Tags template** (Jinja2 allowed, e.g. `{{ tags | join(', ') }}`), and up to **4 attached images** uploaded via multipart NPF with alt text when **Attach image** is enabled.
- Revoked/expired refresh tokens (401/403), missing blogs (404), and invalid NPF payloads (400/422) fail permanently until reconnected or fixed; rate limits (429 and Tumblr's daily post cap error code 8023) and 5xx ride the normal retry pipeline. Success records the post's `post_url` in post history.

### FeedBooster details

- When a booster is configured (`FEEDECHO_BOOSTER_URL` + `FEEDECHO_BOOSTER_TOKEN`; the hosted service runs one at `@feedbooster@feedecho.net`), each Mastodon account row on `/accounts` gains a **Boost: On/Off** toggle.
- With the toggle on, every post FeedEcho publishes to that account is also announced (boosted) by the booster's fediverse account: it shows up on the booster's profile, in the original author's notifications, and in the timelines of people who follow the booster. Posts made directly on the account, outside FeedEcho, are not boosted.
- Public and unlisted echoes are boosted; followers-only and direct posts never are, because a boost would leak them.
- Boost can also be enabled per echo: each Mastodon echo row on /echoes gains its own **Boost: On/Off** toggle. This is for picking specific echoes while the account setting is off — if the destination account has Boost on, every echo to it is boosted and the per-echo control is locked (shown as "Boost: Account"). The two settings are mutually exclusive: turn off the account-level Boost to control individual echoes. The per-echo toggle applies from the moment it is switched on; posts already published are not boosted retroactively.
- The boost request is fire-and-forget: a booster outage never delays or fails the post itself. The booster deduplicates per post and keeps its own retry queue.
- Self-hosters can run their own copy of [FeedBooster](https://github.com/jcrabapple/feedbooster) and point the two variables at it. Without a booster configured, the toggle is hidden and nothing changes.

### Crosspost feed (JSON & RSS)

- Open `/feeds`, click **Edit** on a feed, and click **Generate** under **Crosspost feed URLs (JSON & RSS)** to mint a per-feed secret token (off by default).
- FeedEcho serves two unauthenticated, read-only endpoints for that feed:
  - `/echo-feed/<token>.json` — **JSON Feed 1.1** (`application/feed+json`) where each item links to the social crosspost (`url`), references the original post (`external_url`), and carries a `_feedecho` object (`destination`, `post_url`, `source_url`, `source_item_id`, `posted_at`).
  - `/echo-feed/<token>.xml` (alias `.rss`) — **RSS 2.0** (`application/rss+xml`) with `<link>` pointing to the crosspost and `feedecho:destination`, `feedecho:sourceUrl`, and `feedecho:sourceItemId` extension elements.
- Both endpoints return a flat list of successful crossposts that have a public `http(s)` post URL (newest first) and accept optional `?url=<source-post-url>`, `?destination=<type>`, and `?limit=<1..200>` query parameters. Non-public Mastodon echoes (`private`, `direct`) and unpublished Tumblr echoes (`private`, `draft`, `queue`) are excluded, and `Access-Control-Allow-Origin: *` is set so client-side blog widgets can fetch the feed directly.
- Click **Regenerate** to rotate the token or **Disable** to revoke it completely (soft-deleting a feed also revokes its token).

## Template Variables

Templates are sandboxed Jinja2, so they support conditionals, filters, and
direct access to the item dict. The variables table below lists the flat
variables; the `{{ item }}` dict exposes every parsed field (`{{ item.title }}`,
`{{ item['link'] }}`, `{{ item['tags'] | first }}`). Indexing into an empty
or missing list raises at render time — use `| first` or `| default(...)`.

| Variable | Description |
|----------|-------------|
| `{{ title }}` | Post title |
| `{{ link }}` | Post URL |
| `{{ summary }}` | Post summary/excerpt |
| `{{ content }}` | Full post content (HTML stripped to plain text) |
| `{{ author }}` | Author name |
| `{{ date }}` | Publication date (raw) |
| `{{ date_iso }}` | ISO 8601 date (2024-01-15T09:30:00) |
| `{{ date_short }}` | Short date (2024-01-15) |
| `{{ … \| date_short }}` | Filter: format any ISO 8601 or RFC 822 date string as `YYYY-MM-DD` (e.g. an RSS `pubDate`) |
| `{{ … \| date_iso }}` | Filter: same input → `YYYY-MM-DDTHH:MM:SS` |
| `{{ … \| slug }}` | Filter: make a string safe for filenames/URL paths — lowercase, spaces and underscores become dashes, punctuation dropped (`{{ title | slug }}` → `my-first-post`; use it in GitHub path templates) |
| `{{ tags }}` | Raw tag list |
| `{{ hashtags }}` | Feed tags as #hashtags |
| `{{ categories }}` | Dict of RSS/Atom `<category domain="…">` values keyed by domain URI and by URL `#fragment` (e.g. AlboPOP `{{ categories['item-category-type'] }}`). Empty for JSON Feed / tags without a domain |
| `{{ image_url }}` | First image URL from the item |
| `{{ image_alt }}` | First image's alt text from the feed (may be empty). Not needed when **Attach image** is enabled — alt text is sent automatically with attached images |
| `{{ content_link }}` | First outbound link inside the item's content (link-blogs) |
| `{{ content_html }}` | Full content as sanitized HTML — links, formatting, and images kept; scripts/handlers/foreign schemes stripped at ingest. Renders in webhook bodies, email HTML parts (render_html echo flag), and Matrix formatted bodies. On Bluesky it converts to clean text with clickable link facets for article links. On Mastodon it embeds as HTML (Mastodon renders a safe subset); other plain-text destinations show the raw tags, so use `{{ content }}` there |
| `{{ feed_name }}` | Name of the source feed |
| `{{ link \| clean_url }}` | Strip UTM/tracking params from a URL (utm_*, fbclid, gclid, ...); everything else is preserved |
| `{{ link \| utm('mastodon') }}` | Append tracking params to a URL: utm(source, medium=, campaign=, term=, content=) |
| `{{ item['tags'] \| hashtags(exclude='internal,heartbeat') }}` | Convert a tag list to #hashtags, dropping the listed ones (comma/whitespace separated) |
| `{{ content \| strip_hashtags }}` | Remove inline `#hashtags` from text (useful for Mastodon RSS feeds). Leaves URL fragments (`#section`) and numeric refs (`#123`) intact |

Legacy spellings `{{ date:iso }}` and `{{ date:short }}` keep working.

Examples:

```
{% if summary %}{{ title }} - {{ summary | truncate(90) }}{% else %}{{ title }} {{ link }}{% endif %}
{{ title }} by {{ author | default('unknown', true) }} {{ link }}
{{ feed_name }}: {{ title }} {{ link }}
[{{ categories['item-category-type'] }}] {{ title }}
{{ categories['item-category-uid'] }} {{ link }}
fino al {{ item.expires | date_short }}
```

The echo form has a **Preview** button that renders the current template
against the feed's three most recent items, and template syntax errors are
rejected at save time. Rendered posts longer than the platform limit are
truncated before posting (500 chars Mastodon, 300 graphemes Bluesky;
micro.blog has no hard cap); use `| truncate(N)` to control where the cut
happens. Date filters (`| date_short`, `| date_iso`) accept ISO 8601 and
RFC 822 strings — useful for date-like fields that are not the item's
main `{{ date }}`.

## Architecture

FeedEcho is ~19,000 lines of Python across 27 focused modules — no ORM, no build step. The shape:

- `app.py` — FastAPI routes, auth middleware, OAuth callbacks
- `database.py` — dual-dialect storage layer (SQLite WAL / Postgres) with idempotent migrations
- `feed_parser.py` — feed fetching with SSRF validation, size caps, and normalized item shapes
- `scheduler.py` — the dispatch engine: per-feed polling, atomic post claims, retries, drip/digest queues
- `mastodon.py` / `bluesky.py` / `microblog.py` / `matrix.py` / `discord.py` / `webhook.py` / `github.py` — one client module per destination
- `oauth.py` — Mastodon OAuth 2.0 flow with signed state
- `reader` views live in `app.py` + `templates/reader*.html` + `static/js/app.js` (folders, unread/star state, saved searches, compose desk)
- `plans.py` / `invites.py` — hosted-mode plan limits and registration gating (dormant in self-hosted mode)
- `template_engine.py` — sandboxed Jinja2 rendering
- `email_sender.py` — SMTP dispatch

Contributors: the tests are the best documentation — each module has a suite covering its behavior edge cases, and CI runs all of them plus a live Postgres job on every pull request.

## Security

FeedEcho handles OAuth tokens, Bluesky app passwords, and posts to your connected accounts. Here's what it does and doesn't do:

### SSRF protection

Feed URLs are validated before fetching, and every redirect hop is validated too. The SSRF filter blocks non-http(s) schemes, embedded credentials, and any address in private, loopback, link-local, or reserved ranges — including addresses that hostnames resolve to, with connections pinned to the validated address so DNS can't be flipped between check and fetch.

This prevents pointing FeedEcho at cloud metadata endpoints, internal services, or localhost.

### Web UI authentication

FeedEcho uses shared-secret authentication via the `FEEDECHO_AUTH_TOKEN` environment variable:

- **If set**: all requests must include the token as either a cookie (set by the login page at `/login`) or an `X-Auth-Token` header (for API/programmatic access). Unauthenticated browser requests are redirected to `/login`; API requests get 401.
- **If unset**: the app **refuses to start**. A bare `docker run` or source install binds `0.0.0.0`, and starting unauthenticated there would expose the full UI to anyone who can reach the port. To run without auth on purpose (behind your own authenticated reverse proxy, or on a private bind), set `FEEDECHO_ALLOW_INSECURE=1` — the app then boots with a startup warning and auth fully disabled.

Only the endpoints that require unauthenticated access (OAuth callback, health check, static assets) are exempt from auth — everything else requires the session or token.

### OAuth flow

- The OAuth state parameter is **HMAC-signed and verified with a constant-time comparison**. The signature covers both the nonce and the instance, preventing CSRF and tampering with the instance field. A forged state token without the secret is rejected.
- The callback URL is configurable via the `FEEDECHO_CALLBACK_URL` environment variable. If unset, it is derived from `FEEDECHO_BASE_URL` (`<base>/oauth/callback`), and only falls back to `https://feedecho.example.com/oauth/callback` when neither is set. Self-hosters should set one of the two.
- Mastodon shows an application name on every post, linked to the `website` recorded when FeedEcho registered its OAuth app on your instance. That website is `FEEDECHO_APP_WEBSITE` if set, otherwise `FEEDECHO_BASE_URL`, otherwise the project repo. Both the website and the callback URL are stored alongside the cached client credentials in `oauth_apps`, and changing either re-registers the app on the next connect — Mastodon's API has no way to edit an existing registration, so a drifted callback URL would otherwise fail as a redirect mismatch. **Already-connected accounts keep the old link** — their access token is bound to the old app registration, so reconnect the account to update what appears on new posts.

### Secrets handling

- **Mastodon OAuth tokens, Bluesky app passwords and session JWTs, micro.blog app tokens, Matrix access tokens, Telegram bot tokens, Discord webhook URLs, GitHub personal access tokens, and OAuth client secrets** are scoped credentials — revoke any of them at the source platform without touching your main passwords. At rest they are encrypted (Fernet) whenever `FEEDECHO_CREDENTIAL_KEY` is set — required in multi-tenant mode, optional in single-tenant mode, where it keeps copied database backups from being credential dumps. Keep the key stable once set: rows encrypted under it are unreadable without it (reconnect the affected accounts if you lose it). Without a key, single-tenant mode stores credentials plaintext because you own the database and the encryption key would live beside it.
- **SMTP passwords** are stored server-side and are **masked** in the web UI; saving the masked placeholder preserves the existing password.
- FeedEcho **does not** log tokens, passwords, or secrets to the application log. Log messages contain echo IDs, feed names, and error messages only.
- **An export file is a credential dump.** Export decrypts every stored credential on purpose — an export that omitted tokens would be useless for moving an account — so the downloaded JSON holds your GitHub personal access tokens and every other destination credential in plaintext. Store and transfer it accordingly, and delete it once the migration is done.
- The `FEEDECHO_AUTH_TOKEN` env var doubles as the HMAC signing key for OAuth state tokens if set, so a single secret secures both layers.

### Input handling

- Feed content from external RSS/Atom/JSON feeds is treated as untrusted. HTML is stripped to plain text before posting to Mastodon. Feed item titles and URLs are never rendered as HTML in the UI without Jinja2 autoescaping.
- Templates render in a sandboxed Jinja2 environment — no `eval()`, no code execution path. A malformed template produces a validation error at save time, not a security hole.
- Feed fetches are capped at 10 MB to prevent memory exhaustion from hostile feeds.
- All rendered output is Jinja2-autoescaped; user-facing JS keeps untrusted markup out of the DOM.

### Network

- All outbound HTTP uses httpx with bounded timeouts (30 s by default, 60 s for Mastodon media uploads). FeedEcho makes requests to: the feed URL and any images in it (user-provided), the APIs of the destinations you connect — Mastodon instances, Bluesky's AppView/PDS/PLC directory, micro.blog's Micropub endpoints, your Matrix homeserver, Discord and generic webhook URLs (all user-provided) — and the SMTP server (admin-configured). No telemetry, no phone-home, no analytics.
- With `FEEDECHO_ALLOW_INSECURE=1` (no `FEEDECHO_AUTH_TOKEN`), FeedEcho is designed to run behind a reverse proxy or tunnel (Cloudflare Tunnel, nginx, etc.) with access control at the network layer. The built-in auth is the default; the flag exists for operators who enforce access at the network layer instead.

### Configuration

| Environment variable | Purpose | Default |
|---------------------|---------|---------|
| `FEEDECHO_AUTH_TOKEN` | Shared-secret auth token (enables login page + API auth, also signs OAuth state) | Unset — startup refused unless `FEEDECHO_ALLOW_INSECURE=1` |
| `FEEDECHO_ALLOW_INSECURE` | Boot single-user mode with no auth at all | Unset (auth required) |
| `FEEDECHO_CREDENTIAL_KEY` | Fernet key encrypting third-party credentials at rest | Unset (plaintext in single mode; required in multi mode) |
| `FEEDECHO_CALLBACK_URL` | Public URL for OAuth callback | `<FEEDECHO_BASE_URL>/oauth/callback`, else `https://feedecho.example.com/oauth/callback` |
| `FEEDECHO_TUMBLR_CLIENT_ID` | Tumblr OAuth 2.0 client ID (OAuth consumer key) | Unset (Tumblr OAuth connect disabled) |
| `FEEDECHO_TUMBLR_CLIENT_SECRET` | Tumblr OAuth 2.0 client secret | Unset (Tumblr OAuth connect disabled) |
| `FEEDECHO_TUMBLR_CALLBACK_URL` | Public URL for Tumblr OAuth 2.0 callback | `<FEEDECHO_BASE_URL>/oauth/tumblr/callback`, else request origin |
| `FEEDECHO_APP_WEBSITE` | Website registered with the Mastodon OAuth app (the link on posts) | `FEEDECHO_BASE_URL`, else `https://github.com/jcrabapple/feedecho` |
| `FEEDECHO_DB_PATH` | Path to SQLite database | `./feedecho.db` |

### Operator hardening notes

For a public deployment, run FeedEcho behind an authenticated reverse proxy, restrict filesystem access to the server, keep the host patched, and back up the data directory. Secrets stored by the app are scoped platform credentials — revoke any of them at the source platform without affecting your main passwords.

## Deployment

### systemd user service

```ini
[Unit]
Description=FeedEcho
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/feedecho
ExecStart=%h/feedecho/.venv/bin/python -m uvicorn app:app --host 0.0.0.0 --port 8453
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

### Cloudflare Tunnel

For public access with HTTPS, use a Cloudflare Tunnel:

```bash
cloudflared tunnel create feedecho
cloudflared tunnel route dns <TUNNEL_ID> feedecho.yourdomain.com

cat > ~/.cloudflared/feedecho.yml << 'EOF'
tunnel: feedecho
credentials-file: ~/.cloudflared/<TUNNEL_ID>.json

ingress:
  - hostname: feedecho.yourdomain.com
    service: http://127.0.0.1:8453
  - service: http_status:404
EOF
```

If using OAuth, set `FEEDECHO_CALLBACK_URL` to your public URL:

```bash
export FEEDECHO_CALLBACK_URL="https://feedecho.yourdomain.com/oauth/callback"
export FEEDECHO_AUTH_TOKEN="your-secret-token"  # required unless FEEDECHO_ALLOW_INSECURE=1
```

## Hosted version

FeedEcho is also run as a hosted service with accounts, plans, and a
free trial at [feedecho.net](https://feedecho.net). The self-hosted,
single-tenant mode documented here is the complete cross-posting product;
hosted-specific machinery (accounts, billing, quotas) is not part of the
self-hosted distribution.

## Testing

```bash
source .venv/bin/activate
FEEDECHO_MODE=single python -m pytest tests/ -v
```

CI additionally runs a multi-mode suite and a live Postgres dialect suite on every push.

## License

MIT

Built with the assistance of open source/open weight LLMs and reviewed by Claude.
