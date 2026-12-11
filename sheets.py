"""
Google Sheets storage for the food tracker.

The spreadsheet has two tabs, both created automatically on first use:

  Log           one row per food item (the "database")
  Daily Totals  a QUERY formula that rolls the Log up into one row per day

Env vars:
  GOOGLE_SERVICE_ACCOUNT_JSON   the full contents of the service-account key file
  SHEET_ID                      the long ID in the sheet's URL
                                (docs.google.com/spreadsheets/d/<SHEET_ID>/edit)

If neither is set and FAKE_SHEET=1, an in-memory store is used instead so you
can try the app locally without Google set up (data is lost on restart).
"""
import datetime
import json
import os
import re
import threading

LOG_TAB = "Log"
TOTALS_TAB = "Daily Totals"

# Column order in the Log tab. Change with care: Daily Totals depends on it.
COLUMNS = [
    "Entry ID",      # A
    "Date",          # B  yyyy-mm-dd, the phone's local date
    "Time",          # C  the phone's local time
    "Meal",          # D
    "Food",          # E
    "Portion",       # F
    "Calories",      # G
    "Protein (g)",   # H
    "Carbs (g)",     # I
    "Fat (g)",       # J
    "Fiber (g)",     # K
    "Sugar (g)",     # L
    "Sodium (mg)",   # M
    "Spoken Text",   # N
    "Logged At (UTC)",  # O
    "Caffeine (mg)",    # P  added after the first version, so it sits at the end
    "Water (oz)",       # Q  fluid ounces of plain water
]

# Item keys (from the API / AI) for the numeric columns, and the 0-based
# column each one lives in.
NUTRIENT_COLS = {
    "calories": 6, "protein_g": 7, "carbs_g": 8, "fat_g": 9,
    "fiber_g": 10, "sugar_g": 11, "sodium_mg": 12,
    "caffeine_mg": 15, "water_oz": 16,
}
NUTRIENT_KEYS = list(NUTRIENT_COLS)

TOTALS_FORMULA = (
    "=QUERY(Log!B:Q,"
    "\"select B, count(E), sum(G), sum(H), sum(I), sum(J), sum(K), sum(L), sum(M), "
    "sum(P), sum(Q) "
    "where B is not null group by B order by B desc "
    "label count(E) 'Items', sum(G) 'Calories', sum(H) 'Protein (g)', "
    "sum(I) 'Carbs (g)', sum(J) 'Fat (g)', sum(K) 'Fiber (g)', "
    "sum(L) 'Sugar (g)', sum(M) 'Sodium (mg)', sum(P) 'Caffeine (mg)', "
    "sum(Q) 'Water (oz)'\",1)"
)
# The first version of the formula; sheets that still have it get upgraded.
OLD_TOTALS_PREFIX = "=QUERY(Log!B:M,"

# ---------- Vitals (blood pressure, pulse, weight) ----------
VITALS_TAB = "Vitals"
VITALS_SUMMARY_TAB = "Vitals Averages"
VITALS_COLUMNS = [
    "Entry ID",         # A
    "Date",             # B  yyyy-mm-dd, the phone's local date
    "Time",             # C  the phone's local time
    "Systolic",         # D  top number
    "Diastolic",        # E  bottom number
    "Pulse",            # F
    "Weight (lb)",      # G
    "Notes",            # H
    "Spoken Text",      # I
    "Logged At (UTC)",  # J
]
VITALS_NUM_COLS = {"systolic": 3, "diastolic": 4, "pulse": 5, "weight_lb": 6}


def _bp_row(label, days, part=None):
    """One row of the averages tab, as Sheets formulas."""
    crit = []
    if days:
        crit.append(f'Vitals!B:B,">="&(TODAY()-{days - 1})')
    if part == "am":
        crit.append('Vitals!C:C,"<"&TIME(12,0,0)')
    elif part == "pm":
        crit.append('Vitals!C:C,">="&TIME(12,0,0)')
    extra = ("," + ",".join(crit)) if crit else ""
    def avg(col):
        return f'=IFERROR(ROUND(AVERAGEIFS(Vitals!{col}:{col},Vitals!D:D,"<>"{extra}),0),"")'
    count = f'=COUNTIFS(Vitals!D:D,">0"{extra})'
    return [label, avg("D"), avg("E"), avg("F"), count, None]  # category filled below


def vitals_summary_rows():
    rows = [
        ["Blood pressure averages", "", "", "", "", ""],
        ["Period", "Systolic", "Diastolic", "Pulse", "Readings", "Category (AHA)"],
        _bp_row("Last 7 days", 7),
        _bp_row("Last 7 days, mornings", 7, "am"),
        _bp_row("Last 7 days, evenings", 7, "pm"),
        _bp_row("Last 30 days", 30),
        _bp_row("All time", None),
    ]
    for i in range(2, len(rows)):
        r = i + 1  # sheet row number
        rows[i][5] = (
            f'=IF(B{r}="","",IF(OR(B{r}>180,C{r}>120),"Severely high",'
            f'IF(OR(B{r}>=140,C{r}>=90),"High (stage 2)",'
            f'IF(OR(B{r}>=130,C{r}>=80),"High (stage 1)",'
            f'IF(B{r}>=120,"Elevated","Normal")))))'
        )
    rows += [
        ["", "", "", "", "", ""],
        ["Weight", "lb", "", "", "", ""],
        ["Latest", '=IFERROR(INDEX(FILTER(Vitals!G2:G,Vitals!G2:G<>""),COUNT(Vitals!G2:G)),"")',
         "", "", "", ""],
        ["Last 7 days average",
         '=IFERROR(ROUND(AVERAGEIFS(Vitals!G:G,Vitals!G:G,"<>",Vitals!B:B,">="&(TODAY()-6)),1),"")',
         "", "", "", ""],
        ["", "", "", "", "", ""],
        ["Mornings are readings before noon. Categories follow the American Heart "
         "Association: Normal under 120/80, Elevated 120-129 and under 80, Stage 1 "
         "130-139 or 80-89, Stage 2 140+/90+.", "", "", "", "", ""],
    ]
    return rows


def vitals_to_row(entry_id, date, time, r, transcript, logged_at):
    row = [""] * len(VITALS_COLUMNS)
    row[0:3] = [entry_id, date, time]
    for k, col in VITALS_NUM_COLS.items():
        row[col] = "" if r.get(k) is None else r[k]
    row[7] = _text(r.get("notes", ""))
    row[8] = _text(transcript)
    row[9] = logged_at
    return row


def row_to_vitals(row):
    row = list(row) + [""] * (len(VITALS_COLUMNS) - len(row))
    out = {"id": str(row[0]), "date": _date_str(row[1]), "time": _time_str(row[2]),
           "notes": str(row[7])}
    for k, col in VITALS_NUM_COLS.items():
        v = row[col]
        out[k] = None if v in ("", None) else _num(v)
    return out


def _time_str(v):
    """Sheets may hand a time back as a day fraction; turn it into HH:MM."""
    if isinstance(v, (int, float)):
        mins = int(round((float(v) % 1) * 1440)) % 1440
        return f"{mins // 60:02d}:{mins % 60:02d}"
    return str(v or "")


def _text(v):
    """Rows are written USER_ENTERED, so stop text that starts with = + - @
    from being treated as a formula."""
    s = str(v or "")
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


def item_to_row(entry_id, date, time, item, transcript, logged_at):
    row = [""] * len(COLUMNS)
    row[0:6] = [
        entry_id, date, time,
        _text(item.get("meal", "")),
        _text(item.get("food", "")),
        _text(item.get("portion", "")),
    ]
    for k, col in NUTRIENT_COLS.items():
        row[col] = _num(item.get(k))
    row[13] = _text(transcript)
    row[14] = logged_at
    return row


def row_to_item(row):
    row = list(row) + [""] * (len(COLUMNS) - len(row))
    item = {
        "id": str(row[0]),
        "date": _date_str(row[1]),
        "time": str(row[2]),
        "meal": str(row[3]),
        "food": str(row[4]),
        "portion": str(row[5]),
    }
    for k, col in NUTRIENT_COLS.items():
        item[k] = _num(row[col])
    return item


def _num(v):
    try:
        n = float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return 0
    return int(n) if n.is_integer() else round(n, 1)


def _date_str(v):
    """Normalise whatever Sheets hands back into yyyy-mm-dd."""
    if isinstance(v, (int, float)):  # serial number (days since 1899-12-30)
        return (datetime.date(1899, 12, 30) + datetime.timedelta(days=int(v))).isoformat()
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%d/%m/%Y"):
        try:
            return datetime.datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    return s


def clean_sheet_id(raw):
    """Accept the bare ID, the full URL, or the ID with stray quotes/spaces."""
    s = str(raw).strip().strip('"').strip("'").strip()
    m = re.search(r"/d/([a-zA-Z0-9_-]+)", s)
    return m.group(1) if m else s


class SheetStore:
    def __init__(self, sheet_id, service_account_info):
        import gspread
        self._gc = gspread.service_account_from_dict(service_account_info)
        self._sheet_id = clean_sheet_id(sheet_id)
        self._email = service_account_info.get("client_email", "?")
        print(f"[food-log] Google Sheet {self._sheet_id[:6]}...{self._sheet_id[-4:]} "
              f"({len(self._sheet_id)} chars), service account {self._email}", flush=True)
        self._log = None
        self._vitals = None
        self._lock = threading.Lock()

    def _vitals_ws(self):
        """Open the Vitals tab, creating it and the Vitals Averages tab the first time."""
        if self._vitals is not None:
            return self._vitals
        import gspread
        self._log_ws()  # opens the spreadsheet and checks access
        with self._lock:
            if self._vitals is not None:
                return self._vitals
            sh = self._gc.open_by_key(self._sheet_id)
            try:
                ws = sh.worksheet(VITALS_TAB)
            except gspread.WorksheetNotFound:
                ws = sh.add_worksheet(VITALS_TAB, rows=1000, cols=len(VITALS_COLUMNS))
                ws.update([VITALS_COLUMNS], "A1")
                ws.freeze(rows=1)
                ws.format("A1:J1", {"textFormat": {"bold": True}})
                ws.format("B:B", {"numberFormat": {"type": "DATE", "pattern": "yyyy-mm-dd"}})
                ws.format("C:C", {"numberFormat": {"type": "TIME", "pattern": "h:mm am/pm"}})
            try:
                sh.worksheet(VITALS_SUMMARY_TAB)
            except gspread.WorksheetNotFound:
                rows = vitals_summary_rows()
                s = sh.add_worksheet(VITALS_SUMMARY_TAB, rows=40, cols=6)
                s.update(rows, "A1", value_input_option="USER_ENTERED")
                s.format("A1", {"textFormat": {"bold": True, "fontSize": 12}})
                s.format("A2:F2", {"textFormat": {"bold": True}})
                s.format("A9", {"textFormat": {"bold": True}})
                s.format("A13", {"textFormat": {"italic": True, "fontSize": 9},
                                 "wrapStrategy": "WRAP"})
                s.merge_cells("A13:F13")
            self._vitals = ws
            return ws

    def append_vitals(self, rows):
        self._vitals_ws().append_rows(rows, value_input_option="USER_ENTERED",
                                      table_range="A1")

    def all_vitals(self):
        from gspread.utils import DateTimeOption, ValueRenderOption
        rows = self._vitals_ws().get(
            "A2:J",
            value_render_option=ValueRenderOption.unformatted,
            date_time_render_option=DateTimeOption.formatted_string,
        )
        return [row_to_vitals(r) for r in rows if r and r[0]]

    def delete_vitals(self, entry_id):
        ws = self._vitals_ws()
        for idx, v in enumerate(ws.col_values(1), start=1):
            if idx > 1 and v == entry_id:
                ws.delete_rows(idx)
                return True
        return False

    def _log_ws(self):
        """Open the Log tab, creating both tabs the first time."""
        if self._log is not None:
            return self._log
        import gspread
        with self._lock:
            if self._log is not None:
                return self._log
            try:
                sh = self._gc.open_by_key(self._sheet_id)
            except gspread.SpreadsheetNotFound:
                raise RuntimeError(
                    f"Google can't find the sheet. Share it (Editor) with {self._email} "
                    f"and check SHEET_ID (now {self._sheet_id[:6]}...{self._sheet_id[-4:]}, "
                    f"{len(self._sheet_id)} chars). If the sheet shows an .XLSX badge, "
                    f"use File > Save as Google Sheets and use the new ID.") from None
            try:
                ws = sh.worksheet(LOG_TAB)
            except gspread.WorksheetNotFound:
                ws = sh.add_worksheet(LOG_TAB, rows=1000, cols=len(COLUMNS))
                ws.update([COLUMNS], "A1")
                ws.freeze(rows=1)
                ws.format("A1:Q1", {"textFormat": {"bold": True}})
                ws.format("B:B", {"numberFormat": {"type": "DATE", "pattern": "yyyy-mm-dd"}})
                ws.format("C:C", {"numberFormat": {"type": "TIME", "pattern": "h:mm am/pm"}})
            else:
                self._add_missing_headers(ws)
            try:
                t = sh.worksheet(TOTALS_TAB)
                self._upgrade_totals(t)
            except gspread.WorksheetNotFound:
                t = sh.add_worksheet(TOTALS_TAB, rows=1000, cols=11)
                t.update([[TOTALS_FORMULA]], "A1", value_input_option="USER_ENTERED")
                t.freeze(rows=1)
                t.format("A1:K1", {"textFormat": {"bold": True}})
                t.format("A:A", {"numberFormat": {"type": "DATE", "pattern": "yyyy-mm-dd"}})
            # Drop the default empty "Sheet1" if it's still there.
            try:
                default = sh.worksheet("Sheet1")
                if not any(default.get_all_values()):
                    sh.del_worksheet(default)
            except gspread.WorksheetNotFound:
                pass
            self._log = ws
            return ws

    @staticmethod
    def _add_missing_headers(ws):
        """Sheets made before Caffeine/Water existed: add any missing header
        cells at the end of row 1 (never moves or renames existing ones)."""
        header = ws.row_values(1)
        if len(header) >= len(COLUMNS):
            return
        if ws.col_count < len(COLUMNS):
            ws.add_cols(len(COLUMNS) - ws.col_count)
        from gspread.utils import rowcol_to_a1
        start = rowcol_to_a1(1, len(header) + 1)
        ws.update([COLUMNS[len(header):]], start)
        ws.format(f"{start}:{rowcol_to_a1(1, len(COLUMNS))}",
                  {"textFormat": {"bold": True}})

    @staticmethod
    def _upgrade_totals(t):
        """Swap the original Daily Totals formula for the one with Caffeine and
        Water. A formula you've written yourself is left alone."""
        from gspread.utils import ValueRenderOption
        current = t.acell("A1", value_render_option=ValueRenderOption.formula).value or ""
        if not current.replace(" ", "").startswith(OLD_TOTALS_PREFIX):
            return
        if t.col_count < 11:
            t.add_cols(11 - t.col_count)
        t.update([[TOTALS_FORMULA]], "A1", value_input_option="USER_ENTERED")
        t.format("A1:K1", {"textFormat": {"bold": True}})

    def append(self, rows):
        # USER_ENTERED so Sheets stores real dates/times/numbers (good for reports).
        self._log_ws().append_rows(rows, value_input_option="USER_ENTERED",
                                   table_range="A1")

    def _all_rows(self):
        from gspread.utils import DateTimeOption, ValueRenderOption
        return self._log_ws().get(
            "A2:Q",
            value_render_option=ValueRenderOption.unformatted,
            date_time_render_option=DateTimeOption.formatted_string,
        )

    def items_for_date(self, date):
        return [it for it in (row_to_item(r) for r in self._all_rows() if r and r[0])
                if it["date"] == date]

    def delete(self, entry_id):
        ws = self._log_ws()
        ids = ws.col_values(1)
        for idx, v in enumerate(ids, start=1):
            if idx > 1 and v == entry_id:
                ws.delete_rows(idx)
                return True
        return False


class MemoryStore:
    """Stand-in for local testing without Google credentials."""
    def __init__(self):
        self.rows = []
        self.vitals = []

    def append(self, rows):
        self.rows.extend(rows)

    def append_vitals(self, rows):
        self.vitals.extend(rows)

    def all_vitals(self):
        return [row_to_vitals(r) for r in self.vitals]

    def delete_vitals(self, entry_id):
        before = len(self.vitals)
        self.vitals = [r for r in self.vitals if r[0] != entry_id]
        return len(self.vitals) < before

    def items_for_date(self, date):
        return [it for it in map(row_to_item, self.rows) if it["date"] == date]

    def delete(self, entry_id):
        before = len(self.rows)
        self.rows = [r for r in self.rows if r[0] != entry_id]
        return len(self.rows) < before


_stores = {}


def get_store(sheet_id=None):
    """One store per Google Sheet. sheet_id comes from the person's entry in
    USERS; without it, the single-user SHEET_ID is used."""
    sheet_id = clean_sheet_id(sheet_id or os.environ.get("SHEET_ID", ""))
    if sheet_id in _stores:
        return _stores[sheet_id]
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if raw and sheet_id:
        try:
            info = json.loads(raw.strip())
        except ValueError:
            raise RuntimeError(
                "GOOGLE_SERVICE_ACCOUNT_JSON isn't valid JSON. Paste the whole "
                ".json key file, starting with { and ending with }.") from None
        store = SheetStore(sheet_id, info)
    elif os.environ.get("FAKE_SHEET") == "1":
        store = MemoryStore()
    else:
        raise RuntimeError(
            "Google Sheet isn't configured. Set GOOGLE_SERVICE_ACCOUNT_JSON and "
            "SHEET_ID or USERS (or FAKE_SHEET=1 to test without Google).")
    _stores[sheet_id] = store
    return store
