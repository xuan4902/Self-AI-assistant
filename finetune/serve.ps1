param(
    [switch]$Base,
    [int]$Port = 8080,
    [string]$Adapter = 'saves/qwen3-4b-tone'
)

$env:NO_PROXY = '*'
$env:no_proxy = '*'
Set-Location -LiteralPath $PSScriptRoot

# 端口探测不用 Get-NetTCPConnection：部分机器没这个模块，5.1 下会静默返回空，导致检查形同虚设
function Test-PortBusy([int]$p) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $client.Connect('127.0.0.1', $p)
        $client.Close()
        return $true
    } catch {
        return $false
    }
}

if (Test-PortBusy $Port) {
    $line = netstat -ano | Select-String ":$Port " | Select-String 'LISTENING' | Select-Object -First 1
    Write-Host "端口 $Port 已经被占用了，8GB 显存放不下第二个模型。"
    if ($line) { Write-Host ("占用信息：" + $line.ToString().Trim()) }
    Write-Host "要复用就另开窗口跑 test_local.py；要重启就先："
    Write-Host "Get-Process python | Stop-Process -Force"
    exit 1
}

$py = 'E:\envs\toneft\python.exe'
$model = 'E:/models/Qwen3-4B-Instruct-2507'
$argList = @('serve_local.py', '--model', $model, '--port', $Port)

if ($Base) {
    Write-Host "启动基座（不带 adapter），端口 $Port"
} else {
    if (-not (Test-Path -LiteralPath $Adapter)) {
        Write-Host "找不到 adapter：$Adapter（还没训练完，先跑 run_train.ps1）"
        exit 1
    }
    $argList += @('--adapter', (Resolve-Path -LiteralPath $Adapter).Path)
    Write-Host "启动微调版，端口 $Port"
}

Write-Host "加载要 40~90 秒。看到 serving on http://127.0.0.1:$Port 才算起来了；另开一个窗口跑 test_local.py 验证。"
& $py @argList
