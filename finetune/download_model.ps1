# 直接用 curl 从 ModelScope 拉基座分片（断点续传、单文件可见进度）
# modelscope CLI 在你这套网络里写入不进 local_dir，改用直连 HTTP

$ErrorActionPreference = 'Continue'
$env:NO_PROXY = '*'
$env:no_proxy = '*'
$root     = 'E:\code\AI\AGI项目\AGI-saber\finetune'
$log      = Join-Path $root 'install.log'
$modelDir = 'E:\models\Qwen3-4B-Instruct-2507'
$base     = 'https://www.modelscope.cn/models/Qwen/Qwen3-4B-Instruct-2507/resolve/master'
$py       = 'E:\envs\toneft\python.exe'

function Log([string]$m) { $l = "{0}  {1}" -f (Get-Date -Format 'HH:mm:ss'), $m; Write-Output $l; Add-Content -LiteralPath $log -Value $l -Encoding utf8 }
function MB([string]$p) { if (Test-Path -LiteralPath $p) { [math]::Round((Get-Item -LiteralPath $p).Length/1MB) } else { 0 } }

New-Item -ItemType Directory -Force -Path $modelDir | Out-Null

Log '==== [6/7] 下载基座分片（curl 直连 + 续传，8.2GB） ===='
$shards = 'model-00001-of-00003.safetensors','model-00002-of-00003.safetensors','model-00003-of-00003.safetensors'
foreach ($name in $shards) {
    Remove-Item -LiteralPath (Join-Path $modelDir "$name.incomplete") -Force -ErrorAction SilentlyContinue
    $target = Join-Path $modelDir $name
    Log ("开始下载 {0}（已有 {1} MB）" -f $name, (MB $target))
    curl.exe -L -C - --retry 10 --retry-delay 3 --retry-all-errors --silent --show-error `
        -o $target "$base/$name" 2>&1 | Tee-Object -FilePath $log -Append
    Log ("完成 {0}：{1} MB" -f $name, (MB $target))
}

# 补齐小文件（已存在的会跳过，重复下载也无害）
$small = 'config.json','configuration.json','generation_config.json','merges.txt','model.safetensors.index.json','tokenizer.json','tokenizer_config.json','vocab.json'
foreach ($name in $small) {
    $target = Join-Path $modelDir $name
    if ((MB $target) -lt 1) {
        curl.exe -L --retry 5 --silent --show-error -o $target "$base/$name" 2>&1 | Tee-Object -FilePath $log -Append
    }
}

Log '==== [7/7] 验收 ===='
$files = Get-ChildItem -LiteralPath $modelDir -File -ErrorAction SilentlyContinue
Log ("模型目录：{0} 个文件 / {1:N2} GB" -f $files.Count, ((($files | Measure-Object Length -Sum).Sum)/1GB))
foreach ($name in $shards) { Log ("{0} = {1:N2} GB" -f $name, ((MB (Join-Path $modelDir $name))/1024)) }
Log '模型下载结束'
