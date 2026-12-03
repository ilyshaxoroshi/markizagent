param(
    [Parameter(Mandatory = $true)][string]$Dir,
    [switch]$Remove
)

$dir = $Dir.TrimEnd('\')
$root = [Microsoft.Win32.Registry]::CurrentUser
$key = $root.OpenSubKey('Environment', $true)
if (-not $key) {
    $key = $root.CreateSubKey('Environment')
}

$current = [string]$key.GetValue(
    'Path',
    '',
    [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames
)
$parts = @($current -split ';' | Where-Object { $_ -ne '' })
$kept = @($parts | Where-Object { $_.TrimEnd('\') -ine $dir })

if (-not $Remove) {
    if ($kept.Count -eq $parts.Count) {
        $kept += $dir
    }
}

$new = $kept -join ';'
if ($new -ne $current) {
    $key.SetValue('Path', $new, [Microsoft.Win32.RegistryValueKind]::ExpandString)
}
$key.Close()
