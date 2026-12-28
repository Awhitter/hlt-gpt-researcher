#!/usr/bin/env bash
# List the safety fixes upstream has and this fork lacks. Exits 1 when any are waiting.
# Usage: upstream-waiting.sh <ours> <upstream>
set -euo pipefail
ours=$(git rev-parse "$1") upstream=$(git rev-parse "$2")
ported=.github/upstream-ported.txt
safety='secur|cve-|ghsa|ssrf|xss|sanitiz|inject|traversal|untrusted|credential|redirect|private|unsafe|vulnerab'

behind=$(git rev-list --count "$ours..$upstream")
waiting=$(git log --no-merges --format='%H %s' "$ours..$upstream" |
  { grep -iE "$safety" || true; } |
  while read -r sha subject; do
    grep -q "^${sha:0:8}" "$ported" || echo "- [${sha:0:8}](https://github.com/assafelovic/gpt-researcher/commit/$sha) $subject"
  done)

{
  echo "Upstream has $behind commits we don't have."
  echo
  if [ -n "$waiting" ]; then
    echo "### Safety fixes to bring over"
    echo
    echo "$waiting"
    echo
    echo "When one is in, covered by our own code, or not about us, add its commit to \`$ported\`."
  else
    echo "Every safety fix among them is dealt with."
  fi
} | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"

[ -z "$waiting" ]
