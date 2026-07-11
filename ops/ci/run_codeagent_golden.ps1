$ErrorActionPreference = "Stop"
$env:CODEAGENT_GOLDEN_OFFLINE = "1"

python -m app.cli.evaluate_golden_scenarios `
  --catalog tests/fixtures/codeagent_golden_scenarios.json `
  --output-dir build/golden `
  --min-coverage 0.80 `
  --require-p0 1.0

$exitCode = $LASTEXITCODE
if ($exitCode -ne 0 -and (Test-Path "build/golden/golden-diff.md")) {
  Get-Content "build/golden/golden-diff.md"
}

exit $exitCode
