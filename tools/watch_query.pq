// Job Watch: the "Watch" query. The feed CSV, plus your own Dismiss and Note
// read back from the loaded table (a self-referencing query keyed on Watch ID).
// Only Watch ID, Dismiss, and Note are read back, so new feed columns can't
// create duplicate columns. {FEED} is replaced with the feed's full path.
let
    Source = Csv.Document(File.Contents("{FEED}"),
        [Delimiter = ",", Encoding = 65001, QuoteStyle = QuoteStyle.Csv]),
    Feed = Table.PromoteHeaders(Source, [PromoteAllScalars = true]),
    Numbered = Table.AddIndexColumn(Feed, "feed order", 0, 1),

    Current = try Excel.CurrentWorkbook(){[Name = "Watch"]}[Content]
        otherwise #table({"Watch ID", "Dismiss", "Note"}, {}),
    Mine = Table.SelectColumns(Current, {"Watch ID", "Dismiss", "Note"},
        MissingField.UseNull),
    WithIds = Table.SelectRows(Mine, each [Watch ID] <> null and [Watch ID] <> ""),
    Decisions = Table.Buffer(Table.Distinct(WithIds, {"Watch ID"})),

    Joined = Table.NestedJoin(Numbered, {"Watch ID"}, Decisions, {"Watch ID"},
        "mine", JoinKind.LeftOuter),
    Expanded = Table.ExpandTableColumn(Joined, "mine", {"Dismiss", "Note"}),
    Sorted = Table.RemoveColumns(Table.Sort(Expanded, {{"feed order", Order.Ascending}}),
        {"feed order"}),
    First = {"Watch ID", "Dismiss", "Note"},
    Ordered = Table.ReorderColumns(Sorted,
        First & List.Difference(Table.ColumnNames(Sorted), First))
in
    Ordered
