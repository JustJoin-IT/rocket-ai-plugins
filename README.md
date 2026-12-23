# Rocket LLM plugins

Plugins that bring a candidate's Rocket account into AI assistants. One plugin folder serves both **Claude Code**
(`.claude-plugin/plugin.json`) and **Codex** (`.codex-plugin/plugin.json`) with one shared `skills/` folder. The Claude
marketplace is `.claude-plugin/marketplace.json`, the Codex one `.agents/plugins/marketplace.json`; both are named
`rocket`.

| Plugin | What it does |
|---|---|
| [`rocket-id`](plugins/rocket-id/README.md) | Rocket ID MCP (`https://mcp.rocket.id`): job search ranked against the profile, career profile and career identity, recruitment board, salary data, identity verification, Rocket ID Wrapped. Skills: `job-search`, `career-identity`, `wrapped`. |

## Install

```bash
# Claude Code
claude plugin marketplace add JustJoin-IT/rocket-ai-plugins
claude plugin install rocket-id@rocket

# Codex
codex plugin marketplace add JustJoin-IT/rocket-ai-plugins
codex plugin add rocket-id@rocket
```

## Changing a plugin

- Any change inside `plugins/<name>/` needs a new version, the same in both manifests and in
  `.claude-plugin/marketplace.json`. The `Check plugins` workflow fails a pull request without it.
- Run the checks locally: `claude plugin validate --strict --profile directory plugins/rocket-id` and
  `node scripts/check.mjs`.

## Release

A merge to `main` publishes every plugin version that has no release yet: tag `<plugin>-v<version>` with
`<plugin>-claude-<version>.zip` and `<plugin>-codex-<version>.zip`. Submitting a package to the Claude or ChatGPT
plugin directory stays a manual, approved step.
