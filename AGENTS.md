# AGENTS.md

Guidance for Antigravity in this repo (kabroda.com).

## Read `CLAUDE.md` first
Since 2026-12-05 the site runs two things only: Core Switch (automated long-term BTC) and MetaSignals alerts (paper
desk). Short-term trading stays in TradingView (KB indicators + TradingView's own alerts); no receiver here. Everything else (Traveler, Gravity Map, Alt Matrix,
CME, the dashboard) was removed; it's recoverable from git tag `archive/pre-strip-2026-12-05`. `CLAUDE.md` has the
file map, rules, environment variables and database conventions. Read it even though it's named for Claude Code;
this file doesn't repeat it. Nothing deploys without Andy's explicit go.

## Cross-Agent Handoff

This project uses AGENT_LOG.md for asynchronous handoff notes between Claude
Code and DeepSeek/Antigravity. Read it before starting work; append entries,
never edit past ones. Full convention: ~/.claude/CLAUDE.md (global).
