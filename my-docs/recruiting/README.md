# Recruiting corpus — Nursing Mastery content inventory

The researcher's map of our own recruiting surface: what exists on
www.nursingmastery.com, what each page is for, and where the gaps are.
Research runs with the **Recruiting** scope read this folder, and the
Audience tab renders it for the team.

## What lives here

- `content-inventory.md` — every nursingmastery.com section, with how many pages
  it has and the first of them. The hosted API rewrites it from the site's
  sitemap once a day (`backend/server/hlt_live_notes.py`); the copy in the
  repository is what it falls back to.

- Strategy notes, positioning docs, and competitor teardowns — drop any
  markdown file here and commit; it becomes research context on deploy.

## The questions this corpus exists to answer

- "Which of our pages should rank for X?"
- "Where are our content gaps vs. the best recruiting content on earth?"
- "Does anything we published contradict what nurses actually say?"
  (cross-checked against `../audience/`)
