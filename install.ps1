# Install or upgrade Wippen under the current user account.
$ErrorActionPreference = 'Stop'
$uvVersion = '0.13.10'
$version = $env:WIPPEN_VERSION
$requirement = 'wippen'
if ($version) {
    if ($version -notmatch '^[0-9][0-9A-Za-z.+!_-]*\z') {
        throw 'WIPPEN_VERSION must be an exact version, such as 0.1.0b2.'
    }
    $requirement = "wippen==$version"
}

$installed = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if ($installed) {
    $uv = $installed.Source
} else {
    $uvHome = Join-Path $HOME '.local\bin'
    $uv = Join-Path $uvHome 'uv.exe'
    if (-not (Test-Path -LiteralPath $uv -PathType Leaf)) {
        $previous = $env:UV_UNMANAGED_INSTALL
        try {
            $env:UV_UNMANAGED_INSTALL = $uvHome
            & ([scriptblock]::Create((Invoke-RestMethod "https://astral.sh/uv/$uvVersion/install.ps1")))
            if (-not (Test-Path -LiteralPath $uv -PathType Leaf)) { throw 'The uv installer did not create uv.exe.' }
        } finally {
            $env:UV_UNMANAGED_INSTALL = $previous
        }
    }
    $env:PATH = "$uvHome;$env:PATH"
}

function Invoke-Uv([string[]]$Arguments) {
    & $uv @Arguments
    if ($LASTEXITCODE -ne 0) { throw "uv exited with status $LASTEXITCODE." }
}

# Take a pre-release only while no stable release satisfies the requirement: uv keeps
# this choice for later upgrades, so 'allow' would track betas after a stable release.
Invoke-Uv @('tool', 'install', '--no-config', '--default-index', 'https://pypi.org/simple', '--upgrade',
    '--managed-python', '--python', '3.13', '--prerelease', 'if-necessary', $requirement)
$toolRoot = (Invoke-Uv @('tool', 'dir')).Trim()
$marker = Join-Path $toolRoot '.wippen-install'
$temporary = Join-Path $toolRoot ('.wippen-install-' + [guid]::NewGuid().ToString('N'))
$backup = "$temporary.backup"
try {
    [IO.File]::WriteAllLines($temporary, @('wippen-installer-v1', $requirement), [Text.Encoding]::ASCII)
    if ([IO.File]::Exists($marker)) {
        # Windows PowerShell converts a null string argument to an empty
        # path. A private sibling backup works on both PowerShell runtimes.
        [IO.File]::Replace($temporary, $marker, $backup)
    } else {
        [IO.File]::Move($temporary, $marker)
    }
} finally {
    if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force }
    if (Test-Path -LiteralPath $backup) { Remove-Item -LiteralPath $backup -Force }
}
Invoke-Uv @('tool', 'update-shell')
Write-Output 'Open a new terminal if needed, then run wippen to open provider settings.'
