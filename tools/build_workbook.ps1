# Builds job_watch.xlsx once, with Excel automation: the Power Query, the table,
# the Dismiss dropdown, the default view, and refresh settings. The watch itself
# never writes this file. Run with Excel closed:
#
#     .\tools\build_workbook.ps1
#
# It refuses to overwrite an existing workbook (your Dismiss and Note values
# live there).
param(
    [string]$Workbook = (Join-Path $(if ($env:JOB_WATCH_FILES) { $env:JOB_WATCH_FILES } else { Join-Path $env:USERPROFILE 'Job Watch' }) 'job_watch.xlsx'),
    [string]$Feed = (Join-Path $(if ($env:JOB_WATCH_HOME) { $env:JOB_WATCH_HOME } else { Join-Path $env:LOCALAPPDATA 'job-watch' }) 'feed\job_watch_feed.csv')
)
$ErrorActionPreference = 'Stop'

if (Test-Path -LiteralPath $Workbook) { throw "Already exists, not overwriting: $Workbook" }
if (-not (Test-Path -LiteralPath $Feed)) { throw "No feed file yet: $Feed (a live run writes it)" }
if (Get-Process EXCEL -ErrorAction SilentlyContinue) { throw 'Close Excel first.' }
$folder = Split-Path -Parent $Workbook
if (-not (Test-Path -LiteralPath $folder)) { throw "No such folder: $folder" }

$query = (Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'watch_query.pq')).Replace('{FEED}', $Feed)
$staging = Join-Path $env:LOCALAPPDATA ("job-watch\tmp\job_watch_build_{0}.xlsx" -f [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force (Split-Path -Parent $staging) | Out-Null

$dismissValues = 'Level,Comp,Location,Travel,Duties or role family,Company,Seen elsewhere,Other'
$widths = @{
    'Watch ID' = 10; 'Dismiss' = 20; 'Note' = 28; 'State' = 11; 'Label' = 9; 'Alerted' = 20
    'Company' = 26; 'Title' = 46; 'Location' = 24; 'Arrangement' = 14; 'Employment type' = 16
    'Posted' = 20; 'Pay as posted' = 28; 'Family' = 13; 'Flags' = 50
    'Exclusion trigger (quoted)' = 50; 'Referral contact' = 32; 'Priority' = 11
    'Repost of' = 10; 'Pipeline match' = 24; 'Apply link' = 40; 'Posting file' = 40
    'Queries' = 22; 'First seen' = 20; 'Rulebook' = 14
}

$excel = New-Object -ComObject Excel.Application
$book = $null
try {
    $excel.Visible = $false
    $excel.DisplayAlerts = $false
    $book = $excel.Workbooks.Add()
    while ($book.Worksheets.Count -gt 1) { $book.Worksheets.Item($book.Worksheets.Count).Delete() }
    $sheet = $book.Worksheets.Item(1)
    $sheet.Name = 'Watch'

    # The query reads a file and this workbook: skip the privacy-level firewall.
    $book.Queries.FastCombine = $true
    $null = $book.Queries.Add('Watch', $query)

    $connection = 'OLEDB;Provider=Microsoft.Mashup.OleDb.1;Data Source=$Workbook$;Location=Watch;Extended Properties=""'
    $missing = [Type]::Missing
    $table = $sheet.ListObjects.Add(0, $connection, $missing, 1, $sheet.Range('A1'))
    $queryTable = $table.QueryTable
    $queryTable.CommandType = 2                     # SQL
    $queryTable.CommandText = [object[]]@('SELECT * FROM [Watch]')
    # Overwrite, don't insert cells: inserting pushes the Dismiss dropdown down
    # and off the new rows. The table still grows and shrinks with the feed.
    $queryTable.RefreshStyle = 0
    $queryTable.PreserveColumnInfo = $true
    $queryTable.PreserveFormatting = $true
    $queryTable.AdjustColumnWidth = $false
    $table.Name = 'Watch'
    $null = $queryTable.Refresh($false)

    $oledb = $queryTable.WorkbookConnection.OLEDBConnection
    $oledb.RefreshOnFileOpen = $true
    $oledb.RefreshPeriod = 15
    $oledb.BackgroundQuery = $true

    $headers = @{}
    for ($i = 1; $i -le $table.ListColumns.Count; $i++) {
        $headers[$table.ListColumns.Item($i).Name] = $i
    }
    foreach ($name in $headers.Keys) {
        $column = $sheet.Columns.Item($headers[$name])
        if ($widths.ContainsKey($name)) { $column.ColumnWidth = $widths[$name] }
        $column.VerticalAlignment = -4160           # top
    }

    # The dropdown covers the column well past the current rows, so it is there
    # when the table is still empty.
    $dismiss = $headers['Dismiss']
    $cells = $sheet.Range($sheet.Cells.Item(2, $dismiss), $sheet.Cells.Item(3000, $dismiss))
    $cells.Validation.Delete()
    $cells.Validation.Add(3, 1, 1, $dismissValues)
    $cells.Validation.IgnoreBlank = $true
    $cells.Validation.InCellDropdown = $true
    $cells.Validation.ErrorTitle = 'Dismiss'
    $cells.Validation.ErrorMessage = 'Pick a reason from the list, or clear the cell.'

    $null = $sheet.Activate()
    $excel.ActiveWindow.SplitColumn = 0
    $excel.ActiveWindow.SplitRow = 1
    $excel.ActiveWindow.FreezePanes = $true

    # Default view: Open, and Strong or Check. Outside rows stay in the table.
    $null = $table.Range.AutoFilter($headers['State'], 'Open')
    $null = $table.Range.AutoFilter($headers['Label'], 'Strong', 2, 'Check')
    $null = $sheet.Range('B2').Select()

    $book.SaveAs($staging, 51)                      # .xlsx
    $book.Close($false)
    $book = $null
}
finally {
    if ($book) { $book.Close($false) }
    $excel.Quit()
    $null = [Runtime.InteropServices.Marshal]::ReleaseComObject($excel)
    # Drop every other reference, or the hidden Excel can outlive the script.
    $excel = $sheet = $table = $queryTable = $oledb = $cells = $column = $book = $null
    [GC]::Collect(); [GC]::WaitForPendingFinalizers(); [GC]::Collect()
}

Move-Item -LiteralPath $staging -Destination $Workbook
Write-Host "Built $Workbook"
