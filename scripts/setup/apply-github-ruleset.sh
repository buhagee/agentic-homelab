#!/usr/bin/env bash
# Apply the protected-main ruleset and enable secret scanning on a repository.
# Usage: bash scripts/setup/apply-github-ruleset.sh owner/repo
set -euo pipefail

REPO="${1:?usage: apply-github-ruleset.sh owner/repo}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
policy="${SCRIPT_DIR}/github-main-ruleset.json"
endpoint="repos/${REPO}/rulesets"

ruleset_id="$(
  gh api --paginate "${endpoint}?includes_parents=false&per_page=100" |
    jq -ser --arg repo "$REPO" --slurpfile policy "$policy" '
      if length == 0 or any(.[]; type != "array") then error("Expected ruleset pages from GitHub") else add end
      | if any(.[]; (.name | type) != "string" or .name == "") then error("Expected named rulesets") else . end
      | map(select(.name == $policy[0].name))
      | if length == 0 then "absent"
        elif length == 1 and .[0].source_type == "Repository"
          and (.[0].source | ascii_downcase) == ($repo | ascii_downcase)
          and .[0].target == $policy[0].target and (.[0].id | type) == "number"
        then .[0].id
        else error("Could not identify a single matching repository-owned branch ruleset")
        end'
)"

if [[ "$ruleset_id" == absent ]]; then
  gh api --method POST "$endpoint" --input "$policy"
else
  gh api --method PUT "${endpoint}/${ruleset_id}" --input "$policy"
fi

gh api --method PATCH "repos/${REPO}" \
  -f 'security_and_analysis[secret_scanning][status]=enabled' \
  -f 'security_and_analysis[secret_scanning_push_protection][status]=enabled'

echo "Applied main-protection ruleset and secret scanning to ${REPO}"
