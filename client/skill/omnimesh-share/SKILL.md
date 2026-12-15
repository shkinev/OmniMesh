---
name: omnimesh-share
description: >-
  Publish HTML or Markdown files to OmniMesh ({{BASE_URL}}) and
  return a private, non-indexed (noindex) temporary link that can be one-time
  or multi-use with a configurable TTL. Use whenever the user asks to share,
  publish, host, or send a link to an HTML page, interactive diagram, report,
  or Markdown document (e.g. "выложи HTML", "дай ссылку на отчёт", "разовая
  ссылка", "опубликуй в OmniMesh", "share html/md").
---

# OmniMesh Share (HTML / Markdown)

Publish `.html`, `.htm`, or `.md` documents to OmniMesh and return a private temporary link (`/s/...`) that is blocked from search engine indexing (`robots.txt` + `X-Robots-Tag: noindex` + `<meta name="robots">`).

- **HTML files** run interactively (JS, CSS, SVG, Canvas, exports) inside a browser sandbox (`CSP: sandbox` without `allow-same-origin`).
- **Markdown files** render cleanly in a sanitized reader with copy/download buttons.
- **One-time links** (`--one-time`) use a confirmation button gate so messenger preview bots (Telegram, Slack, WhatsApp) cannot accidentally burn the link before the user opens it.

## Quick Start

Run the bundled zero-dependency Python script (`scripts/publish.py`, relative to this skill directory):

```bash
# Multi-use link valid for 24 hours (default)
python scripts/publish.py ./report.html --title "Отчёт"

# One-time link valid for 1 hour
python scripts/publish.py ./secret-notes.md --one-time --ttl 1h --title "Заметки"

# Limited to 5 views, valid for 7 days
python scripts/publish.py ./architecture.html --max-views 5 --ttl 7d --title "Архитектура"

# Publish Markdown or HTML directly without creating a file on disk
python scripts/publish.py --filename summary.md --text "# Итог\n\nГотово." --ttl 24h
```

## Parameters

| Flag | Default | Description |
|---|---|---|
| `path` (positional) | — | Path to a local `.html`, `.htm`, or `.md` UTF-8 file |
| `--filename NAME` | basename of `path` | Filename (required when using `--text` or `--stdin`; must end in `.html`, `.htm`, or `.md`) |
| `--text CONTENT` | — | Publish inline text directly instead of reading a file |
| `--stdin` | `false` | Read UTF-8 content from standard input |
| `--title TITLE` | filename | Human-readable document title |
| `--one-time` | `false` | Single-use link (`max_views=1`, protected by open-button gate) |
| `--max-views N` | unlimited | Allow up to `N` views (`1..100000`) |
| `--ttl DURATION` | `24h` | Time-to-live: minutes (e.g. `60`) or suffix `m`/`h`/`d` (e.g. `15m`, `6h`, `7d`; range `1m`..`90d`) |
| `--json` | `false` | Output raw JSON response from OmniMesh |

## Configuration

`scripts/publish.py` reads credentials in this order:
1. Environment variables: `OMNIMESH_SHARE_TOKEN` (or `OMNIMESH_TOKEN`) and `OMNIMESH_URL` (default: `{{BASE_URL}}`).
2. User config file: `~/.omnimesh/share.env` with `OMNIMESH_URL=...` and `OMNIMESH_SHARE_TOKEN=om_pub_...`.

If credentials are missing, instruct the user to create a key at `{{BASE_URL}}/shares` and save it in `~/.omnimesh/share.env`.

## Agent Workflow & Safety Rules

1. **Choose sensible defaults if the user did not specify them**:
   - Default TTL: `24h` (or match what the user asked: e.g. «на час» → `1h`, «на неделю» → `7d`).
   - Default view mode: multi-use unless the user asks for «разовая» / «одноразовая» / «на один просмотр» → pass `--one-time`, or a specific number → pass `--max-views N`.
2. **Never publish secrets unless explicitly requested**: double-check that `.env`, private keys, credentials, or raw database dumps are not accidentally included in the published HTML/MD.
3. **Report clearly to the user**: return the clickable link (`{{BASE_URL}}/s/...`), format (`HTML`/`MD`), view limit (одноразовая / до N просмотров / без лимита), and expiration timestamp (`expires_at`).
4. **Do not commit** temporary local `.html`/`.md` files or tokens into the user's git repository.
