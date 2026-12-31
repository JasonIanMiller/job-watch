# Tests the workbook on a scratch copy in the local store (never the real one):
# re-sort and refresh keep Dismiss and Note on their rows; an added feed column
# doesn't break the query; an unsaved dismissal holds; the watch can read the
# workbook while Excel has it open. Needs Excel closed.
#
#     .\tools\test_workbook.ps1
$ErrorActionPreference = 'Stop'
if (Get-Process EXCEL -ErrorAction SilentlyContinue) { throw 'Close Excel first.' }

$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $env:LOCALAPPDATA 'job-watch\venv\Scripts\python.exe'
$work = Join-Path $env:LOCALAPPDATA 'job-watch\wbtest'
if (Test-Path $work) { Remove-Item -Recurse -Force $work }
New-Item -ItemType Directory -Force $work | Out-Null
$feed = Join-Path $work 'feed.csv'
$book = Join-Path $work 'job_watch.xlsx'
$helper = Join-Path $PSScriptRoot 'wbtest_helper.py'

function Write-Feed([string]$stage) {
    & $python -B $helper feed $feed $stage
    if ($LASTEXITCODE) { throw 'could not write the sample feed' }
}

$failures = 0
function Assert-That([bool]$ok, [string]$what) {
    if ($ok) { Write-Host "PASS  $what" }
    else { Write-Host "FAIL  $what"; $script:failures++ }
}

# The table as a hashtable per row, keyed by Watch ID.
function Read-Table($table) {
    $names = @(); for ($i = 1; $i -le $table.ListColumns.Count; $i++) { $names += $table.ListColumns.Item($i).Name }
    $rows = @{}; $order = @()
    for ($r = 1; $r -le $table.ListRows.Count; $r++) {
        $row = @{}
        for ($c = 1; $c -le $names.Count; $c++) {
            $row[$names[$c - 1]] = [string]$table.DataBodyRange.Cells.Item($r, $c).Value2
        }
        if ($row['Watch ID']) { $rows[$row['Watch ID']] = $row; $order += $row['Watch ID'] }
    }
    return @{ rows = $rows; order = $order; names = $names }
}

function Set-Cell($table, [string]$id, [string]$column, [string]$value) {
    $c = $table.ListColumns.Item($column).Index
    for ($r = 1; $r -le $table.ListRows.Count; $r++) {
        if ($table.DataBodyRange.Cells.Item($r, 1).Value2 -eq $id) {
            $table.DataBodyRange.Cells.Item($r, $c).Value2 = $value
            return
        }
    }
    throw "no row $id"
}

# Build with a header-only feed, as the real build does.
Write-Feed 'empty'
& (Join-Path $PSScriptRoot 'build_workbook.ps1') -Workbook $book -Feed $feed

$excel = New-Object -ComObject Excel.Application
$wb = $null
try {
    $excel.Visible = $false
    $excel.DisplayAlerts = $false
    $wb = $excel.Workbooks.Open($book)
    $table = $wb.Worksheets.Item('Watch').ListObjects.Item('Watch')
    $refresh = { $null = $table.QueryTable.Refresh($false) }

    & $refresh
    $t = Read-Table $table
    Assert-That ($t.order.Count -eq 0) 'an empty feed loads as an empty table'
    Assert-That (($t.names[0..2] -join ',') -eq 'Watch ID,Dismiss,Note') 'Dismiss and Note sit beside Watch ID'

    Write-Feed 'first'; & $refresh
    $t = Read-Table $table
    Assert-That (($t.order -join ',') -eq 'W0003,W0002,W0001') 'rows load in feed order'
    $validation = $null
    try { $validation = $table.ListColumns.Item('Dismiss').DataBodyRange.Cells.Item(1, 1).Validation.Formula1 } catch {}
    Assert-That ([string]$validation -like '*Seen elsewhere*') 'the Dismiss dropdown is on rows added by refresh'

    Set-Cell $table 'W0002' 'Dismiss' 'Comp'
    Set-Cell $table 'W0002' 'Note' 'too low'
    Set-Cell $table 'W0001' 'Note' 'ask first'
    & $refresh                                          # nothing saved yet
    $t = Read-Table $table
    Assert-That ($t.rows['W0002']['Dismiss'] -eq 'Comp' -and $t.rows['W0002']['Note'] -eq 'too low') 'an unsaved dismissal holds on its row'

    # Re-sort by Company, then refresh with a new row on top and a changed state.
    $sort = $table.Sort
    $sort.SortFields.Clear()
    $null = $sort.SortFields.Add($table.ListColumns.Item('Company').Range, 0, 1)
    $sort.Header = 1; $sort.Apply()
    Write-Feed 'second'; & $refresh
    $t = Read-Table $table
    Assert-That ($t.rows.Count -eq 4) 'a new feed row appears'
    Assert-That ($t.rows['W0002']['Dismiss'] -eq 'Comp' -and $t.rows['W0001']['Note'] -eq 'ask first') 'after a re-sort and refresh, values stay on their rows'
    Assert-That (-not $t.rows['W0004']['Dismiss'] -and -not $t.rows['W0003']['Dismiss']) 'no value leaks to another row'
    Assert-That ($t.rows['W0002']['State'] -eq 'Dismissed') 'feed columns still update'

    Write-Feed 'extra'; & $refresh
    $t = Read-Table $table
    Assert-That ($t.names -contains 'Added Later') 'an added feed column appears'
    Assert-That (@($t.names | Where-Object { $_ -like 'Dismiss*' }).Count -eq 1 -and @($t.names | Where-Object { $_ -like 'Note*' }).Count -eq 1) 'no duplicate Dismiss or Note column'
    Assert-That ($t.rows['W0002']['Dismiss'] -eq 'Comp') 'the value survives the added column'
    & $refresh
    $t = Read-Table $table
    Assert-That ($t.rows['W0002']['Dismiss'] -eq 'Comp' -and $t.rows['W0001']['Note'] -eq 'ask first') 'and a second refresh'

    # The default view hides rows; a refresh must still keep values keyed.
    $table.AutoFilter.ApplyFilter()
    $hidden = @(1..$table.ListRows.Count | Where-Object { $table.DataBodyRange.Rows.Item($_).EntireRow.Hidden }).Count
    Assert-That ($hidden -eq 1) "the default view hides the Dismissed row ($hidden hidden)"
    Write-Feed 'first'; & $refresh                      # one row fewer, new order
    $t = Read-Table $table
    $below = $table.Range.Row + $table.Range.Rows.Count
    Assert-That ($t.rows.Count -eq 3) 'a shorter feed shrinks the table'
    Assert-That ($excel.WorksheetFunction.CountA($table.Parent.Range("A$($below):Z$($below + 5)")) -eq 0) 'no stale cells are left below it'
    Write-Feed 'extra'; & $refresh
    $t = Read-Table $table
    Assert-That ($t.rows['W0002']['Dismiss'] -eq 'Comp' -and $t.rows['W0001']['Note'] -eq 'ask first') 'values stay keyed through a refresh with hidden rows'
    Assert-That (-not $t.rows['W0003']['Dismiss'] -and -not $t.rows['W0004']['Dismiss'] -and -not $t.rows['W0003']['Note']) 'still no leak'
    $table.AutoFilter.ShowAllData()
    $lastRow = $table.Range.Row + $table.Range.Rows.Count - 1
    $missingDropdown = @(2..$lastRow | Where-Object {
            $f = $null; try { $f = $table.Parent.Cells.Item($_, 2).Validation.Formula1 } catch {}
            -not $f }).Count
    Assert-That ($missingDropdown -eq 0) 'every row still has the dropdown'

    # The watch reads a copy while Excel holds the file open, saved values only.
    $wb.Save()
    $read = & $python -B $helper read $book $work
    Assert-That ($LASTEXITCODE -eq 0 -and "$read" -match 'W0002=Comp') "reading while Excel has the workbook open ($read)"

    Set-Cell $table 'W0002' 'Dismiss' ''
    & $refresh
    $t = Read-Table $table
    Assert-That (-not $t.rows['W0002']['Dismiss']) 'clearing a dismissal clears it'
    $wb.Save()
    $wb.Close($false); $wb = $null

    # Reopen: values persist in the file.
    $wb = $excel.Workbooks.Open($book)
    $table = $wb.Worksheets.Item('Watch').ListObjects.Item('Watch')
    $null = $table.QueryTable.Refresh($false)
    $t = Read-Table $table
    Assert-That ($t.rows['W0001']['Note'] -eq 'ask first') 'values survive save, close, and reopen'
    $oledb = $table.QueryTable.WorkbookConnection.OLEDBConnection
    Assert-That ($oledb.RefreshOnFileOpen -and $oledb.RefreshPeriod -eq 15) 'refreshes on open and every 15 minutes'
    $wb.Close($false); $wb = $null
}
finally {
    if ($wb) { $wb.Close($false) }
    $excel.Quit()
    $null = [Runtime.InteropServices.Marshal]::ReleaseComObject($excel)
    [GC]::Collect(); [GC]::WaitForPendingFinalizers()
}
if ($failures) { throw "$failures check(s) failed" }
Write-Host 'All workbook checks passed.'
