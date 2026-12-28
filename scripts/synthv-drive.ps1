param(
  [Parameter(Mandatory=$true)][string]$Svp,
  [Parameter(Mandatory=$true)][string]$OutDir,
  [string]$App = "",
  [int]$TimeoutSec = 240
)

# 由 music_synthv 调用：把 .svp 交给 Synthesizer V，尽量自动点「导出为文件」，
# 然后等 WAV 出现。任何一步失败都返回结构化 JSON，让插件回退成「请手动点一下」。

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
if (-not $App -or -not (Test-Path $App)) {
  foreach ($c in @("$env:ProgramFiles\Synthesizer V Sharp\synthv-sharp.exe",
                   "$env:ProgramFiles\Synthesizer V Studio 2 Pro\synthv-studio.exe")) {
    if (Test-Path $c) { $App = $c; break }
  }
}
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Text;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public class SVWin {
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint dx, uint dy, uint d, IntPtr e);
  [DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte scan, uint f, IntPtr e);
  public struct RECT { public int L, T, R, B; }
  public static List<string> List() {
    var r = new List<string>();
    EnumWindows((h, l) => {
      var sb = new StringBuilder(512); GetWindowText(h, sb, 512);
      if (sb.Length > 0 && IsWindowVisible(h)) {
        uint p; GetWindowThreadProcessId(h, out p); RECT q; GetWindowRect(h, out q);
        r.Add(h.ToInt64() + "|" + sb.ToString() + "|" + (q.R - q.L) + "x" + (q.B - q.T));
      }
      return true;
    }, IntPtr.Zero);
    return r;
  }
  public static void Click(int x, int y) {
    SetCursorPos(x, y); System.Threading.Thread.Sleep(120);
    mouse_event(2, 0, 0, 0, IntPtr.Zero); System.Threading.Thread.Sleep(60);
    mouse_event(4, 0, 0, 0, IntPtr.Zero);
  }
  public static void Key(byte vk) { keybd_event(vk, 0, 0, IntPtr.Zero); keybd_event(vk, 0, 2, IntPtr.Zero); }
  public static void Chord(byte mod, byte key) {
    keybd_event(mod, 0, 0, IntPtr.Zero); keybd_event(key, 0, 0, IntPtr.Zero);
    keybd_event(key, 0, 2, IntPtr.Zero); keybd_event(mod, 0, 2, IntPtr.Zero);
  }
}
"@

$AE = [System.Windows.Automation.AutomationElement]
$null = New-Item -ItemType Directory -Force -Path $OutDir
$svpName = [IO.Path]::GetFileNameWithoutExtension($Svp)

function Find-Main {
  # 窗口标题以 .svp 名结尾的那个；SynthV 的标题是 "Synthesizer V Sharp - 工程名"
  $win = $null
  foreach ($line in [SVWin]::List()) {
    $parts = $line.Split("|")
    if ($parts[1] -like "*Synthesizer V*" -and $parts[1].TrimEnd() -like "*$svpName*") {
      $win = [IntPtr][long]$parts[0]; break
    }
  }
  return $win
}

function Any-SynthV {
  foreach ($line in [SVWin]::List()) {
    $parts = $line.Split("|")
    if ($parts[1] -like "*Synthesizer V*") { return [IntPtr][long]$parts[0] }
  }
  return [IntPtr]::Zero
}

function Invoke-El($el) {
  if (-not $el) { return $false }
  $p = $null
  if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$p)) {
    $p.Invoke(); return $true
  }
  return $false
}

function Find-ByName($hwnd, [string]$name) {
  try {
    $w = $AE::FromHandle($hwnd)
    return $w.FindFirst([System.Windows.Automation.TreeScope]::Descendants,
      [System.Windows.Automation.PropertyCondition]::new($AE::NameProperty, $name))
  } catch { return $null }
}

function Dismiss-Recovery($hwnd) {
  $cancel = Find-ByName $hwnd "取消"
  if ($cancel) { $r = $cancel.Current.BoundingRectangle
    [SVWin]::Click([int]($r.X + $r.Width / 2), [int]($r.Y + $r.Height / 2)); Start-Sleep -Milliseconds 800 }
}

function Open-Project {
  if ($App -and (Test-Path $App)) {
    Start-Process -FilePath $App -ArgumentList "`"$Svp`"" -WorkingDirectory $OutDir | Out-Null
  } else { throw "找不到 Synthesizer V 可执行文件" }
}

function Show-RenderPanel($hwnd) {
  $r = New-Object SVWin+RECT
  [void][SVWin]::GetWindowRect($hwnd, [ref]$r)
  $w = $r.R - $r.L; $h = $r.B - $r.T

  # 1) 先试 UIA Invoke：不依赖前台焦点，被别的窗口挡住也能点
  try {
    $root = $AE::FromHandle($hwnd)
    $btns = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants,
      [System.Windows.Automation.PropertyCondition]::new($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button))
    foreach ($b in $btns) {
      $br = $b.Current.BoundingRectangle
      if ($br.Width -le 0) { continue }
      if ($br.X -lt ($r.R - 120)) { continue }   # 只要最右边那竖排
      if (Invoke-El $b) {
        Start-Sleep -Milliseconds 600
        if (Find-ByName $hwnd "导出为文件") { return $true }
      }
    }
  } catch { }

  # 2) 再试鼠标：渲染图标大约在高度 49.8% 处，点不中就在附近多试几个点
  $x = $r.L + [int]($w * 0.965)
  foreach ($fy in 0.498, 0.427, 0.569, 0.356, 0.640) {
    $y = $r.T + [int]($h * $fy)
    [SVWin]::Click($x, $y); Start-Sleep -Milliseconds 900
    if (Find-ByName $hwnd "导出为文件") { return $true }
  }
  return $false
}

function Set-Folder($hwnd, [string]$dir) {
  $edit = $null
  $w = $AE::FromHandle($hwnd)
  $all = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants,
    [System.Windows.Automation.PropertyCondition]::new($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit))
  foreach ($e in $all) {
    $v = $null
    if ($e.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$v)) {
      if ($v.Current.Value -eq "./" -or $v.Current.Value -eq "." -or $v.Current.Value -eq "") { $edit = $e; break }
    }
  }
  if ($edit) {
    $r = $edit.Current.BoundingRectangle
    [SVWin]::Click([int]($r.X + $r.Width / 2), [int]($r.Y + $r.Height / 2)); Start-Sleep -Milliseconds 200
    [SVWin]::Chord(0x11, 0x41); Start-Sleep -Milliseconds 100
    [Windows.Forms.Clipboard]::SetText($dir)
    [SVWin]::Chord(0x11, 0x56); Start-Sleep -Milliseconds 300
    [SVWin]::Key(0x0D); Start-Sleep -Milliseconds 300
    return $true
  }
  return $false
}

$started = Get-Date
try {
$hwnd = Any-SynthV
$opened = $false
if ($hwnd -ne [IntPtr]::Zero) { $opened = ((Find-Main) -ne [IntPtr]::Zero) }
if (-not $opened) {
  Open-Project
  for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Milliseconds 500
    $hwnd = Find-Main
    if ($hwnd -ne [IntPtr]::Zero) { $opened = $true; break }
  }
}
if (-not $opened) {
  $running = (Any-SynthV) -ne [IntPtr]::Zero
  $msg = if ($running) { "SynthV 已经开着别的工程，它不接收新参数；请先关掉它，或手动打开 $Svp" } else { "等了 20 秒没等到 SynthV 窗口" }
  [pscustomobject]@{ ok = $false; error = $msg; needManual = $true } | ConvertTo-Json -Compress
  exit 1
}

[void][SVWin]::ShowWindow($hwnd, 9)
[void][SVWin]::SetForegroundWindow($hwnd)
Start-Sleep -Milliseconds 1200
Dismiss-Recovery $hwnd

$ok = (Find-ByName $hwnd "导出为文件") -ne $null
if (-not $ok) { $ok = Show-RenderPanel $hwnd }
if (-not $ok) {
  [pscustomobject]@{ ok = $false; error = "点不到渲染面板（窗口焦点被别的程序抢走时常见）"; needManual = $true } | ConvertTo-Json -Compress
  exit 1
}

[void](Set-Folder $hwnd $OutDir)
$btn = Find-ByName $hwnd "导出为文件"
if (-not (Invoke-El $btn)) {
  $r = $btn.Current.BoundingRectangle
  [SVWin]::Click([int]($r.X + $r.Width / 2), [int]($r.Y + $r.Height / 2))
}

$deadline = (Get-Date).AddSeconds($TimeoutSec)
$wav = $null
while ((Get-Date) -lt $deadline) {
  Start-Sleep -Milliseconds 700
  $cand = Get-ChildItem -Path $OutDir -Filter "*_MixDown.wav" -ErrorAction SilentlyContinue |
          Where-Object { $_.LastWriteTime -gt $started } | Sort-Object LastWriteTime -Descending | Select-Object -First 1
  if ($cand -and $cand.Length -gt 1024) { $wav = $cand; break }
}
if (-not $wav) {
  [pscustomobject]@{ ok = $false; error = "点了导出但 $TimeoutSec 秒内没等到 WAV"; needManual = $true } | ConvertTo-Json -Compress
  exit 1
}
[pscustomobject]@{
  ok = $true
  wav = $wav.FullName
  bytes = $wav.Length
  seconds = [math]::Round(((Get-Date) - $started).TotalSeconds, 1)
} | ConvertTo-Json -Compress
exit 0
} catch {
  [pscustomobject]@{
    ok = $false
    error = ($_.Exception.Message -replace "\s+", " ")
    needManual = $true
  } | ConvertTo-Json -Compress
  exit 1
}
