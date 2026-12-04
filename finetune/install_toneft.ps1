# 语气微调环境一键安装 v2（直连国内镜像，绕开系统代理 127.0.0.1:7890）
# 上一次卡住的原因：pip 走了系统代理，2.6GB 的 torch 下到 344MB 后不再增长
# 本脚本：所有请求强制直连（NO_PROXY=*），torch 用 curl 断点续传下载后本地安装

$ErrorActionPreference = 'Continue'
$env:NO_PROXY = '*'
$env:no_proxy = '*'
Remove-Item Env:HTTP_PROXY, Env:HTTPS_PROXY, Env:ALL_PROXY -ErrorAction SilentlyContinue
$env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
$env:HF_ENDPOINT = 'https://hf-mirror.com'

$root     = 'E:\code\AI\AGI项目\AGI-saber\finetune'
$log      = Join-Path $root 'install.log'
$envDir   = 'E:\envs\toneft'
$py       = Join-Path $envDir 'python.exe'
$factory  = 'E:\code\AI\LlamaFactory'
$modelDir = 'E:\models\Qwen3-4B-Instruct-2507'
$wheelDir = 'E:\models\wheels'
$pipIndex = 'https://mirrors.aliyun.com/pypi/simple'
$torchUrl = 'https://mirrors.aliyun.com/pytorch-wheels/cu126/torch-2.12.0%2Bcu126-cp311-cp311-win_amd64.whl'
$torchFile = Join-Path $wheelDir 'torch-2.12.0+cu126-cp311-cp311-win_amd64.whl'

function Log([string]$msg) {
    $line = "{0}  {1}" -f (Get-Date -Format 'HH:mm:ss'), $msg
    Write-Output $line
    Add-Content -LiteralPath $log -Value $line -Encoding utf8
}
function Step([string]$name) { Log "==== $name ====" }
function SizeMB([string]$path) {
    if (-not (Test-Path -LiteralPath $path)) { return 0 }
    return [math]::Round(((Get-ChildItem -LiteralPath $path -Recurse -File -ErrorAction SilentlyContinue |
        Measure-Object Length -Sum).Sum) / 1MB)
}

Step '[0/7] 环境检查'
if (-not (Test-Path -LiteralPath $py)) { Log '!! conda 环境不存在，请先跑 v1 的第 1 步'; exit 1 }
Log ('python: ' + (& $py --version))
New-Item -ItemType Directory -Force -Path $wheelDir | Out-Null

Step '[2/7] 下载 torch cu126（curl 直连 + 断点续传，2.6GB / 约 17 分钟）'
if ((SizeMB $torchFile) -lt 2400) {
    curl.exe -L -C - --retry 8 --retry-delay 3 --retry-all-errors --silent --show-error `
        -o $torchFile $torchUrl 2>&1 | Tee-Object -FilePath $log -Append
}
Log ('torch wheel: {0} MB' -f (SizeMB $torchFile))
if ((SizeMB $torchFile) -lt 2400) { Log '!! torch 下载不完整，终止'; exit 1 }

Step '[2.5/7] 本地安装 torch（解压约 5 分钟）'
& $py -m pip install $torchFile -i $pipIndex --progress-bar off --retries 10 --timeout 60 2>&1 | Tee-Object -FilePath $log -Append
& $py -c "import torch;print('TORCH_OK', torch.__version__, 'cuda=', torch.cuda.is_available(), torch.cuda.get_device_capability(0))" 2>&1 | Tee-Object -FilePath $log -Append

Step '[3/7] 下载 LlamaFactory 源码'
if (-not (Test-Path -LiteralPath $factory)) {
    $zip = 'E:\code\AI\LlamaFactory.zip'
    curl.exe -L --retry 5 --retry-delay 3 --silent --show-error -o $zip `
        https://ghfast.top/https://github.com/hiyouga/LLaMA-Factory/archive/refs/heads/main.zip 2>&1 | Tee-Object -FilePath $log -Append
    Expand-Archive -LiteralPath $zip -DestinationPath 'E:\code\AI' -Force
    $extracted = Get-ChildItem 'E:\code\AI' -Directory | Where-Object Name -like 'LLaMA-Factory-*' | Select-Object -First 1
    if ($null -eq $extracted) { Log '!! 解压失败'; exit 1 }
    Rename-Item -LiteralPath $extracted.FullName -NewName 'LlamaFactory'
    Remove-Item -LiteralPath $zip -Force
}
Log ('源码就绪：' + $factory)

Step '[4/7] pip install -e .（transformers / peft / trl / datasets）'
Push-Location $factory
& $py -m pip install -e . -i $pipIndex --progress-bar off --retries 10 --timeout 60 2>&1 | Tee-Object -FilePath $log -Append
& $py -m pip install -r requirements\metrics.txt -i $pipIndex --progress-bar off 2>&1 | Tee-Object -FilePath $log -Append
Pop-Location

Step '[5/7] bitsandbytes（QLoRA 必需）'
& $py -m pip install -U bitsandbytes -i $pipIndex --progress-bar off 2>&1 | Tee-Object -FilePath $log -Append
& $py -c "import bitsandbytes as bnb;print('BNB_OK', bnb.__version__)" 2>&1 | Tee-Object -FilePath $log -Append

Step '[6/7] 下载基座 Qwen3-4B-Instruct-2507（ModelScope 直连，8.2GB / 30~40 分钟）'
& $py -m pip install modelscope -i $pipIndex --progress-bar off 2>&1 | Tee-Object -FilePath $log -Append
& (Join-Path $envDir 'Scripts\modelscope.exe') download --model Qwen/Qwen3-4B-Instruct-2507 --local_dir $modelDir 2>&1 | Tee-Object -FilePath $log -Append

Step '[7/7] 验收'
Push-Location $factory
& (Join-Path $envDir 'Scripts\llamafactory-cli.exe') version 2>&1 | Tee-Object -FilePath $log -Append
Pop-Location
$files = Get-ChildItem -LiteralPath $modelDir -File -ErrorAction SilentlyContinue
Log ("模型目录：{0} 个文件 / {1:N2} GB" -f $files.Count, ((($files | Measure-Object Length -Sum).Sum) / 1GB))
Log ("safetensors 分片：{0} 个（应为 3）" -f (($files | Where-Object Name -like '*.safetensors').Count))
Get-ChildItem -LiteralPath 'E:\models\wheels\probe' -ErrorAction SilentlyContinue | Remove-Item -Force -Recurse -ErrorAction SilentlyContinue
Log '安装流程结束'
