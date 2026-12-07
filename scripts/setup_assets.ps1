<#
    hum2band 资源准备脚本（Windows / PowerShell 5.1+）

    作用：
      1. 准备 Python 3.11（优先用本机已装的；没有则下载便携安装到 .\python311）
      2. 下载 Salamander Grand Piano v3 采样（约 700 MB，CC BY 3.0）
      3. 下载 FFmpeg（WAV -> MP3，GPL 构建，仅本机使用）
      4. 创建识谱环境 .venv-omr 并安装依赖

    用法：
      powershell -ExecutionPolicy Bypass -File scripts\setup_assets.ps1
      powershell -ExecutionPolicy Bypass -File scripts\setup_assets.ps1 -SkipSalamander
      powershell -ExecutionPolicy Bypass -File scripts\setup_assets.ps1 -SkipOmr -SkipFFmpeg

    可选参数：
      -SkipPython      不自动下载 Python（要求本机已有 3.11）
      -SkipSalamander  跳过钢琴采样下载
      -SkipFFmpeg      跳过 FFmpeg 下载
      -SkipOmr         跳过识谱环境
      -PipIndexUrl     指定 pip 镜像，例如 https://pypi.tuna.tsinghua.edu.cn/simple
#>
[CmdletBinding()]
param(
    [switch]$SkipPython,
    [switch]$SkipSalamander,
    [switch]$SkipFFmpeg,
    [switch]$SkipOmr,
    [string]$PipIndexUrl = ""
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Root = Split-Path -Parent $PSScriptRoot
$TmpDir = Join-Path $Root ".setup-tmp"

function Write-Step($text) {
    Write-Host ""
    Write-Host "==> $text" -ForegroundColor Cyan
}

function Download-File($url, $outFile) {
    Write-Host "    下载 $url"
    if (-not (Get-Command curl.exe -ErrorAction SilentlyContinue)) {
        Invoke-WebRequest -Uri $url -OutFile $outFile -UseBasicParsing
        return
    }
    & curl.exe -L --fail --retry 3 --retry-delay 2 -o $outFile $url
    if ($LASTEXITCODE -ne 0) {
        throw "下载失败：$url"
    }
}

function Test-PythonExe($exe) {
    if (-not (Test-Path $exe)) { return $false }
    & $exe -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 11) else 1)" 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Resolve-BasePython {
    $bundled = Join-Path $Root "python311\python.exe"
    if (Test-PythonExe $bundled) { return $bundled }

    if (Get-Command py -ErrorAction SilentlyContinue) {
        $p = & py -3.11 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $p) { return $p.Trim() }
    }
    if (Get-Command python -ErrorAction SilentlyContinue) {
        $p = & python -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $p -and (Test-PythonExe $p.Trim())) { return $p.Trim() }
    }
    return $null
}

function Install-PortablePython {
    $installer = Join-Path $TmpDir "python-3.11.9-amd64.exe"
    $target = Join-Path $Root "python311"
    Download-File "https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe" $installer
    Write-Host "    静默安装到 $target"
    $args = "/quiet InstallAllUsers=0 TargetDir=`"$target`" Include_pip=1 Include_tcltk=1 Include_test=0 Include_doc=0 Include_launcher=0 AssociateFiles=0 Shortcuts=0"
    $proc = Start-Process -FilePath $installer -ArgumentList $args -Wait -PassThru
    if ($proc.ExitCode -ne 0) {
        throw "Python 安装失败（退出码 $($proc.ExitCode)）。可手动安装 Python 3.11 后重试，或加 -SkipPython。"
    }
    return (Join-Path $target "python.exe")
}

try {
    New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $Root "vendor\instruments") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $Root "vendor\bin") | Out-Null

    # ---------------------------------------------------------------- Python
    Write-Step "检查 Python 3.11"
    $basePython = Resolve-BasePython
    if (-not $basePython) {
        if ($SkipPython) {
            throw "未找到 Python 3.11，且指定了 -SkipPython。请先安装 Python 3.11（需包含 tkinter）。"
        }
        Write-Host "    未找到 Python 3.11，开始下载便携版"
        $basePython = Install-PortablePython
    }
    Write-Host "    使用：$basePython"

    # 主程序依赖 numpy
    & $basePython -c "import numpy" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Step "安装主程序依赖（numpy）到 .venv"
        $venv = Join-Path $Root ".venv"
        if (-not (Test-Path (Join-Path $venv "Scripts\python.exe"))) {
            & $basePython -m venv $venv
        }
        $venvPy = Join-Path $venv "Scripts\python.exe"
        $pipArgs = @("-m", "pip", "install", "-r", (Join-Path $Root "requirements.txt"))
        if ($PipIndexUrl) { $pipArgs += @("-i", $PipIndexUrl) }
        & $venvPy @pipArgs
        if ($LASTEXITCODE -ne 0) { throw "numpy 安装失败" }
    } else {
        Write-Host "    主程序依赖已就绪"
    }

    # ---------------------------------------------------------------- Salamander
    if (-not $SkipSalamander) {
        Write-Step "Salamander Grand Piano v3 采样（约 700 MB）"
        $dest = Join-Path $Root "vendor\instruments\SalamanderGrandPiano-master"
        if (Test-Path (Join-Path $dest "Samples")) {
            Write-Host "    已存在，跳过"
        } else {
            $zip = Join-Path $TmpDir "salamander.zip"
            Download-File "https://github.com/sfzinstruments/SalamanderGrandPiano/archive/refs/heads/master.zip" $zip
            Write-Host "    解压中（较慢，请耐心等待）"
            Expand-Archive -Path $zip -DestinationPath (Join-Path $Root "vendor\instruments") -Force
            Remove-Item $zip -Force
            if (-not (Test-Path (Join-Path $dest "Samples"))) {
                throw "解压后未找到 SalamanderGrandPiano-master\Samples"
            }
        }
    } else {
        Write-Host ""
        Write-Host "    已跳过 Salamander 采样（钢琴声部将无法渲染）" -ForegroundColor Yellow
    }

    # ---------------------------------------------------------------- FFmpeg
    if (-not $SkipFFmpeg) {
        Write-Step "FFmpeg（WAV -> MP3）"
        $ffmpeg = Join-Path $Root "vendor\bin\ffmpeg.exe"
        if (Test-Path $ffmpeg) {
            Write-Host "    已存在，跳过"
        } else {
            $zip = Join-Path $TmpDir "ffmpeg.zip"
            Download-File "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip" $zip
            $extract = Join-Path $TmpDir "ffmpeg"
            Expand-Archive -Path $zip -DestinationPath $extract -Force
            $exe = Get-ChildItem -Path $extract -Recurse -Filter "ffmpeg.exe" | Select-Object -First 1
            if (-not $exe) { throw "压缩包内未找到 ffmpeg.exe" }
            Copy-Item $exe.FullName $ffmpeg -Force
            Remove-Item $zip -Force
            Remove-Item $extract -Recurse -Force
        }
    }

    # ---------------------------------------------------------------- OMR venv
    if (-not $SkipOmr) {
        Write-Step "识谱环境 .venv-omr"
        $omr = Join-Path $Root ".venv-omr"
        $omrPy = Join-Path $omr "Scripts\python.exe"
        if (-not (Test-Path $omrPy)) {
            & $basePython -m venv $omr
        }
        $pipArgs = @("-m", "pip", "install", "-r", (Join-Path $Root "requirements-omr.txt"))
        if ($PipIndexUrl) { $pipArgs += @("-i", $PipIndexUrl) }
        & $omrPy @pipArgs
        if ($LASTEXITCODE -ne 0) { throw "识谱依赖安装失败" }
    }

    Write-Host ""
    Write-Host "全部完成。双击 界面.cmd 启动图形界面。" -ForegroundColor Green
}
finally {
    if (Test-Path $TmpDir) {
        Remove-Item $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
