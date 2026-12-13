# Katana versions

Newest first. Bump `VERSION` in [factory/version.py](../factory/version.py) with every committed change (patch for
fixes, minor for features); the dashboard header shows it as `vX.Y.Z`.

## 0.2.0
- Telegram notifications: run events, plus one live status message per run edited as stages start, finish, fail or
  send work back. Bot token in the system secret store.
- Version shown in the dashboard header.

## 0.1.0
- Baseline: BA → Architect → Security → Developer → Tester/Security/Reviewer → quality gate pipeline, deterministic and
  full-auto modes, gates, git publishing, budgets, desktop and Teams notifications, dashboard, background service.
