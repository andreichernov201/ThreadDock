# Working on ThreadDock

## Git identity for automated work

- The repository owner has authorized agents (including dot, Codex and any
  delegated agents) to make project changes under the owner's Git identity.
  Every new agent-created commit must use the following author and committer:

  ```sh
  git config --local user.name andreichernov201
  git config --local user.email 109844848+andreichernov201@users.noreply.github.com
  ```

- Before committing, verify both `git var GIT_AUTHOR_IDENT` and
  `git var GIT_COMMITTER_IDENT`; correct any environment overrides. Before
  pushing, verify the author and committer of each new agent-created commit.
  If the required identity cannot be used, stop and ask the owner instead of
  publishing under another identity.
- Never use agent or model names, invented email addresses, or bot accounts as
  Git authors or committers for agent-created changes. Do not insert agent
  `Co-authored-by` trailers or self-attribution in commit messages, pull requests,
  or project files. Use the owner's authorized GitHub connection for repository
  changes; do not forge third-party identities or bypass access controls.
- Preserve existing historical authors and genuine third-party attribution,
  licensing notices, and required provenance. GitHub's own merge/signature
  metadata is not an agent identity. Do not rewrite published history without
  the owner's explicit approval.

## Where changes belong

- `main.py` wires the application. `handlers/` handles Telegram updates, commands,
  callbacks and permission checks at the entry points.
- `services/` owns link resolution, downloading, media processing, queues and
  Telegram delivery. `storage/` owns the downloader's SQLite tables.
- `archive/` owns archive data, migrations, authentication, API and background
  tasks. `archive/web/` contains the Telegram Mini App and its demo data.
- Keep user-facing bot text in `core/texts.py` and Mini App text in
  `archive/web/texts.js`. Update the supported translations together.

Use the existing implementations and the [service contracts](docs/architecture.md).
Update the relevant documentation when a change alters a documented contract.

## Contracts to preserve

- Keep SQLite migrations compatible with existing data. The downloader and the
  archive share a database and own separate tables. Keep transactions short and
  synchronous, with no `await` inside them.
- For owner-facing archive API operations, derive ownership from the verified
  Telegram session and scope reads, writes, media, exports and deletions to that
  owner. Keep server-side authorization and CSRF checks on state-changing Mini App
  requests. Downloader access and archive access are checked independently.
- Keep protected, disappearing and view-once attachment flags as status
  metadata. Preserve the owner's access to available copies for viewing,
  downloading, delivery in Telegram and copying to the configured private vault.
  Availability depends on the saved copy or the file Telegram makes available.
- Preserve ordering within each conversation and deduplication across mirrored
  Business updates. Recheck permissions before delivery. A restart can resume
  pending work, but an uncertain Telegram send must not trigger an automatic resend.
- Keep inline delivery in step with the regular downloader when adding or changing
  supported links, formats, or delivery options. Share extraction and rendering
  for videos, photos, albums, slideshows, audio and other supported media. If an
  inline result cannot carry the complete output, provide a clear way to use
  regular delivery for that link. Preserve every item in its original order.
- Use `PublicHttp` or `SafeProxy` for external media. Give FFmpeg local files only.
  Keep permanent archive files independent of the downloader's expiring cache.
- Use synthetic fixtures and temporary databases. Keep `.env`, `secrets/`, `data/`
  and `.deploy-work/` out of fixtures. Keep tokens, cookies, private URLs and
  message content out of commits, test logs and screenshots.

## Choose checks by what changed

For Python lint, formatting and unit tests, use Python 3.12+ and uv. These checks
can run with temporary data and without a Telegram token, Docker or VPS access.

```sh
uv sync --locked
uv run python scripts/check.py
```

For media or Mini App changes, set up FFmpeg/ffprobe, Deno 2, Node.js 24 and
Chromium as described in [CONTRIBUTING.md](CONTRIBUTING.md), or use the Dev Container.

```sh
uv run python scripts/check.py --full
```

| Change | What to verify |
| --- | --- |
| Archive repository, schema or API | Upgrade a database with existing records. With two owners, exercise the changed operation and check that one owner cannot access or change the other's data. See [archive tests](tests/test_archive.py) and [lifecycle tests](tests/test_archive_lifecycle.py). |
| Queues, retries or Business delivery | Cover restart recovery, delivery order or duplicate updates as applicable. Distinguish an explicit send failure from an uncertain result. See [queue tests](tests/test_ordered_queue.py) and [Business tests](tests/test_business_dedup.py). |
| Media extraction, cache or rendering | Run `--full` and exercise the affected path with a fixture. Use the [release checklist](docs/release-checklist.md) for live checks on the affected source, server or Telegram route. |
| Inline delivery | Check the affected format in regular delivery and inline, with and without a cached Telegram file. For results that require regular delivery, verify that the inline response directs the user there with the same link. |
| Mini App | Run `--full`. For visual changes, inspect the Playwright fixture at mobile and desktop widths. Check the altered interaction in [Playwright](tests/ui_smoke.cjs), including confirmation and the visible outcome for destructive actions. |

## Dependencies and delivery

- Change `pyproject.toml` and `uv.lock` together for Python dependencies. Keep
  `package.json` and `package-lock.json` in sync for browser tooling.
- Run the relevant checks before committing. Report results and skipped checks.
  Record fixture-based tests and live Telegram or source acceptance separately.
- Push feature branches and use repository CI. A PR or push to `main` runs checks
  only. Production deploy requires a separate owner dispatch on the current main
  SHA. Follow the [deployment guide](docs/deployment.md).
- For bot, Mini App and README copy, follow the [project text guide](CONTRIBUTING.md#тексты).
