"""
Doggy Dates Route Optimizer
Reads group assignments from Google Sheets, optimizes routes with OR-Tools,
and writes the optimized stop order back to Google Sheets.
"""

import streamlit as st
import gspread
from google.oauth2.service_account import Credentials
import pandas as pd
import csv
import re
import io
import os
from solver import solve_simple_trip, solve_interleaved_trip

# =============================================================================
# CONFIG
# =============================================================================

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
SHEET_NAME = st.secrets.get("sheet_name", "Routing")
MATRIX_FILE_NAME = st.secrets.get("matrix_file_name", "matrix.csv")
OUTPUT_TAB_NAME = "Optimized Routes"


def _swap_bk(row):
    """Sheet column order swap: internally rows are [..., Stop@1, ..., Customer ID@10];
    on the SHEET those two columns trade places (Customer ID in B, Stop in K).
    Involution — the same swap converts both directions."""
    r = list(row)
    if len(r) > 10:
        r[1], r[10] = r[10], r[1]
    return r


def _routes_tab_name():
    """Output tab name — override with the output_tab_name secret (e.g. "Main Page").
    🌙 Prep mode forces the default tab regardless of secrets."""
    try:
        if st.session_state.get("prep_mode"):
            return OUTPUT_TAB_NAME
        return (st.secrets.get("output_tab_name", "") or "").strip() or OUTPUT_TAB_NAME
    except Exception:
        return OUTPUT_TAB_NAME


def _open_output_sheet(client, default_sheet_name):
    """Spreadsheet that receives the optimized routes. Set the output_sheet_id
    secret to send routes to a different spreadsheet (share it with the service
    account as Editor). REMOVE the secret to switch back — no code change."""
    try:
        if st.session_state.get("prep_mode"):
            return client.open(default_sheet_name)  # 🌙 prep: default sheet, live data untouched
        _sid = (st.secrets.get("output_sheet_id", "") or "").strip()
    except Exception:
        _sid = ""
    if _sid:
        return client.open_by_key(_sid)
    return client.open(default_sheet_name)
SNAPSHOT_TAB_NAME = "Route Snapshot"


# =============================================================================
# DATA LOADING
# =============================================================================

@st.cache_data(show_spinner="Loading distance matrix from Google Drive...", ttl=43200)
def load_matrix_from_drive(_client, file_name):
    """Download matrix CSV from Google Drive and parse it."""
    from google.oauth2.service_account import Credentials as Creds
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload

    creds = Creds.from_service_account_info(
        st.secrets["gcp_service_account"], scopes=SCOPES
    )
    drive_service = build("drive", "v3", credentials=creds)

    results = drive_service.files().list(
        q=f"name='{file_name}' and trashed=false",
        fields="files(id, name, size)"
    ).execute()
    files = results.get("files", [])

    if len(files) > 1:
        st.error(
            f"🛑 {len(files)} files named '{file_name}' found in Drive — refusing to guess "
            f"which is current. Delete the duplicate(s) in Drive, then Refresh Data."
        )
        st.stop()

    if not files:
        st.error(f"Could not find '{file_name}' in Google Drive. "
                 "Make sure the file is shared with your service account email.")
        st.stop()

    file_id = files[0]["id"]

    request = drive_service.files().get_media(fileId=file_id)
    content = io.BytesIO()
    downloader = MediaIoBaseDownload(content, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()

    content.seek(0)
    text = content.read().decode("utf-8-sig")

    matrix = {}
    reader = csv.reader(io.StringIO(text))
    header = next(reader)
    col_ids = [h.strip().replace("\r", "") for h in header[1:] if h.strip()]

    for row in reader:
        row_id = row[0].strip().replace("\r", "")
        if not row_id:
            continue
        matrix[row_id] = {}
        for i, col_id in enumerate(col_ids):
            if i + 1 >= len(row):
                break
            val_str = row[i + 1].strip().replace("\r", "")
            if val_str:
                matrix[row_id][col_id] = float(val_str.replace(",", "."))
            else:
                matrix[row_id][col_id] = 9999
    return matrix


def get_gspread_client():
    creds = Credentials.from_service_account_info(
        st.secrets["gcp_service_account"], scopes=SCOPES
    )
    return gspread.authorize(creds)


@st.cache_data(show_spinner="Loading Staff data...", ttl=300)
def load_staff_from_sheet(_client, sheet_name):
    sheet = _client.open(sheet_name)
    ws = sheet.worksheet("Staff")
    return ws.get_all_values()


@st.cache_data(show_spinner="Loading Schedule data...", ttl=300)
def load_schedule_sheet(_client, sheet_id):
    sheet = _client.open_by_key(sheet_id)
    ws = sheet.worksheet("Schedule")
    return ws.get_all_values()


def parse_lat_lng(lat_raw, lng_raw):
    """Tolerant coordinate parser: handles European comma decimals (42,3601),
    both values pasted into one cell (42.36, -71.05), degree symbols, stray
    spaces/quotes, and swapped lat/lng columns. Returns (lat, lng) or None."""
    def _clean(v):
        return (v or "").strip().replace("\u00b0", "").replace("'", "").replace('"', "")
    lat_s, lng_s = _clean(lat_raw), _clean(lng_raw)
    if lat_s and not lng_s and "," in lat_s:
        parts = [p.strip() for p in lat_s.split(",") if p.strip()]
        if len(parts) == 2:
            lat_s, lng_s = parts
    if not lat_s or not lng_s:
        return None
    def _to_f(s):
        s = s.replace(" ", "")
        if "," in s and "." not in s:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
        try:
            return float(s)
        except ValueError:
            return None
    lat, lng = _to_f(lat_s), _to_f(lng_s)
    if lat is None or lng is None:
        return None
    if abs(lat) > 90 and abs(lng) <= 90:
        lat, lng = lng, lat
    elif lat < 0 and lng > 0:
        # US coordinates: lat is positive, lng negative — columns were swapped
        lat, lng = lng, lat
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return lat, lng


@st.cache_data(show_spinner=False, ttl=300)
def load_birthdays(_client, sheet_name):
    """Read the Birthdays tab: col B = customer name, col H = birthday date,
    col K = picture already taken (non-blank). Looks in the Routing sheet first,
    then the Schedule spreadsheet. Returns None if the tab exists nowhere."""
    data = None
    try:
        data = _client.open(sheet_name).worksheet("Birthdays").get_all_values()
    except Exception:
        try:
            _sid = st.secrets.get("schedule_sheet_id", "")
            if _sid:
                data = _client.open_by_key(_sid).worksheet("Birthdays").get_all_values()
        except Exception:
            pass
    if data is None:
        return None
    out = []
    for row in data[1:]:
        name = row[1].strip() if len(row) > 1 else ""
        if not name:
            continue
        h_raw = row[7].strip() if len(row) > 7 else ""
        k_filled = bool(row[10].strip()) if len(row) > 10 else False
        out.append((name.lower(), h_raw, k_filled))
    return out


BIRTHDAY_PHOTO_SHEET_ID = st.secrets.get(
    "birthday_photo_sheet_id", "1AECNsL8BLQJPJzxHQ7Tf9UDTovdLk4kIOcF6mQrC_DM")


@st.cache_data(show_spinner=False, ttl=300)
def load_birthday_photo_ids(_client):
    """Dog IDs whose birthday picture is already taken: column E of the
    "Birthdays" tab in the birthday-photo spreadsheet. Any failure returns an
    empty set, so the cake simply shows as before."""
    import re
    try:
        data = _client.open_by_key(BIRTHDAY_PHOTO_SHEET_ID).worksheet("Birthdays").get_all_values()
    except Exception:
        return frozenset()
    ids = set()
    for row in data:
        cell = row[4] if len(row) > 4 else ""
        for tok in re.split(r"[^0-9A-Za-z]+", cell):
            if tok:
                ids.add(tok.lower())
    return frozenset(ids)


class _BdaySyms(dict):
    """birthday_symbols() result plus the dog IDs that already have a picture."""
    photo_done = frozenset()


def bday_prefix(syms, customer_name, cid):
    """Emoji prefix for one pickup row. Drops the cake when the dog's ID is in
    the photo-done list (same effect as column K being filled)."""
    if not syms:
        return ""
    sym = syms.get((customer_name or "").strip().lower(), "")
    if sym:
        _c = (cid or "").strip().lower()
        _done = getattr(syms, "photo_done", ())
        if _c and (_c in _done or _c.split("-")[0] in _done):
            sym = sym.replace("🎂", "").lstrip()
    return sym


def load_bday_syms(client, sheet_name, route_date):
    syms = _BdaySyms(birthday_symbols(load_birthdays(client, sheet_name), route_date))
    if syms:
        syms.photo_done = load_birthday_photo_ids(client)
    return syms


def parse_route_date(label):
    """'Thursday July 23' -> date object (current year). None if unparseable."""
    from datetime import datetime, date
    try:
        d = datetime.strptime(label.strip(), "%A %B %d").date()
        return d.replace(year=date.today().year)
    except (ValueError, AttributeError):
        return None


def parse_any_date(raw):
    """Parse a date from a Staff-tab A1 cell in any common format.
    Returns a date object, or None if the cell has no recognizable date."""
    from datetime import datetime, date
    s = (raw or "").strip()
    if not s:
        return None
    d = parse_route_date(s)  # "Thursday July 24"
    if d:
        return d
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%B %d, %Y", "%B %d %Y",
                "%A, %B %d, %Y", "%A %B %d %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    try:  # "7/24" without a year
        return datetime.strptime(s, "%m/%d").date().replace(year=date.today().year)
    except ValueError:
        return None


@st.cache_data(show_spinner=False, ttl=300)
def load_temp_addresses(_client, sheet_id):
    """TempAddresses tab (Schedule spreadsheet): A=original ID, B=temp ID,
    C=temp address, D=start date, E=end date. Missing tab -> empty list."""
    try:
        ws = _client.open_by_key(sheet_id).worksheet("TempAddresses")
        return ws.get_all_values()
    except Exception:
        return []


def get_active_temps(temp_rows, route_date):
    """-> (active, name_ov, problems). TWO independent tables share the tab:
    ADDRESS block A-H (B=orig ID, C=temp ID, D=temp address, E/F=dates,
    G=label, H=direction) feeds active {orig: (temp, addr, label, mode)} —
    these touch the MATRIX. NAME block I-L (I=dog ID, J=temp name, K/L=dates)
    feeds name_ov {cid: temp_name} — display only, never touches the matrix.
    Either block may be filled on any row; they're read separately. Blank
    start = active through end; blank end = active from start; BOTH dates
    blank = ignored (never auto-active)."""
    active, name_ov, problems = {}, {}, []
    if not route_date:
        return active, name_ov, problems
    for row in temp_rows[2:]:  # row 1 = headers, row 2 = notes; data starts row 3
        # ── ADDRESS block (cols A-H) ──
        orig = row[1].strip() if len(row) > 1 else ""
        temp = row[2].strip() if len(row) > 2 else ""
        addr = row[3].strip() if len(row) > 3 else ""
        if orig or temp or addr:
            start = parse_any_date(row[4] if len(row) > 4 else "")
            end = parse_any_date(row[5] if len(row) > 5 else "")
            if not orig or not temp or not addr or temp == orig or (start is None and end is None):
                problems.append(f"address row for '{orig or temp or addr[:20]}' is incomplete")
            elif (start is None or start <= route_date) and (end is None or route_date <= end):
                if orig in active:
                    problems.append(f"{orig} has overlapping temp addresses — using the first")
                else:
                    label = (row[6].strip() if len(row) > 6 else "") or "DIFF ADDRESS"
                    _m = (row[7].strip().lower() if len(row) > 7 else "")
                    if _m in ("", "both"):
                        mode = "both"
                    elif _m.startswith("p"):
                        mode = "pickup"
                    elif _m.startswith("d"):
                        mode = "dropoff"
                    else:
                        problems.append(f"{orig}: direction '{_m}' in col H not recognized — using both")
                        mode = "both"
                    active[orig] = (temp, addr, label, mode)
        # ── NAME block (cols J-P; script reads L-P) — independent of addresses.
        # J=customer picker, K=original name (both for humans, script ignores),
        # L=dog's matrix/customer ID, M=new temp name (FULL replacement),
        # N=start, O=end, P=pickup/drop/blank=both ──
        n_cid = row[11].strip() if len(row) > 11 else ""
        n_name = row[12].strip() if len(row) > 12 else ""
        if n_cid or n_name:
            n_start = parse_any_date(row[13] if len(row) > 13 else "")
            n_end = parse_any_date(row[14] if len(row) > 14 else "")
            if not n_cid or not n_name or (n_start is None and n_end is None):
                problems.append(f"name row for '{n_cid or n_name[:20]}' is incomplete")
            elif (n_start is None or n_start <= route_date) and (n_end is None or route_date <= n_end):
                if n_cid in name_ov:
                    problems.append(f"{n_cid} has overlapping temp names — using the first")
                else:
                    _pm = (row[15].strip().lower() if len(row) > 15 else "")
                    if _pm in ("", "both"):
                        n_mode = "both"
                    elif _pm.startswith("p"):
                        n_mode = "pickup"
                    elif _pm.startswith("d"):
                        n_mode = "dropoff"
                    else:
                        problems.append(f"{n_cid}: direction '{_pm}' in col P not recognized — using both")
                        n_mode = "both"
                    name_ov[n_cid] = (n_name, n_mode)
    return active, name_ov, problems


class _TempRowView:
    """Read-only row wrapper redirecting temp-address IDs."""
    __slots__ = ("_row", "_rd")

    def __init__(self, row, rd):
        self._row, self._rd = row, rd

    def _k(self, k):
        return self._rd.get(k, k)

    def __getitem__(self, k):
        return self._row[self._k(k)]

    def get(self, k, default=None):
        return self._row.get(self._k(k), default)

    def __contains__(self, k):
        return self._k(k) in self._row

    def __iter__(self):
        return iter(self._row)

    def __len__(self):
        return len(self._row)

    def items(self):
        return self._row.items()

    def values(self):
        return self._row.values()

    def keys(self):
        return self._row.keys()


class _TempMatrixView:
    """Read-only matrix wrapper: lookups for an original customer ID are served
    by its temp-address ID, so the whole app routes the dog from the temporary
    address while every display/snapshot keeps the original ID. The underlying
    (cached) matrix is never mutated."""
    __slots__ = ("_m", "_rd")

    def __init__(self, m, redirect):
        self._m, self._rd = m, redirect

    def _k(self, k):
        return self._rd.get(k, k)

    def __getitem__(self, k):
        return _TempRowView(self._m[self._k(k)], self._rd)

    def get(self, k, default=None):
        row = self._m.get(self._k(k))
        return _TempRowView(row, self._rd) if row is not None else default

    def __contains__(self, k):
        return self._k(k) in self._m

    def __iter__(self):
        return iter(self._m)

    def __len__(self):
        return len(self._m)

    def keys(self):
        return self._m.keys()

    def items(self):
        return ((k, _TempRowView(v, self._rd)) for k, v in self._m.items())


def birthday_symbols(bdays, route_date):
    """Customer name (lower) -> emoji prefix for PICKUP rows.
    H before route date: nothing (missed — no action).
    H == route date:  K blank -> birthday cake + gift; K filled -> gift only.
    H after route date: K blank -> birthday cake (picture still needed); K filled -> nothing."""
    from datetime import datetime
    symbols = {}
    if route_date is None or not bdays:
        return symbols
    for name, h_raw, k_filled in bdays:
        parsed = None
        for fmt in ("%m/%d/%Y", "%m/%d/%y", "%m/%d", "%Y-%m-%d",
                    "%b %d", "%B %d", "%b %d, %Y", "%B %d, %Y"):
            try:
                parsed = datetime.strptime(h_raw, fmt).date()
                if parsed.year == 1900:
                    parsed = parsed.replace(year=route_date.year)
                break
            except ValueError:
                continue
        if parsed is None or parsed < route_date:
            continue
        if parsed == route_date:
            sym = "🎁 " if k_filled else "🎂🎁 "
        else:
            sym = "" if k_filled else "🎂 "
        if sym and (name not in symbols or "🎁" in sym):
            symbols[name] = sym
    return symbols


def is_front_dog(name):
    """FRNT anywhere in the dog's name = rides in the (single) front seat."""
    return "FRNT" in (name or "").upper()


_TEMP_NAME_LABELS = set()  # every label seen in TempAddresses col G this session
_TEMP_NAME_OVERRIDES = set()  # every temp dog name seen on the tab this session
_TEMP_NAME_ACTIVE_CIDS = set()  # cids whose temp name is active for the selected date


def strip_display_prefixes(name):
    """Strip route display decorations (birthday symbols, dropoff ◼, split-trip
    2️⃣/3️⃣) to recover the base dog name. Real name emojis (💩 etc.) are kept."""
    nm = name or ""
    changed = True
    while changed:
        changed = False
        nm2 = strip_birthday_symbols(nm)
        if nm2 != nm:
            nm, changed = nm2, True
        _toks = ["◼", "2️⃣", "3️⃣", "😎", "NEW ADDRESS ", "DIFF ADDRESS "]
        _toks += sorted((_l + " " for _l in _TEMP_NAME_LABELS), key=len, reverse=True)
        for tok in _toks:
            if nm.startswith(tok):
                nm, changed = nm[len(tok):], True
        if nm != nm.lstrip():
            nm, changed = nm.lstrip(), True
    return nm.strip()


def strip_birthday_symbols(name):
    return name.replace("🎂", "").replace("🎁", "").strip()


def get_available_dates(schedule_data):
    """Read row 1 of Schedule tab and return future dates from columns K onward."""
    from datetime import datetime, date
    
    if not schedule_data:
        return {}
    header_row = schedule_data[0]
    today = date.today()
    
    dates = {}
    for col_idx in range(10, min(len(header_row), 53)):
        date_val = header_row[col_idx].strip()
        if not date_val:
            continue
        
        # Try to parse the date
        parsed = None
        for fmt in ("%m/%d/%Y", "%m/%d/%y", "%m/%d", "%Y-%m-%d", "%b %d", "%B %d", "%b %d, %Y", "%B %d, %Y"):
            try:
                parsed = datetime.strptime(date_val, fmt).date()
                # If no year in format, assume current year
                if parsed.year == 1900:
                    parsed = parsed.replace(year=today.year)
                break
            except ValueError:
                continue
        
        if parsed is None:
            continue
        
        # Only include today and future
        if parsed < today:
            continue
        
        # Format nicely: "Monday July 20"
        display = parsed.strftime("%A %B %-d")
        dates[display] = {"col_idx": col_idx, "raw": date_val}
    
    return dates


def parse_schedule(schedule_data, date_col_idx):
    """Parse the Schedule tab for a specific date column."""
    assignments = []
    for row in schedule_data[1:]:
        if len(row) <= date_col_idx:
            continue

        customer_id = row[6].strip() if len(row) > 6 else ""
        email = row[4].strip() if len(row) > 4 else ""
        assignment_str = row[date_col_idx].strip() if len(row) > date_col_idx else ""
        # Dog count is in column BH (index 59)
        dog_count = int(row[59].strip()) if len(row) > 59 and row[59].strip().isdigit() else 1
        dog_name = row[1].strip() if len(row) > 1 else ""
        address = row[0].strip()

        if not customer_id or not assignment_str:
            continue

        # Skip cancelled dogs
        if "cancel" in assignment_str.lower():
            continue

        if ":" not in assignment_str:
            continue

        parts = assignment_str.split(":")
        driver_name = parts[0].strip()
        code = parts[1].strip() if len(parts) > 1 else ""

        # "Missed:1" / "Missed:1&2" = we showed up but the dog wasn't there.
        # The Schedule keeps the code so BILLING sees the attempted service,
        # but the optimizer ignores the dog completely: no stops, no capacity,
        # no driver warnings, no change-detection noise. (Any code after
        # "Missed:" is for billing records only.)
        if driver_name.lower() == "missed":
            continue

        # "Trial" anywhere in the code (e.g. Jon:1Trial1) = trial dog — show 😎
        # in front of the name everywhere (routes, surgical, checklist).
        is_trial = "trial" in code.lower()

        # "XX" with THREE OR MORE digits (e.g. 1XX23) = ride-along dog: rides
        # in the van, takes capacity, shows on the checklist, NO route stops.
        # "XX" with exactly TWO digits (1XX1, 1XX3, 2XX2) = normally ROUTED
        # dog (pickup first digit, drop last digit, span capacity as usual).
        is_ride_along = "xx" in code.lower() and len(re.findall(r"\d", code)) >= 3

        # Code ending in LETTERS (no digit at the end) = PICKUP ONLY, no
        # drop-off stop. e.g. "1Potty" (potty visit — billing keyword kept in
        # the Schedule) or "1XX" (overnight provider takes the dog; XX tells
        # billing not to charge). Codes ending in a digit are normal.
        no_dropoff = bool(code.strip()) and not code.strip()[-1].isdigit()

        # ── XX codes (Elizabeth, Sep 2026 spec) ─────────────────────────
        # [P]XX[D]: digit before XX = pickup group; digit after = drop-off
        # group (drop happens in trip D+1). A missing side = no stop on that
        # side: the dog starts or ends the day at the DRIVER'S home.
        # Capacity/checklist span = (P or driver's first group) .. (D or
        # driver's last group). "1XX23" (3+ digits) stays the sleepover
        # sentinel: capacity all day, no stops, one pinned display row.
        #   1XX3 -> pickup t1, drop t4 (unchanged)   1XX -> pickup t1, no drop, seat all day
        #   XX2  -> NO pickup, drop t3, seat groups 1-2   1XX1 -> group 1 only
        # ── Potty codes (Elizabeth, Sep 2026): "NPotty" = a routed VISIT during
        # trip N (N may be 1-4; trip 4 is the final drop-off run). The driver
        # stops at the house, lets the dog potty, and continues — the dog never
        # boards the van, takes NO capacity, and belongs to NO group/checklist.
        is_potty = "potty" in code.lower()

        no_pickup = False
        _xm = re.search(r"(\d?)\s*[Xx]{2}\s*(\d*)", code)
        if _xm and not is_ride_along:
            _pre, _post = _xm.group(1), _xm.group(2)
            no_pickup = (_pre == "" and _post != "")
            _xx_pickup = int(_pre) if _pre else 1          # open start: on board from first trip
            _xx_dropoff = int(_post[-1]) if _post else 3   # open end: stays on board to last trip
        else:
            _xx_pickup = _xx_dropoff = None

        # Handle "!" split — dog goes home between groups (e.g., "1!3" = group 1, then group 3 separately)
        if "!" in code:
            sub_codes = code.split("!")
            for sub_code in sub_codes:
                digits = re.findall(r"\d", sub_code)
                if not digits:
                    continue
                assignments.append({
                    "customer_id": customer_id,
                    "driver": driver_name,
                    "pickup_group": int(digits[0]),
                    "dropoff_group": int(digits[-1]),
                    "no_pickup": False,
                    "no_dropoff": no_dropoff,
                    "is_potty": is_potty,
                    "dog_count": dog_count,
                    "is_staff_dog": (email == ""),
                    "is_ride_along": is_ride_along,
                    "dog_name": ("😎" + dog_name if is_trial else dog_name),
                    "address": address,
                    "raw": assignment_str,
                })
        else:
            digits = re.findall(r"\d", code)
            if not digits:
                continue
            assignments.append({
                "customer_id": customer_id,
                "driver": driver_name,
                "pickup_group": _xx_pickup if _xx_pickup is not None else int(digits[0]),
                "dropoff_group": _xx_dropoff if _xx_dropoff is not None else int(digits[-1]),
                "no_pickup": no_pickup,
                "no_dropoff": no_dropoff,
                "is_potty": is_potty,
                "dog_count": dog_count,
                "is_staff_dog": (email == ""),
                "is_ride_along": is_ride_along,
                "dog_name": ("😎" + dog_name if is_trial else dog_name),
                "address": address,
                "raw": assignment_str,
            })
    return assignments


# =============================================================================
# PARSING
# =============================================================================

def parse_staff(data):
    drivers = {}
    for row in data[1:]:
        if len(row) < 9:
            continue
        name = row[0].strip()
        status = row[1].strip()
        field_id = row[6].strip()
        parking_id = row[7].strip()
        capacity_str = row[8].strip()

        if not name:
            continue

        capacity = int(capacity_str) if capacity_str.isdigit() else 0

        drivers[name] = {
            "field_id": field_id,
            "parking_id": parking_id,
            "capacity": capacity,
            "field_address": row[2].strip() if len(row) > 2 else "",
            "parking_address": row[4].strip() if len(row) > 4 else "",
        }
    return drivers


def derive_groups(assignments, driver_name):
    """Determine a driver's groups from actual assignments in the Schedule tab.

    Only dogs that actually get ROUTED count toward the leg structure: staff/
    personal dogs (blank email, e.g. an arbitrary 'Ali:123' on a staffer's own
    dog) and ride-along XX dogs (e.g. 'Ali:1XX23' overnights) occupy capacity
    but never create a group. Without this, a phantom group 3 sends a driver
    back to the field after their real last group instead of to parking."""
    driver_dogs = [a for a in assignments if a["driver"] == driver_name
                   and not a["is_staff_dog"] and not a.get("is_ride_along")]
    if not driver_dogs:
        return []
    # Trips are CONTIGUOUS from the first pickup group to the last. Using the
    # set of pickup groups alone skips the return run for an in-between group:
    # a driver with pickups in groups 1 and 3 (no group 2) jumped 1 -> 3 and
    # Group-1-only dogs missed their Trip 2 drop-off (the "Otten bug").
    # no_pickup (XXD) dogs don't create pickup groups.
    _pgs = [a["pickup_group"] for a in driver_dogs
            if not a.get("no_pickup") and not a.get("is_potty")]
    if not _pgs:
        _pgs = [a["dropoff_group"] for a in driver_dogs if not a.get("is_potty")]
    if not _pgs:
        return []
    # A dog that STAYS past the driver's last pickup group (e.g. a driver whose
    # group 3 is all "2&3" carry-overs, or an XX3 ride-home) still makes that
    # later group real. Without this the day ended one trip early: those dogs
    # were sent home in Trip 3 and the driver showed no group 3 at all.
    _dgs = [a["dropoff_group"] for a in driver_dogs
            if not a.get("no_dropoff") and not a.get("is_potty")]
    _last = max(_pgs + [g for g in _dgs if g <= 3])
    return list(range(min(_pgs), _last + 1))


# =============================================================================
# ROUTE SOLVER
# =============================================================================

def solve_driver(matrix, driver_name, config, dogs, schedule_lookup):
    groups = config["groups"]
    if not groups:
        return []   # nothing routable (staff/ride-along only) — no legs to build
    field = config["field_id"]
    parking = config["parking_id"]
    capacity = config["capacity"]
    field_address = config.get("field_address", "")
    parking_address = config.get("parking_address", "")

    # Ride-along (XX) dogs get the same treatment as staff dogs here:
    # they occupy capacity across their group span but are never given stops.
    customer_dogs = [d for d in dogs if not d["is_staff_dog"] and not d.get("is_ride_along")]
    staff_dogs = [d for d in dogs if d["is_staff_dog"] or d.get("is_ride_along")]

    no_parking_sub = bool(field) and not parking
    if no_parking_sub:
        parking = field  # no parking ID — start and end the day at the field

    # FRNT front-seat dogs — one front seat per van, so at most one FRNT dog
    # on board at any moment. Riding (staff/XX) FRNT dogs occupy it for their span.
    front_riding = [d for d in staff_dogs if is_front_dog(d.get("dog_name"))]

    dog_lookup = {d["customer_id"]: d for d in customer_dogs}

    # One-direction temp addresses: redirect the matrix PER LEG by the role the
    # dog plays in that leg. IDs stay original everywhere; only distances shift.
    def _dir_rd(ds, role):
        rd = {}
        for d in ds:
            td = d.get("temp_dir")
            if td and td.get("mid") and td["mode"] == role:
                rd[d["customer_id"]] = td["mid"]
        return rd

    def _leg_matrix(rd):
        return _TempMatrixView(matrix, rd) if rd else matrix

    def _apply_dir_temp_display(rows_out):
        """Per-action temp decorations: address+label for one-direction temp
        ADDRESSES, and base-name replacement for one-direction temp NAMES
        (row decorations like ◼/2️⃣/🎂 are kept). Covers all paths incl.
        forced safety rows."""
        for r in rows_out:
            d = dog_lookup.get(r.get("Customer ID"), {})
            if not isinstance(d, dict):
                continue
            _act = r.get("Action")
            tn = d.get("temp_name_dir")
            if tn and (
                (tn["mode"] == "pickup" and _act == "PICK UP")
                or (tn["mode"] == "dropoff" and _act == "DROP OFF")
            ):
                _cur = r.get("Dog Name") or ""
                _b = strip_display_prefixes(_cur)
                if _b and _cur.endswith(_b):
                    r["Dog Name"] = _cur[: len(_cur) - len(_b)] + tn["name"]
                else:
                    r["Dog Name"] = tn["name"]
            td = d.get("temp_dir")
            if td and (
                (td["mode"] == "pickup" and _act == "PICK UP")
                or (td["mode"] == "dropoff" and _act == "DROP OFF")
            ):
                r["Address"] = td["addr"]
                r["Dog Name"] = td["label"] + " " + (r.get("Dog Name") or "")
        return rows_out

    # Build a set of all customer_ids that have a ! assignment (split groups)
    split_dogs = {}
    for d in customer_dogs:
        raw = d.get("raw", "")
        if "!" in raw:
            code = raw.split(":")[1] if ":" in raw else ""
            split_dogs[d["customer_id"]] = code

    def get_dog_display_name(loc_id, action):
        """Build dog name with symbols based on action and assignment."""
        d = dog_lookup.get(loc_id, {})
        if not d:
            return ""
        name = d.get("dog_name", loc_id)

        if action in ("DROP OFF",):
            return f"◼{name}"

        if action == "PICK UP":
            cid = d.get("customer_id", "")
            # Check for split groups (!)
            if cid in split_dogs:
                code = split_dogs[cid]
                parts = code.split("!")
                group_nums = []
                for p in parts:
                    digits = re.findall(r"\d", p)
                    if digits:
                        group_nums.append(digits[0])
                return f"{' & '.join(group_nums)} {name}"

            # Check how many groups the dog is staying for
            pickup = d.get("pickup_group", 0)
            dropoff = d.get("dropoff_group", 0)
            groups_staying = dropoff - pickup + 1

            if groups_staying == 3:
                return f"3️⃣{name}"
            elif groups_staying == 2:
                return f"2️⃣{name}"
            else:
                return name

        return name

    def get_extra_info(loc_id):
        """Get phone, customer name, instructions, breed, house desc from schedule lookup."""
        info = schedule_lookup.get(loc_id, {})
        return {
            "Phone": info.get("phone", ""),
            "Customer Name": info.get("customer_name", ""),
            "Instructions": info.get("instructions", ""),
            "Dog Breed": info.get("dog_breed", ""),
            "House Description": info.get("house_description", ""),
        }

    results = []

    def _note_row(tag, msg):
        results.append({
            "Driver": driver_name, "Leg": 0, "Stop": 0,
            "Action": tag, "Customer ID": "",
            "Dog Name": msg,
            "Address": "", "Phone": "", "Customer Name": "",
            "Instructions": "", "Dog Breed": "", "House Description": "",
            "Dogs at Stop": "", "Dogs on Board": "",
            "Assignment": driver_name, "Drive Min": "",
        })

    def _front_warn(msg):
        _note_row("⚠️ FRONT SEAT",
                  f"{msg} Route still built — fix the schedule or check by hand.")

    if no_parking_sub:
        _note_row("⚠️ NO PARKING ID",
                  "No parking ID in the Staff tab — route starts and ends at the field.")

    # ── Sleepover ride-alongs (1XX23): no stops anywhere, but the dog appears
    # ONCE on the schedule — pinned as the first row of Trip 1, full details
    # incl. home address (informational: the dog rides from the driver's home).
    # Display-only: never optimized, never a real stop (Elizabeth, Sep 2026). ──
    if groups:
        for _ra in staff_dogs:
            if not _ra.get("is_ride_along") or _ra.get("is_staff_dog"):
                continue
            _rx = get_extra_info(_ra["customer_id"])
            results.append({
                "Driver": driver_name, "Leg": groups[0], "Stop": 0,
                "Action": "RIDE-ALONG", "Customer ID": _ra["customer_id"],
                "Dog Name": "🛏️ " + (_ra.get("dog_name") or _ra["customer_id"]) +
                            " | RIDE-ALONG (from driver's home)",
                "Address": _ra.get("address", ""),
                "Phone": _rx.get("Phone", ""),
                "Customer Name": _rx.get("Customer Name", ""),
                "Instructions": _rx.get("Instructions", ""),
                "Dog Breed": _rx.get("Dog Breed", ""),
                "House Description": _rx.get("House Description", ""),
                "Dogs at Stop": "", "Dogs on Board": "",
                "Assignment": _ra.get("raw", "") or driver_name, "Drive Min": "",
            })

    if not field:
        # ── NO STAFF ANCHORS: never skip anyone. Route house-to-house per group,
        #    nearest-neighbor order, no parking start / field stops / capacity. ──
        _note_row("⚠️ NO STAFF ROW",
                  "No usable Staff row — routed house-to-house with no parking or "
                  "field stops and no capacity limit. Fill in the Staff tab for real routing.")
        _fr = [d.get("dog_name") or d["customer_id"] for d in customer_dogs + staff_dogs
               if is_front_dog(d.get("dog_name"))]
        if len(_fr) > 1:
            _front_warn(f"{', '.join(_fr)} are all on this driver, which has no field "
                        f"structure to sequence the front seat around.")

        def _nn_order(ds, rd=None):
            remaining = list(ds)
            if not remaining:
                return []
            _m2 = _leg_matrix(rd)
            ordered = [remaining.pop(0)]
            while remaining:
                last = ordered[-1]["customer_id"]
                nxt = min(remaining,
                          key=lambda d: float(_m2.get(last, {}).get(d["customer_id"], 9999)))
                remaining.remove(nxt)
                ordered.append(nxt)
            return ordered

        load = 0
        leg = 0
        last_g = groups[-1] if groups else 0
        for g in groups:
            picks = [d for d in customer_dogs if d["pickup_group"] == g]
            drops = [d for d in customer_dogs
                     if (d["dropoff_group"] == g or (g == last_g and d["dropoff_group"] > g))
                     and not d.get("no_dropoff")]
            for action, ds in (("PICK UP", picks), ("DROP OFF", drops)):
                ds = _nn_order(ds, _dir_rd(ds, "pickup" if action == "PICK UP" else "dropoff"))
                if not ds:
                    continue
                leg = g if action == "PICK UP" else g + 1
                for i, d in enumerate(ds):
                    load += d["dog_count"] if action == "PICK UP" else -d["dog_count"]
                    extra = get_extra_info(d["customer_id"])
                    results.append({
                        "Driver": driver_name, "Leg": leg, "Stop": i + 1,
                        "Action": action, "Customer ID": d["customer_id"],
                        "Dog Name": get_dog_display_name(d["customer_id"], action),
                        "Address": d.get("address", ""),
                        "Phone": extra.get("Phone", ""),
                        "Customer Name": extra.get("Customer Name", ""),
                        "Instructions": extra.get("Instructions", ""),
                        "Dog Breed": extra.get("Dog Breed", ""),
                        "House Description": extra.get("House Description", ""),
                        "Dogs at Stop": d.get("dog_count", ""),
                        "Dogs on Board": max(load, 0),
                        "Assignment": d.get("raw", "") or driver_name,
                        "Drive Min": "",
                    })
        return _apply_dir_temp_display(results)

    for leg_num in range(len(groups) + 1):

        if leg_num == 0:
            current_group = groups[0]
            pickup_dogs = [
                d for d in customer_dogs
                if d["pickup_group"] == current_group and d["customer_id"] in matrix
                and not d.get("no_pickup") and not d.get("is_potty")
            ]
            # Potty visits scheduled during this trip ride along as plain stops
            pickup_dogs += [d for d in customer_dogs if d.get("is_potty")
                            and d["pickup_group"] == current_group
                            and d["customer_id"] in matrix]
            if not pickup_dogs:
                continue

            _front_names = [d.get("dog_name") or d["customer_id"] for d in pickup_dogs
                            if is_front_dog(d.get("dog_name"))]
            _front_names += [d.get("dog_name") or d["customer_id"] for d in front_riding
                             if d["pickup_group"] <= current_group <= d["dropoff_group"]]
            if len(_front_names) > 1:
                _front_warn(f"{', '.join(_front_names)} are all in group {current_group} pickups — "
                            f"they'd share the front seat with no drop-off in between.")

            stop_ids = [d["customer_id"] for d in pickup_dogs]
            total_dogs = sum(d["dog_count"] for d in pickup_dogs)
            result = solve_simple_trip(_leg_matrix(_dir_rd(pickup_dogs, "pickup")),
                                       stop_ids, parking, field)

            if result:
                route, dist = result
                for i, loc_id in enumerate(route):
                    d = dog_lookup.get(loc_id, {})
                    extra = get_extra_info(loc_id)
                    if loc_id == parking:
                        action = "START"
                        display_name = "Leave Parking"
                        addr = parking_address
                    elif loc_id == field:
                        action = "ARRIVE"
                        display_name = "Arrive at Field"
                        addr = field_address
                    else:
                        action = "PICK UP"
                        display_name = get_dog_display_name(loc_id, action)
                        addr = d.get("address", "")
                    results.append({
                        "Driver": driver_name, "Leg": groups[0], "Stop": i + 1,
                        "Action": action, "Customer ID": loc_id,
                        "Dog Name": display_name, "Address": addr,
                        "Phone": extra.get("Phone", ""),
                        "Customer Name": extra.get("Customer Name", ""),
                        "Instructions": extra.get("Instructions", ""),
                        "Dog Breed": extra.get("Dog Breed", ""),
                        "House Description": extra.get("House Description", ""),
                        "Dogs at Stop": d.get("dog_count", ""),
                        "Dogs on Board": "", "Assignment": d.get("raw", "") or driver_name,
                        "Drive Min": round(dist, 1) if loc_id == field else "",
                    })
            else:
                results.append({
                    "Driver": driver_name, "Leg": groups[0], "Stop": 0,
                    "Action": "⚠️ FAILED", "Customer ID": "",
                    "Dog Name": f"Leg FAILED: {len(pickup_dogs)} stops, {total_dogs} dogs, capacity {capacity}",
                    "Address": "", "Phone": "", "Customer Name": "",
                    "Instructions": "", "Dog Breed": "", "House Description": "",
                    "Dogs at Stop": "", "Dogs on Board": "",
                    "Assignment": driver_name, "Drive Min": "",
                })

        elif leg_num < len(groups):
            prev_group = groups[leg_num - 1]
            next_group = groups[leg_num]

            dropoffs = [
                (d["customer_id"], d["dog_count"])
                for d in customer_dogs
                if d["dropoff_group"] == prev_group and d["customer_id"] in matrix
                and not d.get("no_dropoff")
            ]
            pickups = [
                (d["customer_id"], d["dog_count"])
                for d in customer_dogs
                if d["pickup_group"] == next_group and d["customer_id"] in matrix
                and not d.get("no_pickup") and not d.get("is_potty")
            ]
            # Potty visits during this trip: routed stop, ZERO capacity demand
            pickups += [(d["customer_id"], 0) for d in customer_dogs
                        if d.get("is_potty") and d["pickup_group"] == next_group
                        and d["customer_id"] in matrix]

            staying_customer = sum(
                d["dog_count"] for d in customer_dogs
                if d["pickup_group"] < next_group
                and d["dropoff_group"] > prev_group
                and d["pickup_group"] <= prev_group
                and not d.get("is_potty")
            )
            staying_staff = sum(
                d["dog_count"] for d in staff_dogs
                if d["pickup_group"] <= next_group and d["dropoff_group"] >= prev_group
            )

            dogs_being_dropped = sum(cnt for _, cnt in dropoffs)
            dogs_being_picked = sum(cnt for _, cnt in pickups)
            initial_load = dogs_being_dropped + staying_customer + staying_staff

            if not dropoffs and not pickups:
                continue

            # ── Front-seat (FRNT) info for this leg ──
            _name_of = {d["customer_id"]: d.get("dog_name", "") for d in customer_dogs}
            front_drop_ids = {c for c, _ in dropoffs if is_front_dog(_name_of.get(c))}
            front_pick_ids = {c for c, _ in pickups if is_front_dog(_name_of.get(c))}
            front_staying = sum(
                1 for d in customer_dogs
                if d["pickup_group"] < next_group
                and d["dropoff_group"] > prev_group
                and d["pickup_group"] <= prev_group
                and is_front_dog(d.get("dog_name"))
            )
            front_ride_cnt = sum(
                1 for d in front_riding
                if d["pickup_group"] <= next_group and d["dropoff_group"] >= prev_group
            )
            front_initial = len(front_drop_ids) + front_staying + front_ride_cnt
            front_end = len(front_pick_ids) + front_staying + front_ride_cnt
            _front_kw = {}
            if front_initial > 1 or front_end > 1:
                _fn = sorted({_name_of.get(c, c) for c in (front_drop_ids | front_pick_ids)})
                _front_warn(f"more than one FRNT dog must be on board at once during "
                            f"groups {prev_group}→{next_group} ({', '.join(_fn) or 'incl. riding dogs'}).")
            elif front_initial or front_pick_ids:
                _front_kw = dict(front_drop_ids=front_drop_ids,
                                 front_pick_ids=front_pick_ids,
                                 front_initial=front_initial)

            _ileg_rd = {}
            _ileg_rd.update(_dir_rd([d for d in customer_dogs
                                     if d["dropoff_group"] == prev_group], "dropoff"))
            _ileg_rd.update(_dir_rd([d for d in customer_dogs
                                     if d["pickup_group"] == next_group], "pickup"))
            _im = _leg_matrix(_ileg_rd)

            result = solve_interleaved_trip(
                _im, dropoffs, pickups, field, field, capacity, initial_load, **_front_kw
            )

            # Over-assigned leg: relax capacity ONE seat at a time, so the route
            # runs exactly as tight as physics requires and no tighter.
            # If +4 still isn't enough (e.g. a pile of stay-through "2&3" dogs),
            # NEVER fail the leg: jump to the smallest load that can physically
            # work (every drop-off before every pickup) and flag it loudly.
            _need = max(initial_load, initial_load - dogs_being_dropped + dogs_being_picked)
            _relax = [1, 2, 3, 4] + ([_need - capacity] if _need > capacity + 4 else [])
            _used_extra = 0
            if result is None:
                for _extra in _relax:
                    result = solve_interleaved_trip(
                        _im, dropoffs, pickups, field, field, capacity + _extra, initial_load, **_front_kw
                    )
                    if result is not None:
                        _used_extra = _extra
                        break

            # Never let the front-seat rule kill a route: drop it, warn, retry
            if result is None and _front_kw:
                result = solve_interleaved_trip(
                    _im, dropoffs, pickups, field, field, capacity, initial_load
                )
                if result is None:
                    for _extra in _relax:
                        result = solve_interleaved_trip(
                            _im, dropoffs, pickups, field, field, capacity + _extra, initial_load
                        )
                        if result is not None:
                            _used_extra = _extra
                            break
                if result is not None:
                    _front_warn(f"couldn't order stops to keep only one FRNT dog up front "
                                f"during groups {prev_group}→{next_group} — check this route by hand.")

            if result and _used_extra > 4:
                _note_row("⚠️ OVER CAPACITY",
                          f"Trip {next_group}: {capacity + _used_extra} dogs on board at once "
                          f"(capacity {capacity}). Route still built — move dogs to another driver.")

            if result:
                route, dist = result
                for i, (loc_id, load, action_raw) in enumerate(route):
                    d = dog_lookup.get(loc_id, {})
                    extra = get_extra_info(loc_id)
                    if action_raw == "LEAVE FIELD":
                        display_name, addr = "Leave Field", field_address
                    elif action_raw == "ARRIVE FIELD":
                        display_name, addr = "Arrive at Field", field_address
                    else:
                        display_name = get_dog_display_name(loc_id, action_raw)
                        addr = d.get("address", "")
                    results.append({
                        "Driver": driver_name, "Leg": next_group, "Stop": i + 1,
                        "Action": action_raw, "Customer ID": loc_id,
                        "Dog Name": display_name, "Address": addr,
                        "Phone": extra.get("Phone", ""),
                        "Customer Name": extra.get("Customer Name", ""),
                        "Instructions": extra.get("Instructions", ""),
                        "Dog Breed": extra.get("Dog Breed", ""),
                        "House Description": extra.get("House Description", ""),
                        "Dogs at Stop": d.get("dog_count", ""),
                        "Dogs on Board": load, "Assignment": d.get("raw", "") or driver_name,
                        "Drive Min": round(dist, 1) if action_raw == "ARRIVE FIELD" else "",
                    })
            else:
                results.append({
                    "Driver": driver_name, "Leg": next_group, "Stop": 0,
                    "Action": "⚠️ FAILED", "Customer ID": "",
                    "Dog Name": f"Interleaved leg FAILED: drop {len(dropoffs)} ({dogs_being_dropped} dogs) + pick {len(pickups)} ({dogs_being_picked} dogs) + {staying_customer + staying_staff} staying = {initial_load} initial load, capacity {capacity}",
                    "Address": "", "Phone": "", "Customer Name": "",
                    "Instructions": "", "Dog Breed": "", "House Description": "",
                    "Dogs at Stop": "", "Dogs on Board": "",
                    "Assignment": driver_name, "Drive Min": "",
                })

        else:
            last_group = groups[-1]
            dropoff_dogs = [
                d for d in customer_dogs
                if d["dropoff_group"] >= last_group and d["customer_id"] in matrix
                and not d.get("no_dropoff")
            ]
            # Potty visits during the FINAL trip (label = last group + 1):
            # routed into the drop-off run as plain stops (no capacity there).
            dropoff_dogs += [d for d in customer_dogs if d.get("is_potty")
                             and d["pickup_group"] == last_group + 1
                             and d["customer_id"] in matrix]
            if not dropoff_dogs:
                continue

            stop_ids = [d["customer_id"] for d in dropoff_dogs]
            result = solve_simple_trip(_leg_matrix(_dir_rd(dropoff_dogs, "dropoff")),
                                       stop_ids, field, parking)

            if result:
                route, dist = result
                for i, loc_id in enumerate(route):
                    d = dog_lookup.get(loc_id, {})
                    extra = get_extra_info(loc_id)
                    if loc_id == field:
                        action = "LEAVE"
                        display_name, addr = "Leave Field", field_address
                    elif loc_id == parking:
                        action = "ARRIVE"
                        display_name, addr = "Arrive at Parking", parking_address
                    else:
                        action = "DROP OFF"
                        display_name = get_dog_display_name(loc_id, action)
                        addr = d.get("address", "")
                    results.append({
                        "Driver": driver_name, "Leg": groups[-1] + 1, "Stop": i + 1,
                        "Action": action, "Customer ID": loc_id,
                        "Dog Name": display_name, "Address": addr,
                        "Phone": extra.get("Phone", ""),
                        "Customer Name": extra.get("Customer Name", ""),
                        "Instructions": extra.get("Instructions", ""),
                        "Dog Breed": extra.get("Dog Breed", ""),
                        "House Description": extra.get("House Description", ""),
                        "Dogs at Stop": d.get("dog_count", ""),
                        "Dogs on Board": "", "Assignment": d.get("raw", "") or driver_name,
                        "Drive Min": round(dist, 1) if loc_id == parking else "",
                    })

    # ── NEVER-SKIP SAFETY PASS ──────────────────────────────────────────
    # Every schedule dog MUST appear on the route. If any customer dog made
    # it through all the legs without a row (whatever the cause), force it
    # in at the end of its proper trips with a loud note. Out of order beats
    # left off — always.
    # Checked per ACTION: a dog whose pickup leg failed but whose drop-off was
    # routed (or the reverse) used to count as "routed" and lost that stop.
    _have_acts = {}
    for r in results:
        if r.get("Action") in ("PICK UP", "DROP OFF") and r.get("Customer ID"):
            _hk = (r["Customer ID"], r["Action"])
            _have_acts[_hk] = _have_acts.get(_hk, 0) + 1
    for d in customer_dogs:
        if d.get("is_potty"):
            _acts = [("POTTY", d["pickup_group"])]
            if (_have_acts.get((d["customer_id"], "PICK UP"))
                    or _have_acts.get((d["customer_id"], "DROP OFF"))):
                _acts = []
        else:
            _acts = [] if d.get("no_pickup") else [("PICK UP", d["pickup_group"])]
            if not d.get("no_dropoff"):
                _acts.append(("DROP OFF", d["dropoff_group"] + 1))
            _missing = []
            for _act, _lg in _acts:
                if _have_acts.get((d["customer_id"], _act), 0) > 0:
                    _have_acts[(d["customer_id"], _act)] -= 1
                else:
                    _missing.append((_act, _lg))
            _acts = _missing
        if not _acts:
            continue
        _inmx = "was in matrix" if d["customer_id"] in matrix else "NOT in matrix at solve time"
        _what = " + ".join(a.lower() for a, _ in _acts)
        _note_row("⚠️ UNROUTED — FORCED IN",
                  f"{d.get('dog_name') or d['customer_id']}: the optimizer produced no "
                  f"{_what} for this dog ({_inmx}) — appended manually "
                  f"at the end of its trip. Drive order for it is NOT optimized.")
        _extra = get_extra_info(d["customer_id"])
        for _act, _lg in _acts:
            results.append({
                "Driver": driver_name, "Leg": _lg, "Stop": 999,
                "Action": _act, "Customer ID": d["customer_id"],
                "Dog Name": get_dog_display_name(d["customer_id"], _act),
                "Address": d.get("address", ""),
                "Phone": _extra.get("Phone", ""),
                "Customer Name": _extra.get("Customer Name", ""),
                "Instructions": _extra.get("Instructions", ""),
                "Dog Breed": _extra.get("Dog Breed", ""),
                "House Description": _extra.get("House Description", ""),
                "Dogs at Stop": d.get("dog_count", ""),
                "Dogs on Board": "",
                "Assignment": d.get("raw", "") or driver_name,
                "Drive Min": "",
            })

    # ── Potty rows: relabel as POTTY visits (not pickups/drops) so they never
    # count as group membership (checklist ignores non-PICK UP/DROP OFF) and
    # drivers see at a glance it's a stop-and-go visit. ──
    _potty_ids = {d["customer_id"] for d in customer_dogs if d.get("is_potty")}
    for r in results:
        if r.get("Customer ID") in _potty_ids and r.get("Action") in ("PICK UP", "DROP OFF"):
            r["Action"] = "POTTY"
            _nm = (r.get("Dog Name") or "").replace("◼", "").strip()
            r["Dog Name"] = "🚽 " + _nm + " | POTTY BREAK (no pickup)"
            r["Dogs at Stop"] = ""

    return _apply_dir_temp_display(results)


# =============================================================================
# WRITE TO SHEET
# =============================================================================

def _retry_429(fn, waits=(20, 30, 45)):
    """Run fn(); on a Sheets 'per minute' 429 quota error wait and retry.
    The read quota is 60 requests/min per user and resets within a minute, so a
    short wait almost always succeeds. Any other error is raised unchanged."""
    import time as _time
    for _w in waits:
        try:
            return fn()
        except gspread.exceptions.APIError as _e:
            if "429" not in str(_e) and "Quota exceeded" not in str(_e):
                raise
            _time.sleep(_w)
    return fn()


def write_results_to_sheet(client, sheet_name, new_results, optimized_drivers, selected_date, ride_alongs=None):
    """Write routes to sheet with date tracking."""
    sheet = _retry_429(lambda: _open_output_sheet(client, sheet_name))
    
    header = ["Assignment", "Stop", "Dog Name", "Address", "Phone",
              "Customer Name", "Instructions", "Dog Breed", "House Description",
              "Driver Trip", "Customer ID"]

    # Read existing data for name preservation and merging
    existing_rows = []
    custom_names = {}
    try:
        existing_ws = _retry_429(lambda: sheet.worksheet(_routes_tab_name()))
        existing_data = _retry_429(existing_ws.get_all_values)
        
        # Check if existing data is from the same date
        existing_date = (existing_data[0][0] if existing_data and existing_data[0] else "").strip()
        same_date = (existing_date == selected_date.strip())

        # NOTE: get_all_values pads every row to the sheet's full width (15 cols,
        # because the checklist lives in M/N/O), so compare ONLY the first 11 cells —
        # comparing the whole padded row silently disabled merging and caused partial
        # optimizes to wipe the other drivers' routes.
        _row2 = [c.strip() for c in existing_data[1][:len(header)]] if len(existing_data) > 1 else []
        # Header-compatible = same shape, ignoring renamed column labels (e.g. the
        # "Min to Next" -> "Stop" rename): anchor on the first and last columns so a
        # label change never silently disables merging and wipes other drivers.
        _hdr_ok = (len(_row2) == len(header)
                   and _row2 and _row2[0] == header[0]
                   and _row2[-1] == _swap_bk(header)[-1])
        if same_date and _hdr_ok:
            # Same date — check for manual name edits and merge
            for row in existing_data[2:]:  # skip date row and header
                # Manual-name preservation REMOVED (Aug 4): the Routes page is
                # output-only. Permanent renames -> Schedule column B; temporary
                # renames -> TempAddresses cols L-P. (The old harvest guessed
                # whether a sheet name was a manual edit and kept guessing wrong.)

                # Merge: ALWAYS keep rows for drivers NOT being re-optimized,
                # no matter how many drivers this run covers.
                if len(row) > 0 and ":" in row[0]:
                    row_driver = row[0].split(":")[0]
                    if row_driver not in optimized_drivers:
                        existing_rows.append(_swap_bk(row))
                elif len(row) > 9 and row[9]:
                    import re as _re
                    driver_match = _re.match(r'([A-Za-z]+)', row[9])
                    if driver_match and driver_match.group(1) not in optimized_drivers:
                        existing_rows.append(_swap_bk(row))
        # Different date or no header match — full rewrite, no merge
        
    except gspread.exceptions.WorksheetNotFound:
        pass

    # Build new rows with name preservation
    try:
        _bd_syms = load_bday_syms(client, sheet_name,
                                  parse_route_date(selected_date))
    except Exception:
        _bd_syms = {}

    new_rows = []
    _seq_counts = {}  # per-trip stop sequence for column B
    for r in new_results:
        driver_trip = f"{r.get('Driver', '')}{r.get('Leg', '')}"
        cid = r.get("Customer ID", "")
        
        dog_name = r.get("Dog Name", "")
        if _bd_syms and r.get("Action", "") == "PICK UP":
            _s = bday_prefix(_bd_syms, r.get("Customer Name", ""), cid)
            if _s:
                dog_name = _s + strip_birthday_symbols(dog_name)

        _seq_counts[driver_trip] = _seq_counts.get(driver_trip, 0) + 1
        new_rows.append([
            r.get("Assignment", ""),
            _seq_counts[driver_trip],
            dog_name,
            r.get("Address", ""),
            r.get("Phone", ""),
            r.get("Customer Name", ""),
            r.get("Instructions", ""),
            r.get("Dog Breed", ""),
            r.get("House Description", ""),
            driver_trip,
            cid,
        ])

    all_rows = existing_rows + new_rows

    # Build checklist for columns M, N, O — from the MERGED rows, so drivers that
    # weren't re-optimized keep their checklist entries (bug fix)
    checklist_rows = build_driver_checklist(rows_to_checklist_results(all_rows), ride_alongs)
    
    max_rows = max(len(all_rows), len(checklist_rows)) + 2  # +2 for date row and header
    try:
        ws = sheet.worksheet(_routes_tab_name())
        ws.clear()  # refill in place — the tab keeps its identity/links
        ws.resize(rows=max_rows, cols=15)
    except gspread.exceptions.WorksheetNotFound:
        ws = sheet.add_worksheet(title=_routes_tab_name(), rows=max_rows, cols=15)
    
    # Row 1: Date
    ws.update(range_name="A1", values=[[selected_date]])
    
    # Row 2: Header
    ws.update(range_name="A2", values=[_swap_bk(header)])
    
    # Row 3+: Data
    if all_rows:
        ws.update(range_name="A3", values=[_swap_bk(r) for r in all_rows])

    # Checklist header and data (columns M-O)
    checklist_header = ["Dog", "Trip", "Driver"]
    ws.update(range_name="M1", values=[[selected_date]])
    ws.update(range_name="M2", values=[checklist_header])
    if checklist_rows:
        ws.update(range_name="M3", values=checklist_rows)

    return len(all_rows)


ANCHOR_ID_RE = re.compile(r"^\d+[FP]$")


def rows_to_checklist_results(rows):
    """Convert sheet-format rows (lists) into dicts build_driver_checklist understands.
    Fixes the bug where partial re-runs dropped non-optimized drivers from the checklist."""
    out = []
    for row in rows:
        if not row or len(row) < 11:
            continue
        cid = (row[10] or "").strip()
        if not cid or ANCHOR_ID_RE.match(cid):
            continue
        assign = (row[0] or "").strip()
        driver = assign.split(":")[0].strip() if ":" in assign else ""
        if not driver and len(row) > 9 and row[9]:
            m = re.match(r"([A-Za-z]+)", row[9])
            driver = m.group(1) if m else ""
        if not driver:
            continue
        out.append({
            "Driver": driver, "Customer ID": cid, "Action": "PICK UP",
            "Dog Name": row[2] or "", "Assignment": assign,
        })
    return out


def _surgical_compute(rows, matrix, driver_name, config, assignments, schedule_lookup, target_cid=None, bday_syms=None):
    """Pure computation: given current sheet rows (row 3+ as lists, padded to 11 cols),
    apply Schedule differences for one driver surgically. Returns (final_rows, report).
    Raises ValueError with a user-facing message on any refusal. Never touches the sheet."""
    capacity = config["capacity"]

    trip_re = re.compile(rf"^{re.escape(driver_name)}(\d+)$")
    trip_rows = {}
    for idx, row in enumerate(rows):
        m = trip_re.match((row[9] or "").strip()) if len(row) > 9 else None
        if m:
            trip_rows.setdefault(int(m.group(1)), []).append(idx)
    if not trip_rows:
        raise ValueError(
            f"No existing route rows found for {driver_name} — run a full optimization for this driver first."
        )

    my_assignments = [a for a in assignments if a["driver"] == driver_name
                      and not a["is_staff_dog"] and not a.get("is_ride_along")]
    # FRNT: staff/XX riding dogs with FRNT names hold the front seat for their span
    front_riding_a = [a for a in assignments
                      if a["driver"] == driver_name
                      and (a["is_staff_dog"] or a.get("is_ride_along"))
                      and is_front_dog(a.get("dog_name"))]
    sched_by_cid = {}
    for a in my_assignments:
        sched_by_cid.setdefault(a["customer_id"], []).append(a)

    def _srg_td(c):
        al = sched_by_cid.get(c)
        return al[0].get("temp_dir") if al else None

    def _srg_mid(c, role):
        """Matrix id for cid c in the given role ('pickup'/'dropoff') under a
        one-direction temp address; original cid otherwise."""
        td = _srg_td(c)
        if td and td.get("mid") and td["mode"] == role:
            return td["mid"]
        return c

    def _srg_view(cids_roles):
        rd = {}
        for c, role in cids_roles:
            m = _srg_mid(c, role)
            if m != c:
                rd[c] = m
        return _TempMatrixView(matrix, rd) if rd else matrix

    def _srg_decorate(row, c, role):
        """Temp address + label, and/or temp NAME, when they apply to this role."""
        al = sched_by_cid.get(c)
        tn = al[0].get("temp_name_dir") if al else None
        if tn and tn["mode"] == role:
            _cur = row[2]
            _b = strip_display_prefixes(_cur)
            if _b and _cur.endswith(_b):
                row[2] = _cur[: len(_cur) - len(_b)] + tn["name"]
            else:
                row[2] = tn["name"]
        td = _srg_td(c)
        if td and td["mode"] == role:
            row[3] = td["addr"]
            row[2] = td["label"] + " " + row[2]
        return row

    if target_cid is not None and target_cid not in sched_by_cid:
        _staff_hit = [a for a in assignments
                      if a["driver"] == driver_name and a["is_staff_dog"]
                      and a["customer_id"] == target_cid]
        if _staff_hit:
            raise ValueError(
                f"{_staff_hit[0]['dog_name'] or target_cid} is classified as a STAFF dog "
                f"(blank email in the Schedule) — staff dogs ride along but are never given "
                f"route stops. If this is a customer dog, fill in the email in the Schedule, "
                f"hit Refresh Data, then optimize this driver."
            )
        _ra_hit = [a for a in assignments
                   if a["driver"] == driver_name and a.get("is_ride_along")
                   and a["customer_id"] == target_cid]
        _in_sheet = any((r[10] or "").strip() == target_cid for r in rows)
        if _ra_hit and not _in_sheet:
            raise ValueError(
                f"{_ra_hit[0]['dog_name'] or target_cid} has an XX code "
                f"({_ra_hit[0]['raw']}) — ride-along dogs get no route stops. "
                f"They're counted for capacity and will appear on the checklist "
                f"the next time this date's routes are written."
            )

    # ── Group→trip mapping derived from the SHEET itself (the sheet is the structure
    # of record; Staff/Schedule math is not consulted for trip structure) ──
    first_seen, last_seen = {}, {}
    for t in sorted(trip_rows):
        for i in trip_rows[t]:
            c = (rows[i][10] or "").strip()
            if c and not ANCHOR_ID_RE.match(c):
                first_seen.setdefault(c, t)
                last_seen[c] = t
    from collections import Counter as _Counter
    _pv, _dv = {}, {}
    for c, t in first_seen.items():
        if c == target_cid:
            continue  # a dog being moved must not vote with its old position
        al = sched_by_cid.get(c)
        # Ride-alongs (pinned display row) and no-pickup XX dogs have no real
        # pickup stop — their first sheet row is NOT a pickup-trip signal.
        if al and not al[0].get("is_ride_along") and not al[0].get("no_pickup") \
                and not al[0].get("is_potty"):
            _pv.setdefault(al[0]["pickup_group"], _Counter())[t] += 1
    for c, t in last_seen.items():
        if c == target_cid:
            continue
        al = sched_by_cid.get(c)
        # Ride-alongs and no-dropoff dogs (PXX, Potty) have no drop stop —
        # their last sheet row is NOT a drop-trip signal.
        if al and not al[0].get("is_ride_along") and not al[0].get("no_dropoff"):
            _dv.setdefault(al[0]["dropoff_group"], _Counter())[t] += 1
    trip_of_pickup = {g: v.most_common(1)[0][0] for g, v in _pv.items()}
    trip_of_dropoff = {g: v.most_common(1)[0][0] for g, v in _dv.items()}

    def _clamped_trip(mapping, g, fallback):
        """Nearest real trip for a group the driver doesn't normally run — deliberate
        assignments (e.g. a group 1 dog on a 10AM driver) are honored, never refused."""
        if g in mapping:
            return mapping[g]
        known = sorted(mapping)
        if not known:
            return fallback
        if g < known[0]:
            return mapping[known[0]]
        if g > known[-1]:
            return mapping[known[-1]]
        return mapping[max(k for k in known if k < g)]

    sheet_cids = set()
    for idxs in trip_rows.values():
        for i in idxs:
            cid = (rows[i][10] or "").strip()
            if cid and not ANCHOR_ID_RE.match(cid):
                sheet_cids.add(cid)

    new_cids = [c for c in sched_by_cid if c not in sheet_cids]
    removed_cids = [c for c in sheet_cids if c not in sched_by_cid]
    if target_cid is not None:
        new_cids = [c for c in new_cids if c == target_cid]
        removed_cids = [c for c in removed_cids if c == target_cid]
        # Group change: dog is in the sheet AND on the schedule, but under a
        # different assignment — remove old stops, re-insert under the new code.
        if (not new_cids and not removed_cids
                and target_cid in sched_by_cid and target_cid in sheet_cids):
            _sched_raw = (sched_by_cid[target_cid][0]["raw"] or "").strip()
            _sheet_raws = {(rows[i][0] or "").strip()
                           for t in trip_rows.values() for i in t
                           if (rows[i][10] or "").strip() == target_cid}
            if _sched_raw and _sched_raw not in _sheet_raws:
                removed_cids = [target_cid]
                new_cids = [target_cid]
    if not new_cids and not removed_cids:
        return None, []

    if len(new_cids) > 1:
        raise ValueError(
            "Multiple new dogs in one surgical pass isn't supported — apply changes "
            "one at a time (the checkbox list already does this automatically)."
        )

    for c in new_cids:
        if len(sched_by_cid[c]) > 1:
            nm = sched_by_cid[c][0]["dog_name"] or c
            raise ValueError(
                f"{nm} has a split ('!') assignment — surgical add can't handle split trips. "
                f"Run a full re-optimization for {driver_name}."
            )

    report = []
    touched_trips = set()
    removed_set = set(removed_cids)
    deleted = set()

    if removed_cids:
        removed_names = []
        for t, idxs in list(trip_rows.items()):
            keep = []
            for i in idxs:
                if (rows[i][10] or "").strip() in removed_set:
                    nm = (rows[i][2] or "").strip() or (rows[i][10] or "").strip()
                    if nm not in removed_names:
                        removed_names.append(nm)
                    deleted.add(i)
                    touched_trips.add(t)
                else:
                    keep.append(i)
            trip_rows[t] = keep
        report.append("Removed " + ", ".join(removed_names) + " — everyone else stays in the same order.")

    def dist(a, b):
        try:
            v = matrix[a][b]
            return float(v)
        except Exception:
            return 9999.0

    def row_delta(row, trip):
        cid = (row[10] or "").strip()
        if not cid or ANCHOR_ID_RE.match(cid):
            return 0
        alist = sched_by_cid.get(cid)
        if not alist:
            return 0
        a = alist[0]
        if trip_of_pickup.get(a["pickup_group"]) == trip:
            return a["dog_count"]
        if trip_of_dropoff.get(a["dropoff_group"]) == trip:
            return -a["dog_count"]
        return 0

    def staff_load_at(trip):
        load = 0
        for a in assignments:
            if a["driver"] != driver_name or not (a["is_staff_dog"] or a.get("is_ride_along")):
                continue
            tp = trip_of_pickup.get(a["pickup_group"])
            td = trip_of_dropoff.get(a["dropoff_group"])
            if tp is None or td is None or tp <= trip <= td:
                load += a["dog_count"]  # unknown span counts everywhere (safe side)
        return load

    def entering_load(trip):
        load = staff_load_at(trip)
        for a in my_assignments:
            tp = trip_of_pickup.get(a["pickup_group"])
            td = trip_of_dropoff.get(a["dropoff_group"])
            if tp is not None and td is not None and tp < trip <= td:
                load += a["dog_count"]
        return load

    def trip_loads(trip):
        start = entering_load(trip)
        loads, cur = [], start
        for i in trip_rows.get(trip, []):
            cur += row_delta(rows[i], trip)
            loads.append(cur)
        return start, loads

    def _front_delta(row, trip):
        # +1 / -1 when a FRNT dog is picked up / dropped at this row (name in col C)
        if not is_front_dog(row[2]):
            return 0
        d = row_delta(row, trip)
        return 1 if d > 0 else (-1 if d < 0 else 0)

    def entering_front(trip):
        f = sum(1 for a in front_riding_a
                if trip_of_pickup.get(a["pickup_group"]) is not None
                and trip_of_dropoff.get(a["dropoff_group"]) is not None
                and trip_of_pickup[a["pickup_group"]] <= trip <= trip_of_dropoff[a["dropoff_group"]])
        for a in my_assignments:
            tp = trip_of_pickup.get(a["pickup_group"])
            td = trip_of_dropoff.get(a["dropoff_group"])
            if (tp is not None and td is not None and tp < trip <= td
                    and is_front_dog(a.get("dog_name"))):
                f += 1
        return f

    def front_loads(trip):
        start = entering_front(trip)
        floads, cur = [], start
        for i in trip_rows.get(trip, []):
            cur += _front_delta(rows[i], trip)
            floads.append(cur)
        return start, floads

    inserts = {}  # orig_index -> list of new rows placed AFTER that index

    def make_row(a, trip):
        extra = schedule_lookup.get(a["customer_id"], {})
        cnt = a["dog_count"]
        prefix = "2\u20e3 " if cnt == 2 else ("3\u20e3 " if cnt == 3 else "")
        return [
            a["raw"], "", prefix + (a["dog_name"] or a["customer_id"]), a["address"],
            extra.get("phone", ""), extra.get("customer_name", ""),
            extra.get("instructions", ""), extra.get("dog_breed", ""),
            extra.get("house_description", ""), f"{driver_name}{trip}", a["customer_id"],
        ]

    def insert(trip, new_row, cnt, is_pickup, label):
        idxs = trip_rows.get(trip)
        if not idxs or len(idxs) < 2:
            raise ValueError(
                f"Trip {driver_name}{trip} not found (or too short) in the sheet — run a full re-optimization."
            )
        start, loads = trip_loads(trip)
        seq_ids = [(rows[i][10] or "").strip() for i in idxs]
        new_id = _srg_mid(new_row[10], "pickup" if is_pickup else "dropoff")

        # FRNT front-seat check: only one front seat. For a FRNT pickup, the
        # slot is valid only if no FRNT dog is (or will be) on board from that
        # point on; for a FRNT dropoff, it must come before any FRNT pickup.
        new_is_front = is_front_dog(new_row[2])
        fstart, floads = front_loads(trip) if new_is_front else (0, [])

        def _front_ok(k):
            if not new_is_front:
                return True
            if is_pickup:
                tail = floads[k:] if k < len(floads) else [floads[-1] if floads else fstart]
                return max(tail) + 1 <= 1
            pre = [fstart] + floads[: k + 1]
            post = [f - 1 for f in floads[k:]] if k < len(floads) else []
            return max(pre + post) <= 1 if (pre + post) else True

        best, best_any, best_front = None, None, None
        for k in range(len(idxs) - 1):
            a_id, b_id = seq_ids[k], seq_ids[k + 1]
            if not a_id or not b_id:
                continue
            cost = dist(a_id, new_id) + dist(new_id, b_id) - dist(a_id, b_id)
            if cost >= 9000:
                continue
            if best_any is None or cost < best_any[1]:
                best_any = (k, cost)
            if is_pickup:
                fits = max(loads[k:]) + cnt <= capacity
            else:
                fits = max([start] + loads[: k + 1]) <= capacity
            f_ok = _front_ok(k)
            if fits and f_ok and (best is None or cost < best[1]):
                best = (k, cost)
            if f_ok and (best_front is None or cost < best_front[1]):
                best_front = (k, cost)
        over = False
        front_conflict = False
        if best is None and best_front is not None:
            best = best_front  # keeps the front seat rule, allows over-capacity
            over = True
        if best is None:
            if best_any is None:
                raise ValueError(
                    f"No usable position for {label} in {driver_name}{trip} — missing "
                    f"distances in the matrix. Run a full re-optimization."
                )
            best = best_any  # capacity/front are best-effort, never a refusal
            over = True
            front_conflict = new_is_front
        if front_conflict:
            report.append(
                f"\u26a0\ufe0f FRONT SEAT: couldn't place {label} in {driver_name}{trip} "
                f"without two FRNT dogs on board at once — check this trip by hand."
            )
        k, cost = best
        inserts.setdefault(idxs[k], []).append(new_row)
        touched_trips.add(trip)
        prev_name = (rows[idxs[k]][2] or "").strip() or "the start of the trip"
        return prev_name, cost, over

    def _resolve_dropoff_trip(td, new_a):
        """Fully re-solve the drop-off trip (it hasn't started yet). Existing rows for
        that trip are reordered per the solver; the new dog's row is added."""
        idxs = trip_rows.get(td)
        if not idxs or len(idxs) < 2:
            raise ValueError(f"Trip {driver_name}{td} not found in the sheet — run a full re-optimization.")
        anchor_first, anchor_last = rows[idxs[0]], rows[idxs[-1]]
        # sheet-derived trip span per dog: first appearance = pickup trip, last = dropoff trip
        cid_trips = {}
        for t, ii in trip_rows.items():
            for i in ii:
                c = (rows[i][10] or "").strip()
                if c and not ANCHOR_ID_RE.match(c):
                    cid_trips.setdefault(c, set()).add(t)
        row_by_cid = {}
        for i in idxs[1:-1]:
            c = (rows[i][10] or "").strip()
            if c and not ANCHOR_ID_RE.match(c):
                row_by_cid[c] = rows[i]
        def cnt_of(c):
            al = sched_by_cid.get(c)
            if al:
                return al[0]["dog_count"]
            nm = (row_by_cid.get(c, ["", "", ""])[2] or "")
            if nm.startswith("2\u20e3"):
                return 2
            if nm.startswith("3\u20e3"):
                return 3
            return 1
        drops, picks = [], []
        for c in row_by_cid:
            span = cid_trips.get(c, {td})
            if min(span) == td and max(span) != td:
                picks.append((c, cnt_of(c)))
            else:
                drops.append((c, cnt_of(c)))
        drops.append((new_a["customer_id"], new_a["dog_count"]))
        load = staff_load_at(td) + new_a["dog_count"]
        for c, span in cid_trips.items():
            if min(span) < td <= max(span):
                load += cnt_of(c)

        # ── FRNT front-seat info for this trip's re-solve ──
        def _front_c(c):
            al = sched_by_cid.get(c)
            if al and is_front_dog(al[0].get("dog_name")):
                return True
            return is_front_dog((row_by_cid.get(c, ["", "", ""])[2] or ""))
        front_drop_ids = {c for c, _ in drops if _front_c(c)}
        front_pick_ids = {c for c, _ in picks if _front_c(c)}
        front_through = sum(1 for c, span in cid_trips.items()
                            if c not in row_by_cid and min(span) < td <= max(span)
                            and _front_c(c))
        front_ride_cnt = sum(1 for a in front_riding_a
                             if trip_of_pickup.get(a["pickup_group"]) is not None
                             and trip_of_dropoff.get(a["dropoff_group"]) is not None
                             and trip_of_pickup[a["pickup_group"]] <= td <= trip_of_dropoff[a["dropoff_group"]])
        front_initial = len(front_drop_ids) + front_through + front_ride_cnt
        front_end = len(front_pick_ids) + front_through + front_ride_cnt
        _front_kw = {}
        if front_initial > 1 or front_end > 1:
            report.append(
                f"\u26a0\ufe0f FRONT SEAT: more than one FRNT dog must be on board at once "
                f"in {driver_name}{td} — fix the schedule; the route was still built."
            )
        elif front_initial or front_pick_ids:
            _front_kw = dict(front_drop_ids=front_drop_ids,
                             front_pick_ids=front_pick_ids,
                             front_initial=front_initial)
        is_final = (td == max(trip_rows))
        def row_for(c):
            if c == new_a["customer_id"]:
                r = make_row(new_a, td)
                # this row is the dog's DROP OFF — give it the drop symbol
                if not r[2].startswith("\u25fc"):
                    r[2] = "\u25fc" + r[2]
                return _srg_decorate(r, c, "dropoff")
            return row_by_cid[c]
        _lm = _srg_view([(c, "dropoff") for c, _ in drops] + [(c, "pickup") for c, _ in picks])
        if is_final and not picks:
            res = solve_simple_trip(_lm, [c for c, _ in drops],
                                    config["field_id"], config["parking_id"])
            if res is None:
                raise ValueError(f"Couldn't re-solve {driver_name}{td} — run a full re-optimization.")
            route_ids, _tot = res
            ordered = [c for c in route_ids if c in row_by_cid or c == new_a["customer_id"]]
        else:
            res = None
            for _cap in (max(capacity, load), max(capacity + 4, load), load + 99):
                res = solve_interleaved_trip(_lm, drops, picks, config["field_id"],
                                             config["field_id"], _cap, load, **_front_kw)
                if res is not None:
                    break
            if res is None and _front_kw:
                # Never let the front-seat rule kill a route: drop it, note it
                for _cap in (max(capacity, load), max(capacity + 4, load), load + 99):
                    res = solve_interleaved_trip(_lm, drops, picks, config["field_id"],
                                                 config["field_id"], _cap, load)
                    if res is not None:
                        report.append(
                            f"\u26a0\ufe0f FRONT SEAT: couldn't order {driver_name}{td} to keep "
                            f"only one FRNT dog up front — check this trip by hand."
                        )
                        break
            if res is None:
                raise ValueError(
                    f"Couldn't re-solve {driver_name}{td} — run a full re-optimization."
                )
            route, _tot = res
            ordered = [loc for loc, _l, act in route if act in ("DROP OFF", "PICK UP")]
        # replace the block: keep first anchor row in place, rebuild the rest after it
        for i in idxs[1:]:
            deleted.add(i)
        inserts.setdefault(idxs[0], [])
        inserts[idxs[0]] = [row_for(c) for c in ordered] + [anchor_last] + inserts[idxs[0]]
        touched_trips.add(td)

    for cid in new_cids:
        a = sched_by_cid[cid][0]
        pu, do = a["pickup_group"], a["dropoff_group"]
        tp = _clamped_trip(trip_of_pickup, pu, min(trip_rows))
        td = _clamped_trip(trip_of_dropoff, do, max(trip_rows))
        if td <= tp:
            td = min(tp + 1, max(trip_rows))
        if cid not in matrix:
            raise ValueError(
                f"{a['dog_name'] or cid} isn't in the distance matrix yet — wait for the "
                f"matrix update (or run it manually), then try again."
            )
        _prow = _srg_decorate(make_row(a, tp), cid, "pickup")
        if bday_syms:
            _s = bday_prefix(
                bday_syms, schedule_lookup.get(cid, {}).get("customer_name", ""), cid)
            if _s:
                _prow[2] = _s + _prow[2]
        prev_name, cost, over = insert(tp, _prow, a["dog_count"], True,
                                       a["dog_name"] or cid)
        if not a.get("no_dropoff"):
            _resolve_dropoff_trip(td, a)
        _note = " ⚠️ over capacity — best available spot used." if over else ""
        if a.get("no_dropoff"):
            report.append(
                f"{a['dog_name'] or cid}: picked up right after {prev_name} in "
                f"{driver_name}{tp} (+{cost:.1f} min) — PICKUP ONLY (code ends in "
                f"letters), no drop-off created.{_note}"
            )
        else:
            report.append(
                f"{a['dog_name'] or cid}: picked up right after {prev_name} in {driver_name}{tp} "
                f"(+{cost:.1f} min) — no other pickups moved. {driver_name}{td} drop-offs "
                f"re-optimized to fit the new drop.{_note}"
            )

    # ── assemble final rows ──
    final_rows = []
    for idx, row in enumerate(rows):
        if idx not in deleted:
            final_rows.append(row)
        for nr in inserts.get(idx, []):
            final_rows.append(nr)

    # ── recompute Min-to-Next for touched trips ──
    for t in touched_trips:
        label = f"{driver_name}{t}"
        t_idx = [i for i, r in enumerate(final_rows) if (r[9] or "").strip() == label]
        for pos, i in enumerate(t_idx):
            if pos == len(t_idx) - 1:
                final_rows[i][1] = ""
                continue
            a_id = (final_rows[i][10] or "").strip()
            b_id = (final_rows[t_idx[pos + 1]][10] or "").strip()
            d = dist(a_id, b_id) if a_id and b_id else 9999.0
            final_rows[i][1] = round(d, 1) if d < 9000 else ""

    return final_rows, report


def surgical_apply(client, sheet_name, matrix, driver_name, config, assignments,
                   schedule_lookup, selected_date, target_cid=None):
    """Sheet wrapper around _surgical_compute. All validation happens BEFORE the tab
    is rewritten, so refusals never destroy existing routes."""
    if not config.get("field_id"):
        raise ValueError(
            f"{driver_name} has no field ID in the Staff tab — their route has no "
            f"anchors, so surgical changes can't work. Fill in their Staff row, "
            f"then run a full optimization for them."
        )
    sheet = _open_output_sheet(client, sheet_name)
    try:
        ws = sheet.worksheet(_routes_tab_name())
    except gspread.exceptions.WorksheetNotFound:
        raise ValueError("No Routes tab found — run a full optimization first.")
    data = ws.get_all_values()
    if not data or not data[0] or (data[0][0] or "").strip() != selected_date:
        raise ValueError("The Routes tab is for a different date — run a full optimization first.")
    rows = [_swap_bk(list(r) + [""] * (11 - len(r))) for r in data[2:]]

    try:
        _bd_syms = load_bday_syms(client, sheet_name,
                                  parse_route_date(selected_date))
    except Exception:
        _bd_syms = {}
    final_rows, report = _surgical_compute(
        rows, matrix, driver_name, config, assignments, schedule_lookup,
        target_cid=target_cid, bday_syms=_bd_syms
    )
    if final_rows is None:
        return []

    header = ["Assignment", "Stop", "Dog Name", "Address", "Phone",
              "Customer Name", "Instructions", "Dog Breed", "House Description",
              "Driver Trip", "Customer ID"]
    checklist_rows = build_driver_checklist(
        rows_to_checklist_results(final_rows),
        _checklist_injects(assignments),
    )
    _seq = {}
    for _r in final_rows:
        _t = (_r[9] or "").strip()
        _seq[_t] = _seq.get(_t, 0) + 1
        _r[1] = _seq[_t]

    max_rows = max(len(final_rows), len(checklist_rows)) + 2
    ws.clear()
    ws.resize(rows=max_rows, cols=15)
    ws.update(range_name="A1", values=[[selected_date]])
    ws.update(range_name="A2", values=[_swap_bk(header)])
    if final_rows:
        ws.update(range_name="A3", values=[_swap_bk(r) for r in final_rows])
    ws.update(range_name="M1", values=[[selected_date]])
    ws.update(range_name="M2", values=[["Dog", "Trip", "Driver"]])
    if checklist_rows:
        ws.update(range_name="M3", values=checklist_rows)
    return report


def _checklist_groups(code_part):
    """Groups a dog appears in on the CHECKLIST, from one code segment.
    XX rule (Elizabeth, Sep 2026): span = (digit before XX, else group 1)
    through (digit after XX, else group 3) — same as the capacity span.
      1XX -> 1,2,3   1XX1 -> 1   XX1 -> 1   XX2 -> 1,2   2XX2 -> 2   1XX23 -> 1,2,3
    Non-XX codes keep the classic first-digit..last-digit span."""
    import re as _re
    if "potty" in code_part.lower():
        return range(0)   # potty visits are never IN a group
    m = _re.search(r"(\d?)\s*[Xx]{2}\s*(\d*)", code_part)
    if m:
        start = int(m.group(1)) if m.group(1) else 1
        end = int(m.group(2)[-1]) if m.group(2) else 3
        return range(start, end + 1)
    digits = _re.findall(r"\d", code_part)
    if not digits:
        return range(0)
    return range(int(digits[0]), int(digits[-1]) + 1)


def _checklist_injects(assignments):
    """Dogs that get NO route rows but still belong on the checklist:
    XX ride-alongs AND staff dogs (blank email col E). Both ride in the van and
    take capacity, so the driver still needs to see them. Potty visits never
    board the van and are never on the checklist."""
    return [a for a in assignments
            if (a.get("is_ride_along") or a.get("is_staff_dog"))
            and not a.get("is_potty")]


def build_driver_checklist(results, ride_alongs=None):
    """Build a flat checklist of all dogs organized by driver and group.
    ride_alongs: dogs with no route rows — XX ride-alongs and staff dogs — that
    ride in the van, so they're injected here for every group in their span."""
    # Collect all dogs by driver and the groups they participate in
    # Use the results to figure out which drivers and dogs exist
    dog_groups = {}  # (driver, customer_id, dog_name) → set of groups
    
    for r in results:
        driver = r.get("Driver", "")
        cid = r.get("Customer ID", "")
        action = r.get("Action", "")
        raw_name = r.get("Dog Name", "")
        
        if not cid or not driver or action not in ("PICK UP", "DROP OFF"):
            continue
        
        # Strip symbols from dog name to get clean name
        clean_name = strip_birthday_symbols(raw_name).replace("◼", "").replace("2️⃣", "").replace("3️⃣", "").replace("🛏️", "").strip()
        clean_name = clean_name.split("| RIDE-ALONG")[0].strip()
        # Remove "X & Y" prefix
        import re as _re
        clean_name = _re.sub(r'^\d+\s*&\s*\d+\s*', '', clean_name).strip()
        
        key = (driver, cid, clean_name)
        if key not in dog_groups:
            dog_groups[key] = set()
        
        # Derive groups from the Assignment string (e.g. "Ali:2&3" -> groups 2,3).
        # Never use Leg numbers: legs do not equal groups for 10AM drivers.
        raw = r.get("Assignment", "")
        if ":" in raw:
            code = raw.split(":")[1]
            parts = code.split("!") if "!" in code else [code]
            for part in parts:
                for g in _checklist_groups(part):
                    dog_groups[key].add(g)
    
    # If dog_groups is empty, try building from assignments in results
    if not dog_groups:
        # Fallback: use Assignment column to determine groups
        for r in results:
            driver = r.get("Driver", "")
            cid = r.get("Customer ID", "")
            raw = r.get("Assignment", "")
            action = r.get("Action", "")
            raw_name = r.get("Dog Name", "")
            
            if not cid or not driver or action not in ("PICK UP",):
                continue
            
            clean_name = strip_birthday_symbols(raw_name).replace("2️⃣", "").replace("3️⃣", "").strip()
            clean_name = _re.sub(r'^\d+\s*&\s*\d+\s*', '', clean_name).strip()
            
            key = (driver, cid, clean_name)
            if key not in dog_groups:
                dog_groups[key] = set()
            
            if ":" in raw:
                code = raw.split(":")[1]
                for part in (code.split("!") if "!" in code else [code]):
                    for g in _checklist_groups(part):
                        dog_groups[key].add(g)

    # Inject ride-along (XX) dogs — they have no route rows to derive from
    if ride_alongs:
        _present = {(drv, c) for (drv, c, _n) in dog_groups}
        for a in ride_alongs:
            drv, c = a["driver"], a["customer_id"]
            if not drv or not c or (drv, c) in _present:
                continue  # skip if already listed via leftover route rows
            nm = (a.get("dog_name") or c).strip()
            grps = set(range(a["pickup_group"], a["dropoff_group"] + 1))
            dog_groups.setdefault((drv, c, nm), set()).update(grps)

    # Build checklist rows
    group_emoji = {1: "✅ ", 2: "💛 ", 3: "🔴 "}
    checklist = []
    
    for (driver, cid, dog_name), groups_set in sorted(dog_groups.items()):
        for g in sorted(groups_set):
            emoji = group_emoji.get(g, "")
            checklist.append([
                f"{emoji}{dog_name}",
                f"{driver}{g}",
                driver,
            ])
    
    # Sort by driver, then group
    def _ck_key(x):
        # driver (case-insensitive) -> trip number -> dog name (ignoring emojis)
        _m = re.search(r"(\d+)$", x[1] or "")
        _trip = int(_m.group(1)) if _m else 0
        _nm = re.sub(r"[^A-Za-z0-9 ]", "", x[0] or "").strip().lower()
        return (x[2].strip().lower(), _trip, _nm)
    checklist.sort(key=_ck_key)
    
    return checklist


# =============================================================================
# SNAPSHOT & CHANGE DETECTION
# =============================================================================

def save_snapshot(client, sheet_name, assignments, snapshot_date=""):
    """Save current assignments for change detection. The date this snapshot
    describes is stored in E1 so a Thursday snapshot never vouches for Friday."""
    sheet = client.open(sheet_name)
    try:
        existing = sheet.worksheet(SNAPSHOT_TAB_NAME)
        sheet.del_worksheet(existing)
    except gspread.exceptions.WorksheetNotFound:
        pass

    rows = [["Driver", "Customer ID", "Assignment", "Dog Count", snapshot_date]]
    for a in assignments:
        if a.get("is_staff_dog") or a.get("is_ride_along"):
            continue
        rows.append([a["driver"], a["customer_id"], a["raw"], a["dog_count"], ""])

    ws = sheet.add_worksheet(title=SNAPSHOT_TAB_NAME, rows=len(rows), cols=5)
    ws.update(range_name="A1", values=rows)


def update_snapshot_for_driver(client, sheet_name, assignments, driver_name):
    """Refresh the snapshot for ONE driver (after a surgical update) so change
    detection stops flagging changes that were already handled surgically,
    while other drivers' pending changes stay visible."""
    sheet = client.open(sheet_name)
    try:
        ws = sheet.worksheet(SNAPSHOT_TAB_NAME)
        data = ws.get_all_values()
    except gspread.exceptions.WorksheetNotFound:
        save_snapshot(client, sheet_name, assignments)
        return
    _snap_date = (data[0][4].strip() if data and data[0] and len(data[0]) > 4 else "")
    rows = [["Driver", "Customer ID", "Assignment", "Dog Count", _snap_date]]
    for row in data[1:]:
        if row and row[0].strip() and row[0].strip() != driver_name:
            rows.append(list(row)[:4] + [""] * max(0, 4 - len(row)))
    for a in assignments:
        if (a["driver"] == driver_name and not a.get("is_staff_dog")
                and not a.get("is_ride_along")):
            rows.append([a["driver"], a["customer_id"], a["raw"], a["dog_count"], ""])
    sheet.del_worksheet(ws)
    ws = sheet.add_worksheet(title=SNAPSHOT_TAB_NAME, rows=len(rows), cols=5)
    ws.update(range_name="A1", values=rows)


def update_snapshot_for_dog(client, sheet_name, assignments, driver_name, cid):
    """Refresh the snapshot for ONE dog after a targeted surgical change, so only that
    change clears from the banner and the driver's other pending changes stay visible."""
    sheet = client.open(sheet_name)
    try:
        ws = sheet.worksheet(SNAPSHOT_TAB_NAME)
        data = ws.get_all_values()
    except gspread.exceptions.WorksheetNotFound:
        save_snapshot(client, sheet_name, assignments)
        return
    _snap_date = (data[0][4].strip() if data and data[0] and len(data[0]) > 4 else "")
    rows = [["Driver", "Customer ID", "Assignment", "Dog Count", _snap_date]]
    for row in data[1:]:
        if not row or not row[0].strip():
            continue
        if row[0].strip() == driver_name and len(row) > 1 and row[1].strip() == cid:
            continue  # drop the old snapshot line for this dog
        rows.append(list(row)[:4] + [""] * max(0, 4 - len(row)))
    for a in assignments:
        if (a["driver"] == driver_name and a["customer_id"] == cid
                and not a.get("is_staff_dog") and not a.get("is_ride_along")):
            rows.append([a["driver"], a["customer_id"], a["raw"], a["dog_count"], ""])
    sheet.del_worksheet(ws)
    ws = sheet.add_worksheet(title=SNAPSHOT_TAB_NAME, rows=len(rows), cols=5)
    ws.update(range_name="A1", values=rows)


def load_snapshot(client, sheet_name):
    """Load last-optimized snapshot. Returns (dict, snapshot_date):
    driver -> set of (customer_id, assignment), and the date it was taken for."""
    try:
        sheet = client.open(sheet_name)
        ws = sheet.worksheet(SNAPSHOT_TAB_NAME)
        data = ws.get_all_values()
    except Exception:
        return None, ""

    snap_date = (data[0][4].strip() if data and data[0] and len(data[0]) > 4 else "")
    snapshot = {}
    for row in data[1:]:
        if len(row) < 3:
            continue
        driver = row[0].strip()
        cid = row[1].strip()
        assignment = row[2].strip()
        if driver not in snapshot:
            snapshot[driver] = set()
        snapshot[driver].add((cid, assignment))
    return snapshot, snap_date


def detect_changes(assignments, snapshot):
    """Compare current assignments against snapshot. Returns dict of changes per driver."""
    if snapshot is None:
        return None

    current = {}
    for a in assignments:
        if a.get("is_staff_dog") or a.get("is_ride_along"):
            continue  # staff / XX ride-along dogs are never routed — not a routable change
        driver = a["driver"]
        if driver not in current:
            current[driver] = set()
        current[driver].add((a["customer_id"], a["raw"]))

    changes = {}
    all_drivers = set(list(current.keys()) + list(snapshot.keys()))
    for driver in all_drivers:
        cur = current.get(driver, set())
        prev = snapshot.get(driver, set())
        if cur != prev:
            added = cur - prev
            removed = prev - cur
            changes[driver] = {"added": added, "removed": removed}

    return changes


_ORS_QUOTA_HIT = {"v": False}
_ORS_KEY_STATE = {"switched": False}  # True once we've failed over to ors_api_key_2


def _ors_matrix_call(url, headers, payload, log):
    """POST to ORS matrix API with one retry on rate-limit (429).
    On a 403 (daily quota dead), fails over ONCE to ors_api_key_2 if set."""
    import time as _t
    import requests as _rq
    waits = {1: 5, 2: 20, 3: 45}
    for attempt in (1, 2, 3, 4):
        try:
            if _ORS_KEY_STATE["switched"]:
                headers = dict(headers, Authorization=st.secrets.get("ors_api_key_2", ""))
            resp = _rq.post(url, headers=headers, json=payload, timeout=30)
            if resp.status_code == 403:
                _backup = st.secrets.get("ors_api_key_2", "")
                if _backup and not _ORS_KEY_STATE["switched"] and _backup != headers.get("Authorization"):
                    _ORS_KEY_STATE["switched"] = True
                    log("    ORS primary key quota exhausted (403) — switching to backup key (ors_api_key_2)...")
                    continue
                _ORS_QUOTA_HIT["v"] = True
                _rem = resp.headers.get("x-ratelimit-remaining", "?")
                _rst = resp.headers.get("x-ratelimit-reset", "?")
                log(f"    ORS DAILY quota exhausted (403) — remaining: {_rem}, resets: {_rst}. "
                    f"Aborting remaining ORS work for this run.")
                return resp
            if resp.status_code == 429 and attempt < 4:
                _rem = resp.headers.get("x-ratelimit-remaining", "?")
                log(f"    ORS rate-limited (429, remaining: {_rem}) — backing off {waits[attempt]}s (retry {attempt}/3)...")
                _t.sleep(waits[attempt])
                continue
            return resp
        except Exception as e:
            if attempt < 4:
                log(f"    ORS request error ({e}) — retrying in {waits[attempt]}s...")
                _t.sleep(waits[attempt])
                continue
            raise
    return resp


def purge_dogs_from_matrix(client, purge_ids):
    """Remove the given dog IDs (row + column) from matrix.csv in Drive.
    Used to clean up failed adds so those dogs become re-addable."""
    import io as _io
    import csv as _csv
    from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
    from googleapiclient.discovery import build
    from google.oauth2.service_account import Credentials as Creds

    creds = Creds.from_service_account_info(
        st.secrets["gcp_service_account"], scopes=SCOPES
    )
    drive = build("drive", "v3", credentials=creds)
    matrix_file_name = st.secrets.get("matrix_file_name", "matrix.csv")
    file_list = drive.files().list(
        q=f"name='{matrix_file_name}' and trashed=false",
        fields="files(id)"
    ).execute().get("files", [])
    if len(file_list) != 1:
        st.error(f"Expected exactly one '{matrix_file_name}' in Drive, found {len(file_list)} — not purging.")
        return False
    file_id = file_list[0]["id"]

    request = drive.files().get_media(fileId=file_id)
    content = _io.BytesIO()
    dl = MediaIoBaseDownload(content, request)
    done = False
    while not done:
        _, done = dl.next_chunk()
    content.seek(0)
    rows = list(_csv.reader(_io.StringIO(content.read().decode("utf-8-sig"))))
    hdr = rows[0]
    purge = set(purge_ids)
    drop_cols = {i for i, h in enumerate(hdr) if i > 0 and h.strip() in purge}
    new_rows = [[c for i, c in enumerate(r) if i not in drop_cols]
                for r in rows if r and r[0].strip() not in purge]
    if not all(len(r) == len(new_rows[0]) for r in new_rows):
        st.error("Purge would produce a ragged matrix — aborted, nothing written.")
        return False

    out = _io.StringIO()
    _csv.writer(out).writerows(new_rows)
    media = MediaIoBaseUpload(
        _io.BytesIO(out.getvalue().encode("utf-8")), mimetype="text/csv", resumable=True
    )
    drive.files().update(fileId=file_id, media_body=media).execute()
    return True


def auto_add_to_matrix(client, matrix, missing_dogs, schedule_data):
    # If temp addresses are active, `matrix` is a read-only _TempMatrixView —
    # unwrap to the real dict so the new dog's rows can be written.
    if isinstance(matrix, _TempMatrixView):
        matrix = matrix._m
    """Automatically add missing dogs to the matrix using ORS API."""
    import requests
    import time as _time

    ors_key = st.secrets.get("ors_api_key", "")
    if not ors_key:
        st.warning("No ors_api_key in secrets — cannot auto-add dogs.")
        return matrix

    # Get lat/lngs for existing matrix entries from Schedule
    existing_with_coords = {}
    for row in schedule_data[2:]:
        cid = row[6].strip() if len(row) > 6 else ""
        lat = row[8].strip() if len(row) > 8 else ""
        lng = row[9].strip() if len(row) > 9 else ""
        if cid in matrix:
            _ll = parse_lat_lng(lat, lng)
            if _ll:
                existing_with_coords[cid] = {"lat": _ll[0], "lng": _ll[1]}

    # Also load field/parking coordinates from Locations tab
    try:
        loc_sheet = client.open(SHEET_NAME)
        loc_ws = loc_sheet.worksheet("Locations")
        loc_data = loc_ws.get_all_values()
        for row in loc_data[1:]:
            if len(row) >= 3:
                loc_id = row[0].strip()
                lat = row[1].strip()
                lng = row[2].strip()
                if loc_id and lat and lng and loc_id in matrix:
                    _ll = parse_lat_lng(lat, lng)
                    if _ll:
                        existing_with_coords[loc_id] = {"lat": _ll[0], "lng": _ll[1]}
    except Exception:
        pass  # Locations tab doesn't exist yet — skip

    existing_ids = list(existing_with_coords.keys())
    existing_coords = [[existing_with_coords[eid]["lng"], existing_with_coords[eid]["lat"]]
                       for eid in existing_ids]

    if not existing_ids:
        st.warning("No existing dogs have coordinates — cannot compute distances.")
        return matrix

    # Download matrix CSV from Drive
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
    from google.oauth2.service_account import Credentials as Creds

    creds = Creds.from_service_account_info(
        st.secrets["gcp_service_account"], scopes=SCOPES
    )
    drive = build("drive", "v3", credentials=creds)

    matrix_file_name = st.secrets.get("matrix_file_name", "matrix.csv")
    file_list = drive.files().list(
        q=f"name='{matrix_file_name}' and trashed=false",
        fields="files(id)"
    ).execute().get("files", [])

    if len(file_list) > 1:
        st.error(
            f"🛑 {len(file_list)} files named '{matrix_file_name}' in Drive — NOT writing "
            f"the matrix to avoid updating the wrong file. Delete the duplicate(s) first."
        )
        return matrix
    if not file_list:
        st.warning("Could not find matrix file in Drive.")
        return matrix

    file_id = file_list[0]["id"]

    req = drive.files().get_media(fileId=file_id)
    content = io.BytesIO()
    dl = MediaIoBaseDownload(content, req)
    done = False
    while not done:
        _, done = dl.next_chunk()
    content.seek(0)
    matrix_text = content.read().decode("utf-8-sig")

    reader_obj = csv.reader(io.StringIO(matrix_text))
    all_rows = list(reader_obj)
    header = all_rows[0]
    data_rows = all_rows[1:]

    progress = st.progress(0, text="Starting matrix update...")
    total = len(missing_dogs)
    added_count = 0
    completed = 0

    _ORS_QUOTA_HIT["v"] = False  # fresh run, fresh verdict
    _ORS_KEY_STATE["switched"] = False
    for new_id, new_coords in missing_dogs.items():
        if _ORS_QUOTA_HIT["v"]:
            st.error(
                "🛑 Daily ORS quota exhausted — skipping the remaining dogs. Any dog that "
                "completed fully is kept; nothing partial is written. Try again after the "
                "quota window frees up (or let the scheduled runs handle it)."
            )
            break
        completed += 1
        progress.progress(completed / total, text=f"Adding {new_id} ({completed}/{total})...")

        new_loc = [new_coords["lng"], new_coords["lat"]]
        new_to_existing = {}
        existing_to_new = {}
        batch_size = 45

        # Only compute ORS distances to dogs within 10 miles (haversine pre-filter)
        import math
        def haversine_miles(lat1, lon1, lat2, lon2):
            R = 3959
            dlat = math.radians(lat2 - lat1)
            dlon = math.radians(lon2 - lon1)
            a = (math.sin(dlat/2)**2 +
                 math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
                 math.sin(dlon/2)**2)
            return R * 2 * math.asin(math.sqrt(a))

        nearby_ids = []
        nearby_coords = []
        for eid, ecoord in zip(existing_ids, existing_coords):
            # Always include fields (F) and parking (P), filter dogs by distance
            if eid.endswith("F") or eid.endswith("P"):
                nearby_ids.append(eid)
                nearby_coords.append(ecoord)
            else:
                dist = haversine_miles(new_coords["lat"], new_coords["lng"], ecoord[1], ecoord[0])
                if dist <= 7:
                    nearby_ids.append(eid)
                    nearby_coords.append(ecoord)

        progress.progress(completed / total,
            text=f"Adding {new_id} ({completed}/{total}) — {len(nearby_ids)} nearby locations...")

        for batch_start in range(0, len(nearby_ids), batch_size):
            if _ORS_QUOTA_HIT["v"]:
                break
            batch_ids = nearby_ids[batch_start:batch_start + batch_size]
            batch_coords = nearby_coords[batch_start:batch_start + batch_size]
            locations = [new_loc] + batch_coords
            destinations = list(range(1, len(batch_coords) + 1))

            # New → existing
            try:
                resp = _ors_matrix_call(
                    "https://api.heigit.org/openrouteservice/v2/matrix/driving-car",
                    {"Authorization": ors_key, "Content-Type": "application/json"},
                    {"locations": locations, "sources": [0],
                     "destinations": destinations, "metrics": ["duration"]},
                    st.write,
                )
                if resp.status_code == 200:
                    durations = resp.json().get("durations", [[]])[0]
                    for i, bid in enumerate(batch_ids):
                        if i < len(durations) and durations[i] is not None:
                            new_to_existing[bid] = round(durations[i] / 60, 1)
            except Exception:
                pass
            _time.sleep(2.0)

            # Existing → new
            try:
                resp = _ors_matrix_call(
                    "https://api.heigit.org/openrouteservice/v2/matrix/driving-car",
                    {"Authorization": ors_key, "Content-Type": "application/json"},
                    {"locations": locations, "sources": destinations,
                     "destinations": [0], "metrics": ["duration"]},
                    st.write,
                )
                if resp.status_code == 200:
                    dur_matrix = resp.json().get("durations", [])
                    for i, bid in enumerate(batch_ids):
                        if i < len(dur_matrix) and dur_matrix[i] and dur_matrix[i][0] is not None:
                            existing_to_new[bid] = round(dur_matrix[i][0] / 60, 1)
            except Exception:
                pass
            _time.sleep(2.0)

        _cov_out = len(new_to_existing)
        _cov_in = len(existing_to_new)
        if len(nearby_ids) and (_cov_out < len(nearby_ids) // 2 or _cov_in < len(nearby_ids) // 2):
            st.warning(
                f"⚠️ {new_id}: only computed {_cov_out}/{len(nearby_ids)} outbound and "
                f"{_cov_in}/{len(nearby_ids)} inbound distances — NOT added to the matrix. "
                f"It stays in the missing list; re-add after the ORS quota resets."
            )
            continue  # never write a mostly-9999 dog — leave it missing and re-addable
        st.write(f"{new_id}: computed {_cov_out}/{len(nearby_ids)} outbound, {_cov_in}/{len(nearby_ids)} inbound distances")

        # Update CSV: add column to header
        header.append(new_id)

        # Add distance to each existing row
        for row in data_rows:
            row_id = row[0].strip()
            row.append(str(existing_to_new.get(row_id, 9999)))

        # Create new row
        new_row = [new_id]
        for col_id in header[1:]:
            if col_id == new_id:
                new_row.append("0")
            else:
                new_row.append(str(new_to_existing.get(col_id, 9999)))
        data_rows.append(new_row)

        # Update in-memory matrix
        matrix[new_id] = {}
        for cid, dist in new_to_existing.items():
            matrix[new_id][cid] = dist
        for cid, dist in existing_to_new.items():
            if cid in matrix:
                matrix[cid][new_id] = dist

        # Add to existing lists for subsequent dogs
        existing_ids.append(new_id)
        existing_coords.append(new_loc)
        added_count += 1

    # Upload updated CSV to Drive
    progress.progress(1.0, text="Uploading updated matrix...")
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(header)
    for row in data_rows:
        writer.writerow(row)

    media = MediaIoBaseUpload(
        io.BytesIO(output.getvalue().encode("utf-8")),
        mimetype="text/csv",
        resumable=True
    )
    request = drive.files().update(fileId=file_id, media_body=media)
    response = None
    while response is None:
        _, response = request.next_chunk()

    if added_count == total:
        st.success(f"✅ Added {added_count} dog(s) to matrix automatically.")
    elif added_count > 0:
        st.warning(f"⚠️ Added {added_count} of {total} dog(s) — the rest hit the ORS quota "
                   f"and stay missing until it resets (the scheduled runs will pick them up).")
    else:
        st.warning(f"⚠️ No dogs could be added this run (ORS quota) — all {total} stay "
                   f"missing until the quota resets; the scheduled runs will pick them up.")
    return matrix


# =============================================================================
# STREAMLIT UI
# =============================================================================

def main():
    st.set_page_config(page_title="Doggy Dates Route Optimizer", page_icon="🐕", layout="wide")

    st.markdown("""
        <style>
        /* tighten vertical rhythm of the DRIVER GRID checkboxes only —
           full-width checkboxes (surgical list) keep normal spacing */
        div[data-testid="column"] div[data-testid="stCheckbox"] { margin-bottom: -1.1rem; }
        div[data-testid="stCheckbox"] label p { font-size: 0.88rem; }
        /* slim the gaps between grid columns and stacked blocks */
        div[data-testid="column"] { padding: 0 0.25rem; }
        div[data-testid="stVerticalBlock"] { gap: 0.45rem; }
        /* the date picker IS the page header — big, bold, one line */
        div[data-testid="stSelectbox"] div[data-baseweb="select"] > div { font-size: 1.85rem; font-weight: 800; }
        </style>
    """, unsafe_allow_html=True)

    # Header row: Refresh | date | prep toggle — one line
    _hdr_l, _hdr_m, _hdr_r, _hdr_sp = st.columns([1.1, 2.1, 0.9, 1.9], vertical_alignment="center")
    with _hdr_l:
        if st.button("🔄 Refresh Data", help="Reload latest data from Google Sheets"):
            st.cache_data.clear()
            for key in list(st.session_state.keys()):
                if (key.startswith("driver_") or key.startswith("defaults_applied")
                        or key.startswith("changed_seen")):
                    del st.session_state[key]
            st.rerun()

    # ── Connect to Google Sheets ──
    try:
        client = get_gspread_client()
    except Exception as e:
        st.error(f"Could not connect to Google Sheets. Check your secrets. Error: {e}")
        st.stop()

    # ── Load matrix from Google Drive ──
    matrix = load_matrix_from_drive(client, MATRIX_FILE_NAME)


    # ── Load Staff from Routing sheet ──
    with st.spinner("Reading Staff data..."):
        try:
            staff_data = load_staff_from_sheet(client, SHEET_NAME)
        except Exception as e:
            st.error(f"Could not read Staff tab from '{SHEET_NAME}'. Error: {e}")
            st.stop()

    drivers = parse_staff(staff_data)

    # ── Load Schedule sheet and pick a date ──
    schedule_sheet_id = st.secrets.get("schedule_sheet_id", "")
    if not schedule_sheet_id:
        st.error("No schedule_sheet_id in secrets. Add it to your Streamlit secrets.")
        st.stop()

    with st.spinner("Reading Schedule data..."):
        try:
            schedule_data = load_schedule_sheet(client, schedule_sheet_id)
        except Exception as e:
            st.error(f"Could not read Schedule tab. Error: {e}")
            st.stop()

    available_dates = get_available_dates(schedule_data)

    if not available_dates:
        st.error("No dates found for today or later in the Schedule tab.")
        st.stop()

    # Default date: before 2pm ET -> today's routes; 2pm onward (through the
    # overnight) -> the next day of service. User's manual pick sticks for the session.
    from datetime import timedelta as _td, datetime as _dtt
    try:
        from zoneinfo import ZoneInfo as _ZI
        _now_et = _dtt.now(_ZI("America/New_York"))
    except Exception:
        _now_et = _dtt.now()
    _target = (_now_et.date() + _td(days=1)
               if (_now_et.hour, _now_et.minute) >= (16, 30) else _now_et.date())
    _date_labels = list(available_dates.keys())
    _default_idx = 0
    for _i, _lbl in enumerate(_date_labels):
        _d = parse_route_date(_lbl)
        if _d and _d >= _target:
            _default_idx = _i
            break
    if st.session_state.get("date_select") not in _date_labels:
        # The stored pick can stop matching after a data refresh re-derives the
        # labels, and it's lost entirely on reboot. Recover it by PARSED DATE:
        # first from the stale stored label, then from the URL pin (?d=...).
        _want = parse_route_date(st.session_state.get("date_select") or "")
        if _want is None:
            try:
                _want = parse_route_date(st.query_params.get("d", ""))
            except Exception:
                _want = None
        _match = None
        if _want is not None:
            _match = next((l for l in _date_labels if parse_route_date(l) == _want), None)
        st.session_state["date_select"] = _match or _date_labels[_default_idx]
    with _hdr_m:
        selected_date = st.selectbox("Select date:", _date_labels, key="date_select",
                                     label_visibility="collapsed")
    try:
        _has_custom_out = bool((st.secrets.get("output_sheet_id", "") or "").strip())
    except Exception:
        _has_custom_out = False
    if _has_custom_out:
        with _hdr_r:
            st.toggle("🌙 Prep mode", key="prep_mode",
                      help="Write to 'Optimized Routes' (Routing sheet) — Main Page untouched")
    try:
        st.query_params["d"] = selected_date  # pin the pick so reboots keep it
    except Exception:
        pass

    # Staff info always comes from the Staff tab — no date matching, no
    # YESTERDAYSTAFF fallback (removed at Elizabeth's request, Aug 5).
    # ── Temporary pickup addresses (TempAddresses tab) ──
    _temp_rows = load_temp_addresses(client, schedule_sheet_id)
    _route_d = parse_route_date(selected_date)
    for _tr in _temp_rows[2:]:
        _g = _tr[6].strip() if len(_tr) > 6 else ""
        if _g:
            _TEMP_NAME_LABELS.add(_g.rstrip())
        _nv = _tr[12].strip() if len(_tr) > 12 else ""
        if _nv:
            _TEMP_NAME_OVERRIDES.add(_nv)
    _active_temps, _temp_name_ov, _temp_problems = get_active_temps(_temp_rows, _route_d)
    _TEMP_NAME_ACTIVE_CIDS.clear()
    _TEMP_NAME_ACTIVE_CIDS.update(_temp_name_ov.keys())
    for _p in _temp_problems:
        st.warning(f"⚠️ TempAddresses: {_p}")
    _temp_missing = {o: t for o, (t, _a, _l, _m) in _active_temps.items() if t not in matrix}
    if _temp_missing:
        st.warning(
            "⚠️ Temp address ID(s) not in the matrix yet: "
            + ", ".join(sorted(_temp_missing.values()))
            + " — the scheduled matrix runs will add them. Until then these dogs' "
            "stop ORDER is planned from their home address, but the route sheet "
            "shows the temporary address so drivers go to the right place."
        )
        if st.button(f"➕ Add {len(_temp_missing)} temp address ID(s) to matrix now"):
            import requests as _rq
            _ors_key = st.secrets.get("ors_api_key", "")
            _addr_by_temp = {}
            for _tr in _temp_rows[2:]:
                _t2 = _tr[2].strip() if len(_tr) > 2 else ""
                _a2 = _tr[3].strip() if len(_tr) > 3 else ""
                if _t2 and _a2 and _t2 not in _addr_by_temp:
                    _addr_by_temp[_t2] = _a2
            _geo, _fail = {}, []
            for _tid in sorted(set(_temp_missing.values())):
                _ad = _addr_by_temp.get(_tid, "")
                _res = None
                if _ad and _ors_key:
                    try:
                        _r = _rq.get(
                            "https://api.heigit.org/pelias/v1/search",
                            params={"api_key": _ors_key, "text": _ad,
                                    "boundary.country": "US", "size": 1},
                            timeout=15,
                        )
                        _f = _r.json().get("features", [])
                        if _f:
                            _lng, _lat = _f[0]["geometry"]["coordinates"]
                            _res = (float(_lat), float(_lng))
                    except Exception:
                        _res = None
                if _res:
                    _geo[_tid] = {"lat": _res[0], "lng": _res[1]}
                else:
                    _fail.append(f"{_tid} ({_ad or 'no address in TempAddresses col D'})")
            if _geo:
                matrix = auto_add_to_matrix(client, matrix, _geo, schedule_data)
                st.success(
                    f"➕ Added {len(_geo)} temp ID(s) to the matrix — reloading with "
                    f"real distances..."
                )
                st.cache_data.clear()
                st.rerun()
            if _fail:
                st.error("Couldn't geocode (check TempAddresses col D): " + ", ".join(_fail))
    _temp_redirect = {o: t for o, (t, _a, _l, _m) in _active_temps.items()
                      if t in matrix and _m == "both"}
    if _temp_redirect:
        matrix = _TempMatrixView(matrix, _temp_redirect)
        # working temps are silent by design — only problems get surfaced

    date_col_idx = available_dates[selected_date]["col_idx"]

    # Reset checkboxes when date changes
    if st.session_state.get("last_date") != selected_date:
        for key in list(st.session_state.keys()):
            if key.startswith("driver_"):
                del st.session_state[key]
        st.session_state["last_date"] = selected_date
        st.session_state.pop("results", None)
        st.session_state.pop("errors", None)

    assignments = parse_schedule(schedule_data, date_col_idx)
    if _active_temps or _temp_name_ov:
        for _a in assignments:
            if _a["customer_id"] in _temp_name_ov:
                _tnm, _tnmode = _temp_name_ov[_a["customer_id"]]
                if _tnmode == "both":
                    _a["dog_name"] = _tnm
                else:
                    _a["temp_name_dir"] = {"mode": _tnmode, "name": _tnm}
            if _a["customer_id"] in _active_temps:
                _t, _ad, _lbl, _m = _active_temps[_a["customer_id"]]
                if _m == "both":
                    _a["address"] = _ad
                    _a["dog_name"] = _lbl.rstrip() + " " + _a["dog_name"]
                else:
                    # one-direction temp: the other leg keeps the home address;
                    # routing + display handled per-action inside solve_driver
                    _a["temp_dir"] = {"mode": _m, "addr": _ad, "label": _lbl.rstrip(),
                                      "mid": _t if _t in matrix else None}

    scheduled_names = sorted(set(a["driver"] for a in assignments if a.get("driver")))

    # ── Build driver info (Schedule tab is the source of truth) ──
    active_drivers_with_dogs = []
    missing_staff_info = []
    for name in scheduled_names:
        config = drivers.get(name)
        no_staff = not config or not config.get("field_id") or not config.get("capacity")
        if no_staff:
            missing_staff_info.append(name)
            base = config or {}
            config = {
                "field_id": base.get("field_id") or "",
                "parking_id": base.get("parking_id") or "",
                "capacity": base.get("capacity") or 12,
                "field_address": base.get("field_address", ""),
                "parking_address": base.get("parking_address", ""),
            }
            drivers[name] = config  # so the optimize jobs can find it
        # Derive groups from actual assignments, not Staff tab
        config["groups"] = derive_groups(assignments, name)
        dogs = [a for a in assignments if a["driver"] == name]
        if dogs and config["groups"]:
            dog_count = sum(d["dog_count"] for d in dogs)
            staff_count = sum(d["dog_count"] for d in dogs if d["is_staff_dog"])
            active_drivers_with_dogs.append({
                "name": name,
                "groups": config["groups"],
                "capacity": config["capacity"],
                "dogs": dog_count,
                "staff_dogs": staff_count,
                "no_staff": no_staff,
            })

    if missing_staff_info:
        st.warning(
            "⚠️ NO STAFF ROW: " + ", ".join(missing_staff_info) + " — on the Schedule "
            "with dogs assigned but missing field/capacity in the Staff tab. Their dogs WILL "
            "still be routed, house-to-house with no parking start or field stops, and flagged "
            "on the Routes tab. Fill in their Staff row for real routing."
        )

    # ── Auto-check for missing dogs and add them ──
    all_matrix_ids = set(matrix.keys())
    # A FAILED add has essentially ZERO real distances. An EDGE-OF-TERRITORY
    # dog (e.g. 2387x in Maynard) legitimately has 9999 to most of the matrix
    # but dozens-to-hundreds of real distances to its own area — healthy, and
    # a %-based test wrongly flags it. So: flag only near-empty rows.
    _damaged_ids = sorted(
        rid for rid, drow in matrix.items()
        if not ANCHOR_ID_RE.match(rid) and drow
        and sum(1 for v in drow.values() if float(v) < 9000) < 10
    )
    if _damaged_ids:
        st.warning(
            f"🩹 {len(_damaged_ids)} dog(s) in the matrix have (almost) no real distances "
            f"— a failed add: {', '.join(_damaged_ids)}. Remove them so they can be "
            f"re-added cleanly. (Outlier dogs with real distances to their own area are "
            f"healthy even if far-away pairs are 9999 — those are not flagged.)"
        )
        if st.button(f"🗑 Remove {len(_damaged_ids)} damaged dog(s) from matrix"):
            with st.spinner("Purging damaged rows from matrix.csv..."):
                if purge_dogs_from_matrix(client, _damaged_ids):
                    st.success(
                        f"Removed {len(_damaged_ids)} dog(s) from the matrix. They'll appear "
                        f"in the missing list for re-adding."
                    )
                    st.cache_data.clear()
                    st.rerun()

    missing_dogs = {}
    missing_no_coords = []
    for a in assignments:
        if (a["customer_id"] not in all_matrix_ids and not a["is_staff_dog"]
                and not a.get("is_ride_along")):
            # Get lat/lng from schedule
            for _sched_idx, row in enumerate(schedule_data):
                if _sched_idx < 2:
                    continue
                if len(row) > 9 and row[6].strip() == a["customer_id"]:
                    lat = row[8].strip()
                    lng = row[9].strip()
                    _ll = parse_lat_lng(lat, lng)
                    if _ll:
                        missing_dogs[a["customer_id"]] = {"lat": _ll[0], "lng": _ll[1]}
                    break
            if a["customer_id"] not in missing_dogs:
                _addr = ""
                _ridx = -1
                for _sched_idx, row in enumerate(schedule_data):
                    if _sched_idx >= 2 and len(row) > 6 and row[6].strip() == a["customer_id"]:
                        _addr = row[0].strip() if len(row) > 0 else ""
                        _ridx = _sched_idx
                        break
                missing_no_coords.append(
                    (a["customer_id"], a["dog_name"] or a["customer_id"], _addr, _ridx)
                )

    missing_fields_parking = set()
    for d in drivers.values():
        if d["field_id"] not in all_matrix_ids:
            missing_fields_parking.add(d["field_id"])
        if d["parking_id"] not in all_matrix_ids:
            missing_fields_parking.add(d["parking_id"])

    missing_fields_parking.discard("")  # blank Staff cells are flagged by the no-usable-Staff-row warning, not here
    if missing_fields_parking:
        st.warning(f"⚠️ {len(missing_fields_parking)} field/parking IDs not in matrix: {sorted(missing_fields_parking)}. These need to be added manually.")

    if missing_no_coords:
        _mnc_labels = ", ".join(f"{n} ({c})" for c, n, _a, _i in missing_no_coords)
        st.error(
            f"🚫 {len(missing_no_coords)} dog(s) are NOT in the distance matrix and have no "
            f"lat/lng in the Schedule, so they route with 9999 gaps: {_mnc_labels}"
        )
        if st.button(f"📍 Geocode & add {len(missing_no_coords)} dog(s) now", type="secondary"):
            import requests as _rq
            _ors_key = st.secrets.get("ors_api_key", "")
            _geocoded, _failed = {}, []
            for _cid, _nm, _addr, _ridx in missing_no_coords:
                _res = None
                if _addr and _ors_key:
                    try:
                        _r = _rq.get(
                            "https://api.heigit.org/pelias/v1/search",
                            params={"api_key": _ors_key, "text": _addr,
                                    "boundary.country": "US", "size": 1},
                            timeout=15,
                        )
                        _feats = _r.json().get("features", [])
                        if _feats:
                            _lng, _lat = _feats[0]["geometry"]["coordinates"]
                            _res = (float(_lat), float(_lng))
                    except Exception:
                        _res = None
                if _res:
                    _geocoded[_cid] = {"lat": _res[0], "lng": _res[1]}
                else:
                    _failed.append(f"{_nm} ({_addr or 'no address'})")
            if _geocoded:
                matrix = auto_add_to_matrix(client, matrix, _geocoded, schedule_data)
                all_matrix_ids = set(matrix.keys())
                st.success(f"📍 Geocoded and added {len(_geocoded)} dog(s) to the matrix. Re-optimize the affected drivers. (Tip: paste the coordinates into Schedule I/J yourself so they persist.)")
            if _failed:
                st.error("Couldn't geocode (check the address in column A): " + ", ".join(_failed))

    if missing_dogs:
        st.warning(f"⚠️ {len(missing_dogs)} new dog(s) not in matrix: {', '.join(missing_dogs.keys())}")
        if st.button(f"➕ Add {len(missing_dogs)} dog(s) to matrix now", type="secondary"):
            matrix = auto_add_to_matrix(client, matrix, missing_dogs, schedule_data)
            all_matrix_ids = set(matrix.keys())
            st.cache_data.clear()
            st.rerun()  # rebuild with the fresh matrix (and temp redirects re-applied)

    # ── Load snapshot and detect changes ──
    snapshot, snapshot_date = load_snapshot(client, SHEET_NAME)
    if snapshot is not None and snapshot_date != selected_date:
        snapshot = None  # a snapshot from another date says nothing about this one
    changes = detect_changes(assignments, snapshot)

    # ── Self-heal: drop "changes" that the Routes tab already reflects ──
    # A removal is handled if the dog isn't in the routes; an addition is handled if it
    # is. Group-changes (same dog in both added and removed) are never auto-cleared.
    _routes_tab_date = None
    try:
        _rt_ws = _open_output_sheet(client, SHEET_NAME).worksheet(_routes_tab_name())
        _rt = _rt_ws.get_all_values()
        _routes_tab_date = (_rt[0][0] or "").strip() if _rt and _rt[0] else None
    except Exception:
        _rt = None
    if _routes_tab_date and _routes_tab_date != selected_date:
        st.info(
            f"📅 The Routes sheet currently holds **{_routes_tab_date}** — "
            f"{selected_date} hasn't been optimized yet. Run a full optimization to generate it."
        )

    if changes:
        try:
            if _rt and _rt[0] and (_rt[0][0] or "").strip() == selected_date:
                _sheet_cids = {}
                for _r in _rt[2:]:
                    _rs = _swap_bk(_r)
                    if len(_rs) > 10 and _rs[10].strip() and not ANCHOR_ID_RE.match(_rs[10].strip()):
                        _asn = (_r[0] or "").strip()
                        _d = _asn.split(":")[0].strip() if ":" in _asn else ""
                        if _d:
                            _sheet_cids.setdefault(_d, set()).add(_rs[10].strip())
                for _drv in list(changes.keys()):
                    _have = _sheet_cids.get(_drv, set())
                    _added = changes[_drv].get("added", set())
                    _removed = changes[_drv].get("removed", set())
                    _added_cids = {c for c, _ in _added}
                    _removed_cids = {c for c, _ in _removed}
                    _both = _added_cids & _removed_cids  # group change: keep pending
                    _done = []
                    for _cid, _raw in list(_added):
                        if _cid not in _both and _cid in _have:
                            _done.append((_cid, _raw, "added"))
                    for _cid, _raw in list(_removed):
                        if _cid not in _both and _cid not in _have:
                            _done.append((_cid, _raw, "removed"))
                    for _cid, _raw, _kind in _done:
                        update_snapshot_for_dog(client, SHEET_NAME, assignments, _drv, _cid)
                        changes[_drv][_kind].discard((_cid, _raw))
                    if not changes[_drv].get("added") and not changes[_drv].get("removed"):
                        del changes[_drv]
        except Exception:
            pass  # reconciliation is best-effort; never block the app on it

    # ── Driver checklist ──

    if changes is not None:
        changed_drivers = set(changes.keys())
        if changed_drivers:
            # drivers who LOST ALL their dogs vanish from the checklist below, so
            # their old sheet rows would silently go stale — surface + clean them
            _emptied = sorted(changed_drivers - set(d["name"] for d in active_drivers_with_dogs))
            if _emptied:
                st.warning("⚠️ " + ", ".join(_emptied) +
                           (" no longer has" if len(_emptied) == 1 else " no longer have") +
                           " any dogs assigned — their old rows on the sheet are stale.")
                if st.button(f"🧹 Clear stale rows for: {', '.join(_emptied)}", key="clear_emptied"):
                    try:
                        import re as _re
                        _ws = _open_output_sheet(client, SHEET_NAME).worksheet(_routes_tab_name())
                        _vals = _ws.get_all_values()
                        _keep = []
                        _removed = 0
                        for _r in _vals:
                            _trip = (_r[9].strip() if len(_r) > 9 else "")
                            _drv = _re.sub(r"\d.*$", "", _trip)
                            if _trip and _drv in _emptied:
                                _removed += 1
                                continue
                            _keep.append(_r)
                        _ws.clear()
                        if _keep:
                            _ws.update(range_name="A1", values=_keep)
                        st.success(f"🧹 Removed {_removed} stale row(s) for {', '.join(_emptied)}.")
                    except Exception as _e:
                        st.error(f"Cleanup failed: {_e}")
            changed_active = changed_drivers & set(d["name"] for d in active_drivers_with_dogs)
            if changed_active:
                # Count total changes
                total_changes = sum(len(changes[d]["added"]) + len(changes[d]["removed"]) for d in changed_active)

                # If too many changes, just show summary
                if len(changed_active) > 7 or total_changes > 30:
                    st.info(f"🔄 {len(changed_active)} driver(s) have changes since last optimization ({total_changes} total changes). Select All and re-optimize.")
                elif total_changes <= 15:
                    # The Surgical Add list below shows these same entries as
                    # actionable checkboxes — don't render them twice.
                    st.info(f"🔄 {len(changed_active)} driver(s) have changes since last optimization — see Surgical Add below.")
                else:
                    # Build dog name lookup from schedule
                    dog_name_lookup = {}
                    for row in schedule_data[2:]:
                        if len(row) > 6:
                            cid = row[6].strip()
                            dname = row[1].strip() if len(row) > 1 else cid
                            dog_name_lookup[cid] = dname

                    # Check for cancelled dogs in current schedule
                    cancelled_dogs = set()
                    for row in schedule_data[2:]:
                        if len(row) > date_col_idx:
                            cid = row[6].strip() if len(row) > 6 else ""
                            val = row[date_col_idx].strip()
                            if cid and "cancel" in val.lower():
                                cancelled_dogs.add(cid)

                    # Build a table: Driver | Change | Assignment | Dog (first 10
                    # chars; cancelled dogs just crossed out, no label)
                    def _dog10(cid):
                        nm = (dog_name_lookup.get(cid, cid) or cid).strip()[:10].strip()
                        return nm.replace("|", "\\|") or cid

                    table = ["| Driver | Change | Assignment | Dog |",
                             "|---|---|---|---|"]
                    for driver_name in sorted(changed_active):
                        c = changes[driver_name]
                        for cid, assignment in sorted(c["added"]):
                            table.append(f"| **{driver_name}** | added | {assignment.replace('|', chr(92) + '|')} | {_dog10(cid)} |")
                        for cid, assignment in sorted(c["removed"]):
                            nm = _dog10(cid)
                            if cid in cancelled_dogs:
                                nm = f"~~{nm}~~"
                            table.append(f"| **{driver_name}** | removed | {assignment.replace('|', chr(92) + '|')} | {nm} |")

                    st.info(f"🔄 {len(changed_active)} driver(s) have changes since last optimization:")
                    st.markdown("\n".join(table))
        else:
            st.success("No changes detected since last optimization")
    else:
        changed_drivers = set()

    # Select All / Select None / Select Changed + Optimize button on same row.
    # on_click callbacks run BEFORE the script re-executes, so the checkbox state
    # writes are always legal (no manual st.rerun needed) on any Streamlit version.
    def _set_all_drivers(value):
        for _d in active_drivers_with_dogs:
            st.session_state[f"driver_{_d['name']}"] = value
        st.session_state[f"defaults_applied_{selected_date}"] = True

    def _set_changed_drivers():
        for _d in active_drivers_with_dogs:
            st.session_state[f"driver_{_d['name']}"] = _d["name"] in changed_drivers
        st.session_state[f"defaults_applied_{selected_date}"] = True

    btn_col1, btn_col2, btn_col3, btn_col4 = st.columns(4)
    with btn_col1:
        st.button("Select All", use_container_width=True,
                  on_click=_set_all_drivers, args=(True,))
    with btn_col2:
        st.button("Select None", use_container_width=True,
                  on_click=_set_all_drivers, args=(False,))
    with btn_col3:
        if changes and changed_drivers:
            st.button("Select Changed", use_container_width=True,
                      on_click=_set_changed_drivers)

    # Optimize button placeholder — renders here but triggered after checklist
    optimize_placeholder = st.empty()

    # Determine if most drivers changed — if so, just select all
    if changes is not None and len(active_drivers_with_dogs) > 0:
        pct_changed = len(changed_drivers & set(d["name"] for d in active_drivers_with_dogs)) / len(active_drivers_with_dogs)
        mostly_changed = pct_changed >= 0.70
    else:
        mostly_changed = False

    # Auto-check drivers whose changes showed up AFTER this session's defaults
    # were applied (e.g. a cancellation came in while the app was already open).
    # Only newly-changed drivers are touched, so manual selections are preserved.
    _seen_key = f"changed_seen_{selected_date}"
    _active_names = set(d["name"] for d in active_drivers_with_dogs)
    _seen = set(st.session_state.get(_seen_key, []))
    _newly_changed = (changed_drivers & _active_names) - _seen
    if st.session_state.get(f"defaults_applied_{selected_date}", False) and _newly_changed:
        for _n in _newly_changed:
            st.session_state[f"driver_{_n}"] = True
    st.session_state[_seen_key] = list(_seen | (changed_drivers & _active_names))

    selected_drivers = []
    
    # Grid layout — 4 columns
    n_cols = 6
    driver_list = active_drivers_with_dogs
    rows_needed = (len(driver_list) + n_cols - 1) // n_cols

    for row_idx in range(rows_needed):
        cols = st.columns(n_cols)
        for col_idx in range(n_cols):
            d_idx = row_idx * n_cols + col_idx
            if d_idx >= len(driver_list):
                break
            d = driver_list[d_idx]
            name = d["name"]
            has_changes = name in changed_drivers

            # Default: only on first load for this date
            defaults_key = f"defaults_applied_{selected_date}"
            if not st.session_state.get(defaults_key, False):
                if changes is None or mostly_changed:
                    st.session_state[f"driver_{name}"] = True
                else:
                    st.session_state[f"driver_{name}"] = has_changes

            # Simple label — just name + change indicator
            change_tag = " 🔄" if has_changes else ""
            staff_tag = " ⚠️" if d.get("no_staff") else ""
            label = f"{name}{change_tag}{staff_tag}"

            with cols[col_idx]:
                if st.checkbox(label, key=f"driver_{name}"):
                    selected_drivers.append(name)

    # Mark defaults as applied so they don't reset on every interaction
    st.session_state[f"defaults_applied_{selected_date}"] = True

    # Now render the optimize button in the placeholder above the checklist
    with optimize_placeholder:
        if selected_drivers:
            optimize_btn = st.button(
                f"🚀 Optimize {len(selected_drivers)} Driver{'s' if len(selected_drivers) != 1 else ''}",
                type="primary",
                use_container_width=True,
            )
        else:
            pass
            optimize_btn = False

    if optimize_btn:
        all_results = []
        errors = []
        progress = st.progress(0, text="Starting...")

        # Build schedule lookup for extra columns
        schedule_lookup = {}
        for row in schedule_data[2:]:
            cid = row[6].strip() if len(row) > 6 else ""
            if cid:
                schedule_lookup[cid] = {
                    "phone": row[5].strip() if len(row) > 5 else "",
                    "customer_name": row[3].strip() if len(row) > 3 else "",
                    "instructions": row[62].strip() if len(row) > 62 else "",
                    "dog_breed": row[60].strip() if len(row) > 60 else "",
                    "house_description": row[61].strip() if len(row) > 61 else "",
                }

        # Prepare jobs
        driver_jobs = []
        for name in selected_drivers:
            config = drivers[name]
            dogs = [a for a in assignments if a["driver"] == name]
            driver_jobs.append((matrix, name, config, dogs, schedule_lookup))

        # Solve in parallel. THREADS, not processes: Streamlit re-executes the
        # script on any interaction, which makes module functions unpicklable
        # mid-run ("not the same object as __main__.solve_driver" on later
        # drivers). Threads skip pickling entirely; OR-Tools solves in C++
        # and releases the GIL, so thread parallelism is real.
        from concurrent.futures import ThreadPoolExecutor, as_completed
        import multiprocessing

        n_workers = min(4, multiprocessing.cpu_count(), len(driver_jobs))

        completed = 0
        with ThreadPoolExecutor(max_workers=n_workers) as executor:
            futures = {
                executor.submit(solve_driver, *job): job[1]
                for job in driver_jobs
            }
            for future in as_completed(futures):
                name = futures[future]
                completed += 1
                progress.progress(
                    completed / len(driver_jobs),
                    text=f"Solved {name} ({completed}/{len(driver_jobs)})..."
                )
                try:
                    results = future.result()
                    all_results.extend(results)
                except Exception as e:
                    errors.append(f"{name}: {str(e)}")

        progress.progress(1.0, text="Done!")

        # Add "Min to Next" column — drive time from each stop to the next
        OUTLIER_THRESHOLD = 10  # minutes — flag anything above this
        for i in range(len(all_results) - 1):
            curr = all_results[i]
            nxt = all_results[i + 1]
            # Only calculate within same driver and same leg
            if curr["Driver"] == nxt["Driver"] and curr["Leg"] == nxt["Leg"]:
                from_id = curr["Customer ID"]
                to_id = nxt["Customer ID"]
                if from_id in matrix and to_id in matrix.get(from_id, {}):
                    mins = round(matrix[from_id][to_id], 1)
                    all_results[i]["Min to Next"] = mins
                else:
                    all_results[i]["Min to Next"] = ""
            else:
                all_results[i]["Min to Next"] = ""
        all_results[-1]["Min to Next"] = ""  # last stop has no next

        st.session_state["results"] = all_results
        st.session_state["errors"] = errors
        st.session_state["optimized_drivers"] = selected_drivers

        # Auto-write to Google Sheet and save snapshot
        with st.spinner("Writing routes to Google Sheet..."):
            try:
                count = write_results_to_sheet(
                    client, SHEET_NAME, all_results, selected_drivers, selected_date,
                    ride_alongs=_checklist_injects(assignments),
                )
                save_snapshot(client, SHEET_NAME, assignments, snapshot_date=selected_date)
                st.session_state["write_success"] = f"✅ Wrote {count} total rows to '{OUTPUT_TAB_NAME}' (updated {len(selected_drivers)} drivers, kept others)."
            except Exception as e:
                import traceback
                st.session_state["write_error"] = f"Failed to write: {e}\n\n{traceback.format_exc()}"

    # ── Results ──
    if "results" in st.session_state and st.session_state["results"]:
        results = st.session_state["results"]
        errors = st.session_state.get("errors", [])
        optimized_drivers = st.session_state.get("optimized_drivers", [])

        if st.session_state.get("write_success"):
            st.success(st.session_state["write_success"])
        if st.session_state.get("write_error"):
            st.error(st.session_state["write_error"])

        if errors:
            st.error(f"Errors on {len(errors)} drivers: {errors}")

        # Validation
        validation_issues = []
        for driver_name in optimized_drivers:
            expected_dogs = [
                a for a in assignments
                if a["driver"] == driver_name and not a["is_staff_dog"]
                and not a.get("is_ride_along")
            ]
            expected_ids = set(a["customer_id"] for a in expected_dogs)

            driver_results = [r for r in results if r["Driver"] == driver_name]
            routed_ids = set(
                r["Customer ID"] for r in driver_results
                if r["Action"] in ("PICK UP", "DROP OFF")
            )

            missing_from_route = expected_ids - routed_ids
            if missing_from_route:
                for mid in missing_from_route:
                    dog_info = next((a for a in expected_dogs if a["customer_id"] == mid), {})
                    if mid not in matrix:
                        reason = "not in matrix"
                    else:
                        reason = "unknown"
                    validation_issues.append({
                        "Driver": driver_name,
                        "Missing ID": mid,
                        "Dog Name": dog_info.get("dog_name", "?"),
                        "Address": dog_info.get("address", "?"),
                        "Assignment": dog_info.get("raw", "?"),
                        "Reason": reason,
                    })

            pickup_ids = set(r["Customer ID"] for r in driver_results if r["Action"] == "PICK UP")
            dropoff_ids = set(r["Customer ID"] for r in driver_results if r["Action"] == "DROP OFF")

            for mid in pickup_ids - dropoff_ids:
                dog_info = next((a for a in expected_dogs if a["customer_id"] == mid), {})
                validation_issues.append({
                    "Driver": driver_name, "Missing ID": mid,
                    "Dog Name": dog_info.get("dog_name", "?"),
                    "Address": dog_info.get("address", "?"),
                    "Reason": "picked up but never dropped off",
                })
            for mid in dropoff_ids - pickup_ids:
                dog_info = next((a for a in expected_dogs if a["customer_id"] == mid), {})
                validation_issues.append({
                    "Driver": driver_name, "Missing ID": mid,
                    "Dog Name": dog_info.get("dog_name", "?"),
                    "Address": dog_info.get("address", "?"),
                    "Reason": "dropped off but never picked up",
                })

        if validation_issues:
            st.error(f"🚨 {len(validation_issues)} MISSING STOPS:")
            st.dataframe(pd.DataFrame(validation_issues), use_container_width=True, hide_index=True)
        else:
            st.success(f"✅ All dogs accounted for across {len(optimized_drivers)} drivers.")

        # Outlier check — only flag long gaps between dog stops in the middle of a leg
        # Skip first/last dog stops since they're near field or parking
        # Skip if the "far" dog is within 5 min of its next stop (it's in a cluster)
        outliers = []
        for i in range(len(results) - 1):
            r = results[i]
            nxt = results[i + 1]
            if (r.get("Min to Next") and r["Min to Next"] != ""
                and r["Min to Next"] > 10
                and r["Action"] in ("PICK UP", "DROP OFF")
                and nxt["Action"] in ("PICK UP", "DROP OFF")):
                # Check if this is an edge stop (first or last dog in the leg)
                prev_action = results[i - 1]["Action"] if i > 0 else ""
                next_next_action = results[i + 2]["Action"] if i + 2 < len(results) else ""
                if prev_action in ("START", "LEAVE", "LEAVE FIELD"):
                    continue
                if next_next_action in ("ARRIVE", "ARRIVE FIELD"):
                    continue
                # Check if the "to" dog is close to its next stop
                nxt_min = nxt.get("Min to Next", "")
                if nxt_min != "" and nxt_min <= 5:
                    continue  # dog is in a cluster, just far from previous stop
                outliers.append({
                    "Driver": r["Driver"],
                    "Leg": r["Leg"],
                    "From": r["Dog Name"],
                    "To": nxt["Dog Name"],
                    "Min Between": r["Min to Next"],
                })
        if outliers:
            st.warning(f"⚠️ {len(outliers)} long gaps between stops (over 10 min):")
            st.dataframe(pd.DataFrame(outliers), use_container_width=True, hide_index=True)

        # Far parking check — flag drivers whose parking is over 12 min from their
        # first stop. Skips drivers with no parking ID (they start at the field).
        # Shown in the left sidebar; always shows the longest so you can see it ran.
        PARKING_FAR_MIN = 12
        far_parking = []
        _park_longest = None
        for i in range(len(results) - 1):
            r = results[i]
            if r.get("Action") != "START" or str(r.get("Customer ID", "")).endswith("F"):
                continue
            mins = r.get("Min to Next", "")
            if mins == "" or mins >= 9999:
                continue
            if _park_longest is None or mins > _park_longest[1]:
                _park_longest = (r["Driver"], mins)
            if mins > PARKING_FAR_MIN:
                far_parking.append({
                    "Driver": r["Driver"],
                    "First Stop": results[i + 1]["Dog Name"],
                    "Min": mins,
                })
        if far_parking:
            st.sidebar.warning(f"🅿️ {len(far_parking)} driver(s) parked over {PARKING_FAR_MIN} min from their first stop:")
            st.sidebar.dataframe(pd.DataFrame(far_parking), use_container_width=True, hide_index=True)
        elif _park_longest:
            st.sidebar.caption(f"🅿️ Parking check: all within {PARKING_FAR_MIN} min "
                               f"(longest: {_park_longest[0]}, {_park_longest[1]} min)")

        # Capacity warning — flag drivers who exceed their nominal capacity
        over_capacity = []
        for driver_name in optimized_drivers:
            if driver_name not in drivers:
                continue
            cap = drivers[driver_name]["capacity"]
            driver_results = [r for r in results if r["Driver"] == driver_name]
            max_load = 0
            for r in driver_results:
                load = r.get("Dogs on Board", "")
                if load != "" and isinstance(load, (int, float)):
                    max_load = max(max_load, load)
            if max_load > cap:
                over_capacity.append({
                    "Driver": driver_name,
                    "Capacity": cap,
                    "Max Dogs on Board": int(max_load),
                    "Over By": int(max_load - cap),
                })
        if over_capacity:
            st.warning(f"🐕 {len(over_capacity)} driver(s) over capacity:")
            st.dataframe(pd.DataFrame(over_capacity), use_container_width=True, hide_index=True)

    # ── Surgical Add ──
    st.divider()
    st.subheader("🔧 Surgical Add")
    _name_by_cid = {}
    for _row in schedule_data[1:]:
        _c = _row[6].strip() if len(_row) > 6 else ""
        if _c:
            _name_by_cid[_c] = _row[1].strip() if len(_row) > 1 else _c
    _opts = []
    if changes:
        for _drv in sorted(changes.keys()):
            _added = dict(changes[_drv].get("added", set()))
            _removed = dict(changes[_drv].get("removed", set()))
            _moved = set(_added) & set(_removed)
            # A dog in BOTH lists is one MOVE — applying it removes the old stops
            # AND adds the new ones in a single pass, so show one honest entry.
            for _cid in sorted(_moved):
                _nm = _name_by_cid.get(_cid, _cid)[:10]
                _opts.append((f"Move {_nm}: {_removed[_cid]} → {_added[_cid]} "
                              f"(removes old stops + adds new ones)", _drv, _cid))
            for _cid, _raw in sorted(_added.items()):
                if _cid in _moved:
                    continue
                _nm = _name_by_cid.get(_cid, _cid)[:10]
                _opts.append((f"{_raw}  Add {_nm}", _drv, _cid))
            for _cid, _raw in sorted(_removed.items()):
                if _cid in _moved:
                    continue
                _nm = _name_by_cid.get(_cid, _cid)[:10]
                _opts.append((f"{_raw}  Remove {_nm}", _drv, _cid))
    if not _opts:
        st.info("No pending schedule changes — nothing to apply surgically.")
    elif len(_opts) > 15:
        st.info(
            f"{len(_opts)} pending changes — too many for surgical edits. "
            f"Run a full optimization with the button above instead."
        )
    else:
        _checked = []
        for _i, (_label, _drv, _cid) in enumerate(_opts):
            if st.checkbox(_label, key=f"surg_{_i}_{_drv}_{_cid}"):
                _checked.append((_label, _drv, _cid))
        if st.button(f"🪡 Apply {len(_checked)} change(s) surgically", key="surgical_btn",
                     disabled=(len(_checked) == 0)):
            _surg_lookup = {}
            for _row in schedule_data[2:]:
                _c = _row[6].strip() if len(_row) > 6 else ""
                if _c:
                    _surg_lookup[_c] = {
                        "phone": _row[5].strip() if len(_row) > 5 else "",
                        "customer_name": _row[3].strip() if len(_row) > 3 else "",
                        "instructions": _row[62].strip() if len(_row) > 62 else "",
                        "dog_breed": _row[60].strip() if len(_row) > 60 else "",
                        "house_description": _row[61].strip() if len(_row) > 61 else "",
                    }
            for _label, _drv, _cid in _checked:
                _cfg = drivers.get(_drv)
                if not _cfg or not _cfg["field_id"] or not _cfg["capacity"]:
                    st.error(f"{_label}: {_drv} has no usable Staff row — skipped.")
                    continue
                with st.spinner(f"Applying: {_label}..."):
                    try:
                        _rep = surgical_apply(
                            client, SHEET_NAME, matrix, _drv, _cfg,
                            assignments, _surg_lookup, selected_date, target_cid=_cid,
                        )
                        # Sync the snapshot in BOTH outcomes: routes changed now, or routes
                        # already matched (handled earlier but never recorded). Either way this
                        # change is done and must stop appearing in the pending list.
                        update_snapshot_for_dog(client, SHEET_NAME, assignments, _drv, _cid)
                        if _rep:
                            for _line in _rep:
                                st.success(_line)
                        else:
                            st.success(f"{_label}: routes already matched — marked as handled. "
                                       f"It won't appear in this list after the next refresh.")
                    except ValueError as _e:
                        st.error(f"{_label}: {_e}")
                    except Exception as _e:
                        import traceback
                        st.error(f"{_label}: failed — routes NOT rewritten for this change: {_e}\n\n{traceback.format_exc()}")


if __name__ == "__main__":
    main()
