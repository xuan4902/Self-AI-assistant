# 安装第二段：框架安装 + bitsandbytes + 基座下载（torch 已装好，跳过）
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
$pipIndex = 'https://mirrors.aliyun.com/pypi/simple'
$constraints = Join-Path $root 'constraints.txt'

function Log([string]$msg) {
    $line = "{0}  {1}" -f (Get-Date -Format 'HH:mm:ss'), $msg
    Write-Output $line
    Add-Content -LiteralPath $log -Value $line -Encoding utf8
}
function Step([string]$name) { Log "==== $name ====" }

Step '[3/7] 整理源码目录'
$extracted = Get-ChildItem 'E:\code\AI' -Directory | Where-Object Name -like 'LlamaFactory-*' | Select-Object -First 1
if (-not (Test-Path -LiteralPath $factory)) {
    if ($null -eq $extracted) { Log '!! 找不到解压目录'; exit 1 }
    Rename-Item -LiteralPath $extracted.FullName -NewName 'LlamaFactory'
}
Remove-Item 'E:\code\AI\LlamaFactory.zip' -Force -ErrorAction SilentlyContinue
Log ('源码就绪：' + $factory)

Step '[4/7] pip install -e .'
Push-Location $factory
& $py -m pip install -e . -c $constraints -i $pipIndex --progress-bar off --retries 10 --timeout 60 2>&1 | Tee-Object -FilePath $log -Append
& $py -m pip install -r requirements\metrics.txt -i $pipIndex --progress-bar off 2>&1 | Tee-Object -FilePath $log -Append
Pop-Location

Step '[5/7] bitsandbytes'
& $py -m pip install -U bitsandbytes -i $pipIndex --progress-bar off 2>&1 | Tee-Object -FilePath $log -Append
& $py -c "import bitsandbytes as bnb;print('BNB_OK', bnb.__version__)" 2>&1 | Tee-Object -FilePath $log -Append

Step '[6/7] 下载基座 Qwen3-4B-Instruct-2507'
& $py -m pip install modelscope -i $pipIndex --progress-bar off 2>&1 | Tee-Object -FilePath $log -Append
& (Join-Path $envDir 'Scripts\modelscope.exe') download --model Qwen/Qwen3-4B-Instruct-2507 --local_dir $modelDir 2>&1 | Tee-Object -FilePath $log -Append

Step '[7/7] 验收'
Push-Location $factory
& (Join-Path $envDir 'Scripts\llamafactory-cli.exe') version 2>&1 | Tee-Object -FilePath $log -Append
Pop-Location
& $py -c "import torch,transformers,peft,trl,bitsandbytes as b;print('STACK_OK', 'torch',torch.__version__,'cuda',torch.cuda.is_available(),'tf',transformers.__version__,'bnb',b.__version__)" 2>&1 | Tee-Object -FilePath $log -Append
$files = Get-ChildItem -LiteralPath $modelDir -File -ErrorAction SilentlyContinue
Log ("模型目录：{0} 个文件 / {1:N2} GB" -f $files.Count, ((($files | Measure-Object Length -Sum).Sum) / 1GB))
Log ("safetensors 分片：{0} 个（应为 3）" -f (($files | Where-Object Name -like '*.safetensors').Count))
Log '第二段结束'
