# HSC installer for Windows
# Installs for the current user only - no admin needed.
#   install.cmd            -> install
#   uninstall.cmd          -> uninstall
# (or: powershell -ExecutionPolicy Bypass -File install.ps1 [-Uninstall])

param([switch]$Uninstall)
$ErrorActionPreference = 'Stop'

$Dest    = Join-Path $env:LOCALAPPDATA 'Programs\HSC'
$Here    = Split-Path -Parent $MyInvocation.MyCommand.Path
$Classes = 'Software\Classes'
$HKCU    = [Microsoft.Win32.Registry]::CurrentUser

function Get-UserPath {
    $p = [Environment]::GetEnvironmentVariable('Path', 'User')
    if ($p) { $p } else { '' }
}

function Remove-FromUserPath($dir) {
    $parts = (Get-UserPath) -split ';' | Where-Object { $_ -and ($_.TrimEnd('\') -ne $dir.TrimEnd('\')) }
    [Environment]::SetEnvironmentVariable('Path', ($parts -join ';'), 'User')
}

function Set-RegDefault($subkey, $value) {
    # .NET registry API: avoids PowerShell treating the '*' key as a wildcard
    $k = $HKCU.CreateSubKey($subkey)
    $k.SetValue('', $value)
    $k.Close()
}

function Remove-RegTree($subkey) {
    try { $HKCU.DeleteSubKeyTree($subkey, $false) } catch { }
}

# ---------------------------------------------------------------- uninstall
if ($Uninstall) {
    Write-Host 'Uninstalling HSC...'
    Remove-FromUserPath $Dest
    Remove-RegTree "$Classes\.hsc"
    Remove-RegTree "$Classes\HSC.File"
    Remove-RegTree "$Classes\*\shell\HSC.Compress"
    Remove-RegTree "$Classes\Directory\shell\HSC.Compress"
    # Delete files last: if this was launched from the installed uninstall.cmd,
    # Windows may keep that one file busy - that's fine, everything else goes.
    if (Test-Path $Dest) {
        Get-ChildItem $Dest | Remove-Item -Force -Recurse -ErrorAction SilentlyContinue
        Remove-Item $Dest -Force -ErrorAction SilentlyContinue
    }
    Write-Host 'HSC removed. (Open a new terminal for the PATH change to apply.)'
    exit 0
}

# ---------------------------------------------------------------- find Python
# HSC needs Python 3.8+. The 'py' launcher is preferred because it keeps
# working when Python is upgraded. The Microsoft Store "python" stub fails
# the version check below, so it is skipped automatically.
function Test-Python($exe, [string[]]$pre) {
    try {
        $out = & $exe @pre -c 'import sys; print(sys.version_info >= (3, 8))' 2>$null
        return ($LASTEXITCODE -eq 0 -and "$out".Trim() -eq 'True')
    } catch { return $false }
}

$runner = $null      # command line for the console 'hsc' command
$gui = $null         # same, but windowless (pyw/pythonw) for the viewer
$pyExe = $null; $pyPre = @()
$py = Get-Command py -ErrorAction SilentlyContinue
if ($py -and (Test-Python $py.Source @('-3'))) {
    $runner = "`"$($py.Source)`" -3"
    $pyExe = $py.Source; $pyPre = @('-3')
    $pyw = Get-Command pyw -ErrorAction SilentlyContinue
    if ($pyw) { $gui = "`"$($pyw.Source)`" -3" }
} else {
    foreach ($name in 'python', 'python3') {
        $c = Get-Command $name -ErrorAction SilentlyContinue
        if ($c -and (Test-Python $c.Source @())) {
            $exe = "$(& $c.Source -c 'import sys; print(sys.executable)')".Trim()
            $runner = "`"$exe`""
            $pyExe = $exe
            $w = Join-Path (Split-Path -Parent $exe) 'pythonw.exe'
            if (Test-Path $w) { $gui = "`"$w`"" }
            break
        }
    }
}
if ($runner -and -not $gui) { $gui = $runner }
if (-not $runner) {
    Write-Host ''
    Write-Host 'Python 3.8 or newer was not found.' -ForegroundColor Red
    Write-Host 'Install it with:   winget install Python.Python.3.13'
    Write-Host 'or from python.org (tick "Add python.exe to PATH"), then run this again.'
    exit 1
}

# ---------------------------------------------------------------- optional extras
# Passwords need the 'cryptography' package; the viewer needs tkinter.
# Neither is required for plain compressing/extracting, so problems only warn.
# (PowerShell 5.1 treats ANY stderr output as fatal under 'Stop', so relax it here.)
$ErrorActionPreference = 'Continue'
function Test-Import($mod) {
    & $pyExe @pyPre -c "import $mod" 2>&1 | Out-Null
    return ($LASTEXITCODE -eq 0)
}
if (-not (Test-Import 'cryptography')) {
    Write-Host 'Installing the cryptography package (for password-protected archives)...'
    & $pyExe @pyPre -m pip install --user --quiet --disable-pip-version-check cryptography 2>&1 | Out-Null
    if (-not (Test-Import 'cryptography')) {
        Write-Host '  Could not install it - passwords won''t work until you run:' -ForegroundColor Yellow
        Write-Host '  py -m pip install cryptography' -ForegroundColor Yellow
    }
}
if (-not (Test-Import 'tkinter')) {
    Write-Host '  Note: this Python has no tkinter, so the viewer window won''t open.' -ForegroundColor Yellow
    Write-Host '  Reinstall Python from python.org (tkinter is included by default).' -ForegroundColor Yellow
}
$ErrorActionPreference = 'Stop'

# ---------------------------------------------------------------- install files
Write-Host "Installing HSC to $Dest"
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
# Release zips have hsc.py next to this script; the source repo has it one level up.
$Src = if (Test-Path (Join-Path $Here 'hsc.py')) { $Here } else { Join-Path $Here '..' }
Copy-Item -Force (Join-Path $Src 'hsc.py') $Dest
Copy-Item -Force (Join-Path $Src 'hsc.magic') $Dest
Copy-Item -Force (Join-Path $Here 'install.ps1') $Dest   # so uninstall works later
@"
@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" -Uninstall
pause
"@ | Set-Content -Encoding ASCII (Join-Path $Dest 'uninstall.cmd')

# The 'hsc' command itself: a tiny batch file that runs hsc.py with Python.
# %~dp0 = the folder this .cmd lives in, %* = all arguments passed through.
@"
@echo off
$runner "%~dp0hsc.py" %*
"@ | Set-Content -Encoding ASCII (Join-Path $Dest 'hsc.cmd')

# ---------------------------------------------------------------- PATH
$userPath = Get-UserPath
$already = ($userPath -split ';') | Where-Object { $_.TrimEnd('\') -eq $Dest.TrimEnd('\') }
if (-not $already) {
    $newPath = if ($userPath) { "$userPath;$Dest" } else { $Dest }
    [Environment]::SetEnvironmentVariable('Path', $newPath, 'User')
}

# ---------------------------------------------------------------- file type + right-click
$hscCmd = Join-Path $Dest 'hsc.cmd'
$hscPy  = Join-Path $Dest 'hsc.py'
Set-RegDefault "$Classes\.hsc" 'HSC.File'
Set-RegDefault "$Classes\HSC.File" 'HSC Archive'
Set-RegDefault "$Classes\HSC.File\shell" 'open'               # double-click = open the viewer
Set-RegDefault "$Classes\HSC.File\shell\open" 'Open with HSC'
Set-RegDefault "$Classes\HSC.File\shell\open\command" "$gui `"$hscPy`" view `"%1`""
Set-RegDefault "$Classes\HSC.File\shell\extract" 'Extract here (HSC)'
Set-RegDefault "$Classes\HSC.File\shell\extract\command" "cmd.exe /c `"`"$hscCmd`" d `"%1`" & pause`""
Set-RegDefault "$Classes\*\shell\HSC.Compress" 'Compress with HSC'
Set-RegDefault "$Classes\*\shell\HSC.Compress\command" "cmd.exe /c `"`"$hscCmd`" c `"%1`" & pause`""
Set-RegDefault "$Classes\Directory\shell\HSC.Compress" 'Compress with HSC'
Set-RegDefault "$Classes\Directory\shell\HSC.Compress\command" "cmd.exe /c `"`"$hscCmd`" c `"%1`" & pause`""

Write-Host ''
Write-Host 'HSC installed!' -ForegroundColor Green
Write-Host '  - Open a NEW terminal and run:  hsc --help'
Write-Host '  - Double-click a .hsc file to browse it in the viewer'
Write-Host '  - Right-click any file or folder -> "Compress with HSC"'
Write-Host '    (Windows 11: it''s under "Show more options")'
Write-Host '  - Right-click a .hsc file -> "Extract here (HSC)"'
Write-Host "  - To uninstall: run uninstall.cmd (also copied to $Dest)"
