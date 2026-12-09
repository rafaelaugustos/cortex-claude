# Changelog

## 0.16.0

- Unused memories lose retrieval priority. By default, eligible memories retire after 90 idle days and remain recoverable for another 30 days before deletion. Explicit user rules, unresolved lesson conflicts and pinned items are protected. Use `cortex-claude retention list` to inspect retired items and `retention revive` to recover one.
- The recovery queue imports pending operations and receipts into SQLite. Each batch commits before its legacy files are removed. Verified backups include the compact queue.
- Fact search uses an indexed substring lookup. Projects can keep more than 20 sourced notes. The daemon prunes ignored directories during indexing and bounds its database connection cache.
- The dashboard separates Claude and Codex token usage, cache reads and writes, native file reads and shell calls. Run `cortex-claude learning import-codex` to import provider counters for previously observed Codex sessions. The complex-task context budget is configurable and defaults to the existing 180-token budget.

## 0.15.0

- Claude Code and Codex can announce a newer stable release at session start and show the upgrade command for your installation. To opt in when upgrading from 0.14.0 with uv, run `uv tool upgrade cortex-claude && cortex-claude setup --update-notices`. With pip, upgrade in the environment where you installed Cortex and then run `cortex-claude setup --update-notices`. The background check contacts PyPI at most once a day, and each release is announced once across both clients.
- Prompt hooks reuse the running Cortex daemon. A local fallback handles a busy or unavailable daemon, and a retry can recover the reply after a disconnect without spending the session's memory budget twice.
- Recovery tools and the daemon load archive and model dependencies when an operation needs them, which reduces startup work.
- Hooks accept complete UTF-8 JSON events up to 8 MiB and report malformed or oversized input in the health dashboard.

## 0.14.0

- Add an isolated, cross-process memory proof to the recovery CLI and Mavis dashboard. Test results never mark real client hooks active.
- Show capture, durable save, and context delivery separately for Claude and Codex.
- Extract a bounded static project map, including Vue script blocks, with file/line evidence and explicit coverage limits.
- Reuse unchanged analysis, remove obsolete code evidence, and queue source-dependent conclusions for review without automatically confirming them.
- Sample service health every minute and retain a bounded history of incidents and recovery.
- Close SQLite handles explicitly after health checks, backups and HTTP requests, preventing long-running dashboards from exhausting file descriptors. Retry transient launchd registration failures during service installation.
- Evaluate Codex and Claude using independent task graders, separate stores and actual provider token counters. Preserve neutral and regressing token results.
- Verify reproducible wheels, bundled dashboard assets, and 0.13.0 → 0.14.0 → 0.13.0 → 0.14.0 compatibility in an isolated installation.

Client-side Codex hook authorization remains a separate user-controlled step. Local backups do not protect against loss of the disk. Static analysis, model recall, and measured token savings remain bounded by their reported evidence.
