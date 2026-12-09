---
name: recall-history
description: >
  Look up the user's saved life history with cited Recall evidence. Use when asked
  who a client, coworker, friend, or family contact is, how they are connected,
  when they last talked, what happened with an infrequent project, or what was
  said about kids' obligations, appointments, and milestones. Also use when asked
  what messages are waiting on the user, what they have not answered, or who they
  owe a reply across Slack, Telegram, iMessage, Google Messages and email.
  Read-only local person/project/search/waiting commands; keep ambiguous identities
  separate and disclose stale or missing capture.
compatibility: Requires a Recall checkout, Bash, Nix, and an existing local search index.
---

# Recall history

Read `workflow.org` in this skill directory before searching. Resolve bundled
paths relative to this skill, not the current project. This skill queries saved
evidence; it does not run ingestion, journal generation, or identity changes, and
it never sends or drafts replies.
