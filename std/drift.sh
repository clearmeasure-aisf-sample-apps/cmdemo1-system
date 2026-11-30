#!/usr/bin/env bash
# Pipeline standard drift check (docs/pipeline-standard.md, rollout step 1c; run by .github/workflows/std-drift.yml). Read-only: for every repository that
# system.json says follows a pipeline standard (active deployables plus pipelineRepositories), check on its default
# branch that
#   pin       a workflow calls cmdemo1-system/.github/workflows/std-ci.yml@<declared std-vN> (std-ref, if set, matches)
#   config    pipeline.json exists and declares the baselines the gates need (coverage, CRAP, Qodana)
#   gates     no gate is switched off: no continue-on-error next to the std-ci call, Qodana n/a only without code
#   ruleset   the default branch requires a pull request and the "<job> / Pipeline result" check
# and, for each declared standard, that the std-vN tag exists and keeps the integration build cap at <= 10 minutes.
# Writes a Markdown report to $REPORT (default ./std-drift.md); exits 1 when anything drifted.
# Needs: gh (GH_TOKEN with read access to the repositories; all cmdemo1 repositories are public), jq.
set -euo pipefail

ORG="${ORG:-clearmeasure-aisf-sample-apps}"
SYSTEM_JSON="${SYSTEM_JSON:-system.json}"
STD_DIR="${STD_DIR:-std}"
REPORT="${REPORT:-std-drift.md}"
STD_REPO="${STD_REPO:-$ORG/cmdemo1-system}"
CAP_MAX=10

findings=0
: > "$REPORT"
finding() { findings=$((findings + 1)); echo "- **$1**: $2" >> "$REPORT"; echo "DRIFT $1: $2" >&2; }
ok() { echo "ok $1: $2" >&2; }

# raw <repo> <ref> <path>: file contents, or empty with status 1 when absent.
raw() { local out; out=$(gh api -H "Accept: application/vnd.github.raw" "repos/$ORG/$1/contents/$3?ref=$2" 2>/dev/null) || return 1; printf '%s\n' "$out"; }

targets=$(jq -r '
  [(.deployables[] | select((.retired // false) | not) | {repository, pipelineStandard: (.pipelineStandard // "")}),
   ((.pipelineRepositories // [])[] | {repository, pipelineStandard: (.pipelineStandard // "")})]
  | unique_by(.repository)[] | "\(.repository)\t\(.pipelineStandard)"' "$SYSTEM_JSON")

# ---- The standards themselves -------------------------------------------------------------------------------------
for std in $(echo "$targets" | cut -f2 | sort -u); do
  [ -n "$std" ] || continue
  file="$STD_DIR/$std.json"
  if [ ! -f "$file" ]; then finding "$std" "declared in system.json but $file does not exist"; continue; fi
  cap=$(jq -r '.gates.integrationBuild.timeoutMinutes // empty' "$file")
  if [ -z "$cap" ] || [ "$cap" -gt "$CAP_MAX" ]; then finding "$std" "integrationBuild.timeoutMinutes is '${cap:-missing}', the cap is $CAP_MAX"; fi
  if ! gh api "repos/$STD_REPO/git/refs/tags/$std" >/dev/null 2>&1; then
    finding "$std" "tag $std does not exist in $STD_REPO, so nothing can pin it"
  else
    ci=$(gh api -H "Accept: application/vnd.github.raw" "repos/$STD_REPO/contents/.github/workflows/std-ci.yml?ref=$std" 2>/dev/null || true)
    tm=$(printf '%s\n' "$ci" | awk '/^  build-test:/{b=1} b && /timeout-minutes:/{print $2; exit}')
    if [ -z "$tm" ] || [ "$tm" -gt "$CAP_MAX" ]; then finding "$std" "std-ci.yml at $std has build-test timeout-minutes '${tm:-missing}', the cap is $CAP_MAX"; else ok "$std" "cap $tm min"; fi
  fi
done

# ---- Each repository ----------------------------------------------------------------------------------------------
while IFS=$'\t' read -r repo std; do
  [ -n "$repo" ] || continue
  if [ -z "$std" ]; then finding "$repo" "system.json gives it no pipelineStandard"; continue; fi
  branch=$(gh api "repos/$ORG/$repo" -q .default_branch 2>/dev/null || true)
  if [ -z "$branch" ]; then finding "$repo" "repository not readable"; continue; fi

  # pin
  pinned=""; callers=""
  for wf in $(gh api "repos/$ORG/$repo/contents/.github/workflows?ref=$branch" -q '.[] | select(.name | test("\\.ya?ml$")) | .path' 2>/dev/null); do
    body=$(raw "$repo" "$branch" "$wf" || true)
    pins=$(printf '%s\n' "$body" | grep -oE 'cmdemo1-system/\.github/workflows/std-ci\.yml@[A-Za-z0-9._/-]+' | sed 's/.*@//' | sort -u || true)
    [ -n "$pins" ] || continue
    callers="$callers $wf"
    for p in $pins; do
      if [ "$p" = "$std" ]; then pinned="$p"; else finding "$repo" "$wf pins std-ci@$p, system.json declares $std"; fi
    done
    refs=$(printf '%s\n' "$body" | grep -E '^\s*std-ref:' | awk '{print $2}' | tr -d "\"'" | sort -u || true)
    for r in $refs; do [ "$r" = "$std" ] || finding "$repo" "$wf passes std-ref $r, system.json declares $std"; done
    if printf '%s\n' "$body" | grep -qE '^\s*continue-on-error:\s*true'; then finding "$repo" "$wf has continue-on-error: true (a gate must not be skippable)"; fi
  done
  if [ -z "$callers" ]; then finding "$repo" "no workflow on $branch calls std-ci (not on the standard yet)"; elif [ -n "$pinned" ]; then ok "$repo" "pinned $pinned in$callers"; fi

  # config and baselines
  cfg=$(raw "$repo" "$branch" pipeline.json || true)
  if [ -z "$cfg" ] || ! echo "$cfg" | jq -e . >/dev/null 2>&1; then
    finding "$repo" "pipeline.json missing or not JSON on $branch"
  else
    lang=$(echo "$cfg" | jq -r '.language // ""')
    if [ "$lang" = "powershell" ]; then
      # std-v1.3 profile: coverage, CRAP and Qodana are declared "n/a: <reason>"; G2 ratchets against the PSScriptAnalyzer baseline.
      for key in coverage crap qodana; do
        val=$(echo "$cfg" | jq -r --arg k "$key" '.[$k] | if type == "string" then . else "" end')
        case "$val" in "n/a: "?*) ;; *) finding "$repo" "pipeline.json $key must be 'n/a: <reason>' in the powershell profile (found '${val:-not a string}')" ;; esac
      done
      keys="psscriptanalyzer.baselineFile"
    else
      keys="coverage.baselineFile crap.baselineFile qodana.baseline"
    fi
    for key in $keys; do
      val=$(echo "$cfg" | jq -r --arg k "$key" 'try getpath($k | split(".")) catch "" | . // ""')
      if [ "$val" = "n/a" ] && [ "$key" = "qodana.baseline" ] && [ "$lang" = "none" ]; then continue; fi
      if [ -z "$val" ] || [ "$val" = "n/a" ]; then finding "$repo" "pipeline.json $key is '${val:-missing}' (the gate would be skipped)"; continue; fi
      raw "$repo" "$branch" "$val" >/dev/null || finding "$repo" "pipeline.json $key points at $val, which is not on $branch"
    done
  fi

  # ruleset / branch protection
  rules=$(gh api "repos/$ORG/$repo/rules/branches/$branch" 2>/dev/null || echo '[]')
  echo "$rules" | jq -e 'any(.[]; .type == "pull_request")' >/dev/null || finding "$repo" "$branch does not require a pull request"
  echo "$rules" | jq -e 'any(.[]; .type == "required_status_checks" and any(.parameters.required_status_checks[]?; .context | test("(^|/ )Pipeline result$")))' >/dev/null \
    || finding "$repo" "$branch does not require the '<job> / Pipeline result' check"
done <<< "$targets"

if [ "$findings" -eq 0 ]; then
  echo "No pipeline-standard drift." >> "$REPORT"
  echo "No pipeline-standard drift." >&2
  exit 0
fi
sed -i "1i $findings finding(s):\n" "$REPORT"
exit 1
