#!/usr/bin/env bash
# G3+G4 of the pipeline standard for this repository (std-ci, language powershell; rollout step 13): the rule and
# planner tests env-checks runs, plus the offline tests no PR ran before (auto-promote's ran only inside its own
# scheduled job, which is how #1361's nested-array bug reached main; fixed in #1363). None needs a credential. G1 (PowerShell parse, Bicep build, Terraform
# validate), G2 (PSScriptAnalyzer ratchet), G6 (CodeQL for actions) and G8 (secret scan) are std-ci's own jobs.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
for t in \
  scripts/test-system.ps1 \
  scripts/test-ui-feature-toggles.ps1 \
  scripts/test-update-deployable.ps1 \
  scripts/test-pin-version.ps1 \
  scripts/test-verify-environment.ps1 \
  scripts/test-container-revert.ps1 \
  scripts/workitems/test-write-workitems.ps1 \
  scripts/test-factory-wake.ps1 \
  scripts/test-test-runner.ps1 \
  scripts/test-pool.ps1 \
  scripts/test-pool-manager.ps1 \
  scripts/auto-promote/test-ui-auto-promote.ps1 \
  scripts/test-apply-environment.ps1 \
  scripts/test-static-revert.ps1 \
  scripts/test-capability-rollback-window.ps1 \
  scripts/test-supersede-queued-deployments.ps1 \
  scripts/test-write-delivery.ps1 \
  scripts/test-deploy-staticwebapp.ps1 \
  scripts/test-deploy-storagewebsite.ps1 \
  scripts/test-octopus-reads.ps1 \
  scripts/test-environment-rollback.ps1; do
  echo "== $t"
  pwsh -NoProfile -File "$t"
done
echo "== factory/pi (python unittest)"
python3 -m unittest factory/pi/test_item_loop.py factory/pi/test_gpu.py
