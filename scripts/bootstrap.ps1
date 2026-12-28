$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')

$venv = Join-Path $HOME '.local\share\dsh-music\venv'
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
  Write-Host '缺少 ffmpeg：winget install Gyan.FFmpeg' -ForegroundColor Yellow
}
if (-not (Get-Command fluidsynth -ErrorAction SilentlyContinue)) {
  Write-Host '缺少 fluidsynth：winget install FluidSynth.FluidSynth（或从官网安装）' -ForegroundColor Yellow
}
if (-not (Test-Path $venv)) {
  py -3.11 -m venv $venv
}
& "$venv\Scripts\python.exe" -m pip install -U pip
& "$venv\Scripts\pip.exe" install numpy scipy soundfile librosa pedalboard pyloudnorm pretty_midi mido

$skillDst = Join-Path $HOME '.dsh\skills\music-production'
New-Item -ItemType Directory -Force -Path (Split-Path $skillDst) | Out-Null
if (Test-Path $skillDst) { Remove-Item -Recurse -Force $skillDst }
Copy-Item -Recurse 'skills\music-production' $skillDst
Write-Host "完成。venv: $venv"
