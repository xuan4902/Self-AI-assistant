# 训练快捷入口：不用 conda activate，直接调环境里的可执行文件
# 用法：.\run_train.ps1                       # 默认跑 train_smoke.yaml
#       .\run_train.ps1 train_qwen3_4b_qlora.yaml
# 如果你的 PowerShell 禁止运行脚本，用： powershell -ExecutionPolicy Bypass -File run_train.ps1

param([string]$Config = 'train_smoke.yaml')

# 你的系统代理是 127.0.0.1:7890，pip/HF 走代理会卡住；训练本身不联网，直接绕过更稳
$env:NO_PROXY = '*'
$env:no_proxy = '*'

Set-Location -LiteralPath $PSScriptRoot
$exe = 'E:\envs\toneft\Scripts\llamafactory-cli.exe'
if (-not (Test-Path -LiteralPath $exe)) { Write-Host '找不到 llamafactory-cli，环境没装好'; exit 1 }

Write-Host "配置：$Config"
& $exe train $Config
