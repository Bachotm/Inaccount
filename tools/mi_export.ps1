<#
  Изважда базата на Microinvest Invoice Pro (MS SQL Server) като microinvest_export.zip с CSV таблици
  за Импорт в приложението. Работи на Windows компютъра, където е инсталиран Microinvest.
  Не изисква инсталиране на нищо: ползва вградените PowerShell и .NET.

  Употреба (PowerShell):
    # 1) от живата база на Microinvest (най-лесно) — показва наличните бази и пита коя
    powershell -ExecutionPolicy Bypass -File mi_export.ps1

    # 2) от архив .bak (или .zip с .bak вътре)
    powershell -ExecutionPolicy Bypass -File mi_export.ps1 -Backup "C:\Архив\InvoicePro.zip"

  Допълнително: -Server "PC\SQLEXPRESS"  -Database "ИмеНаБазата"  -Out "C:\microinvest_export.zip"
                -User sa -Password ...   (ако не се влиза с Windows акаунта)
#>
param(
    [string]$Server,
    [string]$Database,
    [string]$Backup,
    [string]$Out = (Join-Path ([Environment]::GetFolderPath('Desktop')) 'microinvest_export.zip'),
    [string]$User,
    [string]$Password
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8

function Get-ConnString([string]$db) {
    $cs = "Server=$Server;Database=$db;Connect Timeout=10;"
    if ($User) { $cs += "User ID=$User;Password=$Password;" } else { $cs += 'Integrated Security=SSPI;' }
    return $cs
}

function Invoke-Sql([string]$db, [string]$sql, [int]$timeout = 600) {
    $con = New-Object System.Data.SqlClient.SqlConnection (Get-ConnString $db)
    $con.Open()
    try {
        $cmd = $con.CreateCommand(); $cmd.CommandText = $sql; $cmd.CommandTimeout = $timeout
        $da = New-Object System.Data.SqlClient.SqlDataAdapter $cmd
        $dt = New-Object System.Data.DataTable
        [void]$da.Fill($dt)
        return ,$dt
    } finally { $con.Close() }
}

# --- 1. SQL Server инстанция ---
if (-not $Server) {
    $found = @()
    foreach ($svc in Get-Service -Name 'MSSQL*' -ErrorAction SilentlyContinue) {
        if ($svc.Name -eq 'MSSQLSERVER') { $found += '.' }
        elseif ($svc.Name -like 'MSSQL$*') { $found += ".\" + $svc.Name.Substring(6) }
    }
    $found += '(localdb)\MSSQLLocalDB'
    foreach ($s in $found) {
        try { $Server = $s; [void](Invoke-Sql 'master' 'SELECT 1' 5); break } catch { $Server = $null }
    }
    if (-not $Server) { throw 'Не е намерен работещ SQL Server. Задайте -Server "КОМПЮТЪР\ИНСТАНЦИЯ" (вижте го в настройките на базата в Microinvest).' }
}
Write-Host "SQL Server: $Server"

# --- 2. база: от архив или съществуваща ---
$restored = $false
$tmp = Join-Path $env:PUBLIC ("mi_export_" + [guid]::NewGuid().ToString('N').Substring(0, 8))
if ($Backup) {
    New-Item -ItemType Directory -Path $tmp | Out-Null
    $bak = $Backup
    if ($Backup -match '\.zip$') {
        Expand-Archive -Path $Backup -DestinationPath $tmp -Force
        $bak = (Get-ChildItem -Path $tmp -Recurse -Filter *.bak | Select-Object -First 1).FullName
        if (-not $bak) { throw 'В архива няма .bak файл.' }
    } else {
        Copy-Item $Backup (Join-Path $tmp 'db.bak'); $bak = Join-Path $tmp 'db.bak'
    }
    # SQL Server услугата трябва да може да чете файла
    & icacls $tmp /grant '*S-1-1-0:(OI)(CI)R' /T /Q | Out-Null
    $bak = $bak.Replace("'", "''")
    $Database = 'mi_import_' + (Get-Date -Format 'yyyyMMddHHmmss')
    $dataPath = (Invoke-Sql 'master' "SELECT CAST(SERVERPROPERTY('InstanceDefaultDataPath') AS nvarchar(400)) AS p").Rows[0].p
    if (-not $dataPath) { $dataPath = $tmp }
    $files = Invoke-Sql 'master' "RESTORE FILELISTONLY FROM DISK = N'$bak'"
    $moves = @(); $i = 0
    foreach ($f in $files.Rows) {
        $ext = if ($f.Type -eq 'L') { 'ldf' } elseif ($i -eq 0) { 'mdf' } else { 'ndf' }
        $moves += "MOVE N'$($f.LogicalName.Replace("'", "''"))' TO N'$(Join-Path $dataPath "$Database`_$i.$ext")'"; $i++
    }
    Write-Host "Възстановяване на архива като [$Database]..."
    [void](Invoke-Sql 'master' ("RESTORE DATABASE [$Database] FROM DISK = N'$bak' WITH RECOVERY, " + ($moves -join ', ')) 3600)
    $restored = $true
} elseif (-not $Database) {
    $dbs = Invoke-Sql 'master' "SELECT name, create_date FROM sys.databases WHERE database_id > 4 ORDER BY name"
    if ($dbs.Rows.Count -eq 0) { throw 'Няма потребителски бази на този сървър.' }
    Write-Host "`nБази на сървъра:"
    for ($k = 0; $k -lt $dbs.Rows.Count; $k++) { Write-Host ("  [{0}] {1}" -f ($k + 1), $dbs.Rows[$k].name) }
    $pick = Read-Host "`nНомер на базата на Microinvest Invoice"
    $Database = $dbs.Rows[[int]$pick - 1].name
}
Write-Host "База: $Database"

# --- 3. експорт на всички таблици ---
try {
    $csvDir = Join-Path $env:TEMP ("mi_csv_" + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory -Path $csvDir | Out-Null
    $tables = Invoke-Sql $Database "SELECT TABLE_SCHEMA AS s, TABLE_NAME AS n FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME"
    $total = 0
    $utf8 = New-Object System.Text.UTF8Encoding $true
    foreach ($t in $tables.Rows) {
        $dt = Invoke-Sql $Database "SELECT * FROM [$($t.s)].[$($t.n)]"
        $name = if ($t.s -eq 'dbo') { $t.n } else { "$($t.s).$($t.n)" }
        $sb = New-Object System.Text.StringBuilder
        $cols = @($dt.Columns | ForEach-Object { $_ })
        [void]$sb.AppendLine((($cols | ForEach-Object { '"' + $_.ColumnName.Replace('"', '""') + '"' }) -join ','))
        foreach ($row in $dt.Rows) {
            $vals = foreach ($c in $cols) {
                $v = $row[$c]
                if ($v -is [DBNull]) { '' }
                elseif ($v -is [datetime]) { $v.ToString('yyyy-MM-dd HH:mm:ss') }
                elseif ($v -is [byte[]]) { '' }
                elseif ($v -is [bool]) { if ($v) { '1' } else { '0' } }
                elseif ($v -is [decimal] -or $v -is [double] -or $v -is [single]) { $v.ToString([Globalization.CultureInfo]::InvariantCulture) }
                else { '"' + $v.ToString().Replace('"', '""') + '"' }
            }
            [void]$sb.AppendLine(($vals -join ','))
        }
        [IO.File]::WriteAllText((Join-Path $csvDir "$name.csv"), $sb.ToString(), $utf8)
        Write-Host ("  {0,-30} {1,8} реда" -f $name, $dt.Rows.Count)
        $total += $dt.Rows.Count
    }
    if (Test-Path $Out) { Remove-Item $Out }
    Compress-Archive -Path (Join-Path $csvDir '*.csv') -DestinationPath $Out
    Write-Host "`nГотово: $($tables.Rows.Count) таблици, $total реда"
    Write-Host "Файл за импорт: $Out" -ForegroundColor Green
} finally {
    if ($restored) {
        Write-Host "Премахване на временната база [$Database]..."
        try { [void](Invoke-Sql 'master' "ALTER DATABASE [$Database] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE [$Database]") } catch { Write-Warning "Изтрийте ръчно базата $Database" }
    }
    if ($csvDir -and (Test-Path $csvDir)) { Remove-Item $csvDir -Recurse -Force }
    if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
}
