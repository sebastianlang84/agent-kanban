# Make this Windows PC a guest of a kb board host, in one run. Do not run this file directly:
# tools/windows-guest on the host prints it with the host's values first ($Board, $Repo,
# $HostKb, $Imports), so a PC runs, in PowerShell, with its normal ssh key to the host:
#   ssh <user>@<host> .local/bin/kb-windows-guest [<ssh-dest>] | Out-String | iex
# <ssh-dest> is how the PCs reach the host (default <user>@<short host name>).
#
# Steps: fetch kb from the host's checkout; copy a local board this PC still holds to the
# host, import its open tickets there and move the local file aside; kb setup --guest, which
# uses this PC's ssh login and needs no key of its own; check the connection. Only when setup
# made a guest key (no plain login) it is authorized on the host. Safe to run again.
# An agent on the PC may run this itself: it needs no step of the user.
$ErrorActionPreference = 'Stop'  # cmdlets; native calls are checked by Native
if (-not $Board -or -not $Repo -or -not $HostKb -or -not $Imports) {
    throw 'run this through tools/windows-guest on the board host (see the first lines)'
}
$Src = Join-Path $HOME '.agents\agent-kanban'
function Say($m) { Write-Host "kb-guest: $m" }
function Native($what) { if ($LASTEXITCODE -ne 0) { throw "$what failed (exit $LASTEXITCODE)" } }

# 1. Python 3
if (Get-Command py -ErrorAction SilentlyContinue) { $Py = 'py'; $PyArgs = @('-3') }
elseif (Get-Command python -ErrorAction SilentlyContinue) { $Py = 'python'; $PyArgs = @() }
else { throw 'Python 3 is missing: winget install Python.Python.3.12, then run this again' }
function Kb { & $Py @PyArgs (Join-Path $Src 'kb') @args }

# 2. kb from the host's checkout (a clean copy each run)
# Windows PowerShell 5.1 drops double quotes inside native arguments: none are used below.
$remote = (ssh $Board "f=`$(mktemp --suffix=.zip) && git -C '$Repo' archive --format=zip -o `$f HEAD && echo `$f" | Out-String).Trim()
Native 'packing kb on the host'
$zip = Join-Path $env:TEMP 'kb-src.zip'
scp -q "${Board}:$remote" $zip; Native 'copying kb'
ssh $Board "rm -f '$remote'"
# Unpack beside the old copy and swap by rename, so hooks never meet a half-written kb.
foreach ($d in @("$Src.new", "$Src.old")) { if (Test-Path $d) { Remove-Item -Recurse -Force $d } }
Expand-Archive -Path $zip -DestinationPath "$Src.new" -Force
Remove-Item $zip
if (Test-Path $Src) { Rename-Item $Src "$Src.old" }
Rename-Item "$Src.new" $Src
if (Test-Path "$Src.old") { Remove-Item -Recurse -Force "$Src.old" -ErrorAction SilentlyContinue }
Say "kb copied to $Src"

# 3. A local board on this PC: import its open tickets on the host, then move it aside
$cfgDir = if ($env:XDG_CONFIG_HOME) { $env:XDG_CONFIG_HOME } else { Join-Path $HOME '.config' }
$cfg = Join-Path $cfgDir 'agent-kanban\config'
$db = $env:KB_DB
if (-not $db -and (Test-Path $cfg)) {
    $line = Get-Content $cfg | Where-Object { $_ -match '^KB_DB=' } | Select-Object -Last 1
    if ($line) { $db = $line.Substring(6).Trim() }
}
if (-not $db) { $db = '~/.local/share/agent-kanban/board.sqlite' }
if ($db.StartsWith('~')) { $db = Join-Path $HOME $db.Substring(1).TrimStart('/', '\') }
if (Test-Path $db) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $name = ("$env:COMPUTERNAME-$stamp.sqlite").ToLower()
    & $Py @PyArgs -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute(''PRAGMA wal_checkpoint(TRUNCATE)''); c.close()' $db
    Native 'closing the local board'
    ssh $Board "mkdir -p '$Imports'"; Native 'preparing the import folder'
    scp -q $db "${Board}:$Imports/$name"; Native 'copying the local board'
    ssh $Board "python3 '$Repo/tools/import-board' '$Imports/$name' --source $env:COMPUTERNAME"
    # Exit 4: kb refused some tickets; they stay in the copy on the host, named above.
    if ($LASTEXITCODE -eq 4) { Say "some tickets were not imported; they stay in $Imports/$name on the host" }
    elseif ($LASTEXITCODE -ne 0) { throw "importing the local board failed (exit $LASTEXITCODE); the local board is unchanged" }
    foreach ($f in @($db, "$db-wal", "$db-shm")) {
        if (Test-Path $f) { Move-Item $f "$f.imported-$stamp" }
    }
    Say "local board moved aside to $db.imported-$stamp (a copy is on the host)"
}

# 4. kb setup as a guest of the host (an earlier KB_HOST line is kept)
$dest = $Board
if (Test-Path $cfg) {
    $line = Get-Content $cfg | Where-Object { $_ -match '^KB_HOST=.' } | Select-Object -Last 1
    if ($line) { $dest = $line.Substring(8).Trim() }
}
Kb setup --guest $dest
$setupExit = $LASTEXITCODE

# 5. Only a guest key (setup found no plain ssh login) is authorized on the host
$values = @{}
Get-Content $cfg | ForEach-Object { if ($_ -match '^(KB_[A-Z_]+)=(.*)$') { $values[$Matches[1]] = $Matches[2].Trim() } }
$key = $values['KB_SSH_KEY']
if ($key) {
    if ($key.StartsWith('~')) { $key = Join-Path $HOME $key.Substring(1).TrimStart('/', '\') }
    $pub = (Get-Content "$key.pub" -Raw).Trim().Split(' ')
    $label = ([regex]::Replace($env:COMPUTERNAME.Split('.')[0], '[^A-Za-z0-9._-]', '-')).ToLower()
    if ($label.Length -gt 40) { $label = $label.Substring(0, 40) }
    if ($pub[0] -notmatch '^[a-z0-9-]+$' -or $pub[1] -notmatch '^[A-Za-z0-9+/=]+$') { throw "unexpected key in $key.pub" }
    $inst = $values['KB_INSTALLATION']
    ssh $Board "kb='$HostKb'; t=`$(`$kb start --as curator --harness cli) || exit 1; printf '%s\n' '$($pub[0]) $($pub[1])' | `$kb --session `$t authorize --installation $inst --label $label -; r=`$?; `$kb --session `$t end; exit `$r"
    Native 'authorizing the guest key'
}

# 6. Check: this PC now reaches the board
$t = (Kb start --as windows-guest-check --harness cli | Out-String).Trim(); Native 'kb start on the board host'
Kb --session $t whoami; Native 'kb whoami'
if ($setupExit -ne 0) { Say 'kb setup refused a step (see its output above); the board connection works' }
Say "done: $env:COMPUTERNAME is a guest of $Board"
