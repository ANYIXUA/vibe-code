$ErrorActionPreference = "Stop"
# 强制 Golden 场景离线执行，防止 CI 意外访问外部服务。
$env:CODEAGENT_GOLDEN_OFFLINE = "1"

# 执行场景评估，并要求整体覆盖率至少 80%、P0 场景全部覆盖。
python -m app.cli.evaluate_golden_scenarios `
  --catalog tests/fixtures/codeagent_golden_scenarios.json `
  --output-dir build/golden `
  --min-coverage 0.80 `
  --require-p0 1.0

# 保留评估退出码，失败时输出差异报告后传递给 CI。
$exitCode = $LASTEXITCODE
if ($exitCode -ne 0 -and (Test-Path "build/golden/golden-diff.md")) {
  Get-Content "build/golden/golden-diff.md"
}

exit $exitCode
