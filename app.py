import os, json, time
from datetime import datetime, date
from functools import wraps

from flask import Flask, request, jsonify, render_template_string, session, redirect, url_for
from mftool import Mftool
from apscheduler.schedulers.background import BackgroundScheduler
import gspread
from google.oauth2.service_account import Credentials

app = Flask(__name__)
app.secret_key = "mf_secret_mukul_2026_xK9"
mf = Mftool()

USERNAME = "mukulp"
PASSWORD = "mukulp@2026"

# ── GOOGLE SHEETS SETUP ───────────────────────────────────────────────────────
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

def get_sheet():
    creds_json = os.environ.get("GOOGLE_CREDENTIALS_JSON")
    sheet_id   = os.environ.get("GOOGLE_SHEET_ID")
    if not creds_json or not sheet_id:
        raise Exception("Missing GOOGLE_CREDENTIALS_JSON or GOOGLE_SHEET_ID env vars")
    creds = Credentials.from_service_account_info(json.loads(creds_json), scopes=SCOPES)
    client = gspread.authorize(creds)
    return client.open_by_key(sheet_id)

def init_sheets():
    """Create tabs with headers if they don't exist"""
    book = get_sheet()
    existing = [ws.title for ws in book.worksheets()]

    if "funds" not in existing:
        ws = book.add_worksheet(title="funds", rows=500, cols=12)
        ws.append_row(["id","scheme_code","fund_name","ls_units","ls_avg_nav",
                        "sip_amount","sip_day","sip_active","current_nav","nav_date","created_at"])
    if "sip_log" not in existing:
        ws = book.add_worksheet(title="sip_log", rows=2000, cols=8)
        ws.append_row(["id","fund_id","sip_date","nav_on_date","units_bought","amount","auto_booked"])

# ── SHEET HELPERS ─────────────────────────────────────────────────────────────
def funds_ws():   return get_sheet().worksheet("funds")
def siplog_ws():  return get_sheet().worksheet("sip_log")

def next_id(ws):
    vals = ws.col_values(1)[1:]  # skip header
    nums = [int(v) for v in vals if v.strip().isdigit()]
    return max(nums) + 1 if nums else 1

def rows_as_dicts(ws):
    records = ws.get_all_records()
    return records

def find_row_index(ws, col_index, value):
    col = ws.col_values(col_index)
    for i, v in enumerate(col):
        if str(v) == str(value):
            return i + 1
    return None

# ── NAV HELPERS ───────────────────────────────────────────────────────────────
def fetch_current_nav(scheme_code):
    try:
        data = mf.get_scheme_quote(str(scheme_code))
        if data and data.get("nav"):
            nav = float(str(data["nav"]).replace(",",""))
            dt  = data.get("date", str(date.today()))
            return nav, dt
    except Exception:
        pass
    return 0, ""

def refresh_all_navs():
    try:
        ws    = funds_ws()
        funds = rows_as_dicts(ws)
        for f in funds:
            nav, dt = fetch_current_nav(f["scheme_code"])
            if nav:
                row_idx = find_row_index(ws, 1, f["id"])
                if row_idx:
                    ws.update_cell(row_idx, 9,  nav)   # current_nav col
                    ws.update_cell(row_idx, 10, dt)    # nav_date col
                    time.sleep(0.5)  # avoid rate limit
    except Exception as e:
        print("refresh_all_navs error:", e)

def run_sip_booking():
    try:
        today  = date.today()
        fws    = funds_ws()
        slws   = siplog_ws()
        funds  = rows_as_dicts(fws)
        sip_entries = rows_as_dicts(slws)

        for f in funds:
            if not f.get("sip_active") or int(f.get("sip_day",0)) != today.day:
                continue
            month_key = today.strftime("%Y-%m")
            already = any(
                str(e["fund_id"]) == str(f["id"]) and str(e["sip_date"]).startswith(month_key)
                for e in sip_entries
            )
            if already:
                continue
            nav, _ = fetch_current_nav(f["scheme_code"])
            if nav and nav > 0:
                units = round(float(f["sip_amount"]) / nav, 4)
                nid   = next_id(slws)
                slws.append_row([nid, f["id"], str(today), nav, units, f["sip_amount"], 1])
                time.sleep(0.5)
    except Exception as e:
        print("run_sip_booking error:", e)

# ── PORTFOLIO CALC ─────────────────────────────────────────────────────────────
def calc_fund(f, sip_entries):
    fid      = str(f["id"])
    sip_rows = [e for e in sip_entries if str(e["fund_id"]) == fid]

    ls_units    = float(f.get("ls_units",0)   or 0)
    ls_avg_nav  = float(f.get("ls_avg_nav",0) or 0)
    current_nav = float(f.get("current_nav",0) or 0)
    ls_invested  = round(ls_units * ls_avg_nav, 2)
    sip_invested = round(sum(float(r["amount"]) for r in sip_rows), 2)
    sip_units    = round(sum(float(r["units_bought"]) for r in sip_rows), 4)
    total_units  = round(ls_units + sip_units, 4)
    total_inv    = round(ls_invested + sip_invested, 2)
    cur_val      = round(total_units * current_nav, 2) if current_nav else 0
    pl           = round(cur_val - total_inv, 2)
    pl_pct       = round(pl / total_inv * 100, 2) if total_inv else 0

    return {
        "id": f["id"], "scheme_code": f["scheme_code"], "fund_name": f["fund_name"],
        "ls_units": ls_units, "ls_avg_nav": ls_avg_nav, "ls_invested": ls_invested,
        "sip_amount": float(f.get("sip_amount",0) or 0),
        "sip_day":    int(f.get("sip_day",0)    or 0),
        "sip_active": int(f.get("sip_active",0) or 0),
        "sip_units": sip_units, "sip_invested": sip_invested, "sip_count": len(sip_rows),
        "sip_log": sorted(
            [{"id":r["id"],"sip_date":r["sip_date"],"nav_on_date":float(r["nav_on_date"]),
              "units_bought":float(r["units_bought"]),"amount":float(r["amount"]),
              "auto_booked":int(r.get("auto_booked",0))} for r in sip_rows],
            key=lambda x: x["sip_date"]
        ),
        "total_units": total_units, "current_nav": current_nav,
        "nav_date": f.get("nav_date",""),
        "total_invested": total_inv, "current_value": cur_val, "pl": pl, "pl_pct": pl_pct,
    }

# ── AUTH ──────────────────────────────────────────────────────────────────────
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated

@app.route("/login", methods=["GET","POST"])
def login():
    error = ""
    if request.method == "POST":
        if request.form.get("username")==USERNAME and request.form.get("password")==PASSWORD:
            session["logged_in"] = True
            return redirect(url_for("index"))
        error = "Invalid username or password."
    return render_template_string(LOGIN_HTML, error=error)

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

# ── ROUTES ────────────────────────────────────────────────────────────────────
@app.route("/ping")
def ping():
    return "ok", 200

@app.route("/")
@login_required
def index():
    return render_template_string(HTML)

@app.route("/api/search")
@login_required
def search_funds():
    q = request.args.get("q","").lower().strip()
    if len(q) < 3: return jsonify([])
    try:
        codes  = mf.get_scheme_codes()
        result = [{"code":str(c),"name":n} for c,n in codes.items() if q in n.lower()][:30]
        return jsonify(result)
    except Exception as e:
        return jsonify({"error":str(e)}), 500

@app.route("/api/funds", methods=["GET"])
@login_required
def get_funds():
    try:
        funds   = rows_as_dicts(funds_ws())
        sip_all = rows_as_dicts(siplog_ws())
        return jsonify([calc_fund(f, sip_all) for f in funds])
    except Exception as e:
        return jsonify({"error":str(e)}), 500

@app.route("/api/funds", methods=["POST"])
@login_required
def add_fund():
    d  = request.json
    ws = funds_ws()
    nid = next_id(ws)
    nav, nav_date = fetch_current_nav(d["scheme_code"])
    ws.append_row([
        nid, d["scheme_code"], d["fund_name"],
        float(d.get("ls_units",0)), float(d.get("ls_avg_nav",0)),
        float(d.get("sip_amount",0)), int(d.get("sip_day",0)),
        1 if float(d.get("sip_amount",0)) > 0 else 0,
        nav, nav_date, str(datetime.now())
    ])
    return jsonify({"status":"ok"})

@app.route("/api/funds/<int:fid>", methods=["PUT"])
@login_required
def update_fund(fid):
    d  = request.json
    ws = funds_ws()
    ri = find_row_index(ws, 1, fid)
    if not ri: return jsonify({"error":"Fund not found"}), 404
    ws.update(f"D{ri}:H{ri}", [[
        float(d["ls_units"]), float(d["ls_avg_nav"]),
        float(d.get("sip_amount",0)), int(d.get("sip_day",0)),
        1 if float(d.get("sip_amount",0)) > 0 else 0
    ]])
    return jsonify({"status":"ok"})

@app.route("/api/funds/<int:fid>", methods=["DELETE"])
@login_required
def delete_fund(fid):
    fws  = funds_ws()
    slws = siplog_ws()
    sip_entries = rows_as_dicts(slws)
    for e in reversed(sip_entries):
        if str(e["fund_id"]) == str(fid):
            ri = find_row_index(slws, 1, e["id"])
            if ri: slws.delete_rows(ri)
    ri = find_row_index(fws, 1, fid)
    if ri: fws.delete_rows(ri)
    return jsonify({"status":"ok"})

@app.route("/api/funds/<int:fid>/sip", methods=["GET"])
@login_required
def get_sip_log(fid):
    entries = rows_as_dicts(siplog_ws())
    rows = [e for e in entries if str(e["fund_id"])==str(fid)]
    rows.sort(key=lambda x: x["sip_date"], reverse=True)
    return jsonify(rows)

@app.route("/api/funds/<int:fid>/sip", methods=["POST"])
@login_required
def add_sip_entry(fid):
    d    = request.json
    ws   = siplog_ws()
    nid  = next_id(ws)
    ws.append_row([nid, fid, d["sip_date"], float(d["nav_on_date"]),
                   float(d["units_bought"]), float(d["amount"]), 0])
    return jsonify({"status":"ok"})

@app.route("/api/funds/<int:fid>/sip/<int:sid>", methods=["DELETE"])
@login_required
def delete_sip_entry(fid, sid):
    ws = siplog_ws()
    ri = find_row_index(ws, 1, sid)
    if ri: ws.delete_rows(ri)
    return jsonify({"status":"ok"})

@app.route("/api/refresh", methods=["POST"])
@login_required
def manual_refresh():
    refresh_all_navs()
    return jsonify({"status":"ok","refreshed_at":datetime.now().strftime("%d %b %Y %H:%M")})

# ── HTML TEMPLATES ────────────────────────────────────────────────────────────
LOGIN_HTML = """<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MF Tracker — Login</title>
<style>
*{box-sizing:border-box;margin:0;padding:0;}
body{background:#0f1117;color:#e8e9f0;font-family:'Segoe UI',sans-serif;min-height:100vh;display:flex;align-items:center;justify-content:center;}
.box{background:#1a1d27;border:1px solid #2a2d3e;border-radius:16px;padding:40px 36px;width:100%;max-width:380px;}
h1{font-size:1.3rem;color:#6c63ff;margin-bottom:6px;text-align:center;}
p{font-size:.8rem;color:#7c7f96;text-align:center;margin-bottom:28px;}
label{display:block;font-size:.75rem;color:#7c7f96;margin-bottom:5px;}
input{width:100%;background:#12141e;border:1px solid #2a2d3e;border-radius:8px;padding:11px 13px;color:#e8e9f0;font-size:.9rem;outline:none;margin-bottom:16px;}
input:focus{border-color:#6c63ff;}
button{width:100%;background:#6c63ff;color:#fff;border:none;border-radius:8px;padding:12px;font-size:.9rem;font-weight:700;cursor:pointer;margin-top:4px;}
button:hover{opacity:.87;}
.err{background:rgba(255,77,109,.1);border:1px solid #ff4d6d;color:#ff4d6d;border-radius:8px;padding:10px 13px;font-size:.8rem;margin-bottom:16px;}
</style></head>
<body><div class="box">
<h1>📈 MF Portfolio</h1>
<p>Sign in to your portfolio tracker</p>
{% if error %}<div class="err">{{ error }}</div>{% endif %}
<form method="POST">
  <label>Username</label><input type="text" name="username" autofocus autocomplete="off">
  <label>Password</label><input type="password" name="password">
  <button type="submit">Sign In</button>
</form>
</div></body></html>"""

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MF Portfolio Tracker</title>
<style>
:root{--bg:#0f1117;--card:#1a1d27;--card2:#1e2235;--border:#2a2d3e;--accent:#6c63ff;--green:#00c896;--red:#ff4d6d;--text:#e8e9f0;--muted:#7c7f96;--inp:#12141e;}
*{box-sizing:border-box;margin:0;padding:0;}
body{background:var(--bg);color:var(--text);font-family:'Segoe UI',sans-serif;min-height:100vh;}
header{background:var(--card);border-bottom:1px solid var(--border);padding:13px 22px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;}
header h1{font-size:1rem;font-weight:700;color:var(--accent);}
.hright{display:flex;align-items:center;gap:14px;flex-wrap:wrap;}
.hright span{font-size:.72rem;color:var(--muted);}
.logout{background:none;border:1px solid var(--border);color:var(--muted);padding:5px 12px;border-radius:6px;font-size:.75rem;cursor:pointer;}
.logout:hover{border-color:var(--red);color:var(--red);}
.wrap{max-width:1400px;margin:0 auto;padding:18px 13px;}
.summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:11px;margin-bottom:20px;}
.sc{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:15px;}
.sc label{font-size:.66rem;color:var(--muted);text-transform:uppercase;letter-spacing:.9px;display:block;margin-bottom:5px;}
.sc .v{font-size:1.2rem;font-weight:700;}
.green{color:var(--green);}.red{color:var(--red);}
.toolbar{display:flex;gap:9px;margin-bottom:15px;flex-wrap:wrap;align-items:center;}
button{cursor:pointer;border:none;border-radius:8px;padding:9px 15px;font-size:.81rem;font-weight:600;transition:opacity .2s;}
button:hover{opacity:.82;}
.bp{background:var(--accent);color:#fff;}
.br{background:var(--card2);color:var(--text);border:1px solid var(--border);}
.bd{background:#2a1020;color:var(--red);border:1px solid var(--red);font-size:.73rem;padding:5px 9px;}
.be{background:#1a1f35;color:var(--accent);border:1px solid var(--accent);font-size:.73rem;padding:5px 9px;}
.bs{background:#1a2535;color:#5bc8ff;border:1px solid #2a4060;font-size:.73rem;padding:5px 9px;}
.tw{overflow-x:auto;background:var(--card);border-radius:12px;border:1px solid var(--border);}
table{width:100%;border-collapse:collapse;font-size:.79rem;}
th{padding:10px 11px;text-align:right;color:var(--muted);font-weight:600;font-size:.66rem;text-transform:uppercase;letter-spacing:.8px;border-bottom:1px solid var(--border);white-space:nowrap;background:var(--card2);}
th:first-child,td:first-child{text-align:left;}
td{padding:10px 11px;border-bottom:1px solid var(--border);text-align:right;white-space:nowrap;vertical-align:top;}
tr:last-child td{border-bottom:none;}
tr:hover td{background:rgba(108,99,255,.04);}
.fn{font-weight:600;max-width:190px;white-space:normal;line-height:1.3;}
.badge{font-size:.63rem;padding:2px 7px;border-radius:20px;margin-top:3px;display:inline-block;}
.bon{background:rgba(0,200,150,.12);color:var(--green);}
.boff{background:rgba(124,127,150,.12);color:var(--muted);}
.sep{border-left:2px solid var(--border);}
.sub{font-size:.66rem;color:var(--muted);margin-top:2px;}
.acts{display:flex;gap:4px;justify-content:flex-end;}
.mb{display:none;position:fixed;inset:0;background:rgba(0,0,0,.78);z-index:100;align-items:center;justify-content:center;}
.mb.active{display:flex;}
.modal{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:22px;width:100%;max-width:490px;max-height:93vh;overflow-y:auto;}
.modal h2{font-size:.92rem;margin-bottom:16px;color:var(--accent);}
.fg{margin-bottom:13px;}
.fg label{display:block;font-size:.73rem;color:var(--muted);margin-bottom:5px;}
input[type=text],input[type=number],input[type=date]{width:100%;background:var(--inp);border:1px solid var(--border);border-radius:7px;padding:9px 11px;color:var(--text);font-size:.84rem;outline:none;}
input:focus{border-color:var(--accent);}
.sw{position:relative;}
#sr{position:absolute;top:100%;left:0;right:0;background:#1e2235;border:1px solid var(--border);border-radius:8px;max-height:200px;overflow-y:auto;z-index:200;display:none;}
.sri{padding:9px 11px;cursor:pointer;font-size:.79rem;border-bottom:1px solid var(--border);line-height:1.3;}
.sri:hover{background:rgba(108,99,255,.15);}
.sri .sc2{font-size:.66rem;color:var(--accent);margin-bottom:2px;}
.sfb{background:rgba(108,99,255,.1);border:1px solid var(--accent);border-radius:7px;padding:9px 11px;font-size:.79rem;margin-bottom:13px;display:none;}
.ma{display:flex;gap:9px;margin-top:16px;}
.ma button{flex:1;}
.bc{background:#1e2235;color:var(--muted);}
.divider{height:1px;background:var(--border);margin:15px 0;}
.stitle{font-size:.7rem;color:var(--muted);text-transform:uppercase;letter-spacing:.8px;margin-bottom:11px;}
.row2{display:grid;grid-template-columns:1fr 1fr;gap:11px;}
.sip-panel{background:var(--card2);border:1px solid var(--border);border-radius:8px;padding:13px;}
.sip-row{display:grid;grid-template-columns:100px 80px 72px 85px 44px;gap:6px;font-size:.74rem;padding:6px 0;border-bottom:1px solid var(--border);align-items:center;}
.sip-row:last-child{border-bottom:none;}
.sip-head{color:var(--muted);font-size:.66rem;font-weight:600;}
.auto-tag{font-size:.6rem;background:rgba(0,200,150,.12);color:var(--green);padding:1px 5px;border-radius:4px;margin-left:3px;}
.toast{position:fixed;bottom:18px;right:18px;background:var(--green);color:#000;padding:10px 16px;border-radius:9px;font-weight:600;font-size:.81rem;opacity:0;transition:opacity .3s;z-index:999;}
.toast.show{opacity:1;}
.spin{display:inline-block;width:12px;height:12px;border:2px solid transparent;border-top-color:currentColor;border-radius:50%;animation:sp .6s linear infinite;vertical-align:middle;margin-right:4px;}
@keyframes sp{to{transform:rotate(360deg)}}
.empty{text-align:center;padding:50px;color:var(--muted);}
.sinfo{font-size:.71rem;color:var(--muted);padding:6px 11px;background:var(--card2);border-radius:7px;border:1px solid var(--border);}
.loading{text-align:center;padding:40px;color:var(--muted);font-size:.85rem;}
</style>
</head>
<body>
<header>
  <h1>📈 MF Portfolio Tracker</h1>
  <div class="hright">
    <span id="lastRef">NAV not refreshed yet</span>
    <div class="sinfo">⏰ Auto NAV 6:30PM · Auto SIP 9:00AM · Keep-alive every 10min</div>
    <a href="/logout"><button class="logout">Logout</button></a>
  </div>
</header>
<div class="wrap">
  <div class="summary">
    <div class="sc"><label>Total Invested</label><div class="v" id="sInv">₹0</div></div>
    <div class="sc"><label>Lumpsum</label><div class="v" id="sLs">₹0</div></div>
    <div class="sc"><label>SIP Total</label><div class="v" id="sSip">₹0</div></div>
    <div class="sc"><label>Current Value</label><div class="v" id="sCur">₹0</div></div>
    <div class="sc"><label>P&amp;L (₹)</label><div class="v" id="sPL">₹0</div></div>
    <div class="sc"><label>Return %</label><div class="v" id="sPct">0%</div></div>
  </div>
  <div class="toolbar">
    <button class="bp" onclick="openAddModal()">+ Add Fund</button>
    <button class="br" onclick="doRefresh()" id="refBtn">🔄 Refresh NAV Now</button>
  </div>
  <div class="tw">
    <table>
      <thead>
        <tr>
          <th rowspan="2">Fund</th>
          <th colspan="3" style="text-align:center;border-left:2px solid var(--border)">Lumpsum</th>
          <th colspan="4" style="text-align:center;border-left:2px solid var(--border)">SIP (Latest)</th>
          <th colspan="4" style="text-align:center;border-left:2px solid var(--border)">Portfolio Total</th>
          <th rowspan="2">Actions</th>
        </tr>
        <tr>
          <th class="sep">Units</th><th>Avg NAV</th><th>Invested</th>
          <th class="sep">Date</th><th>NAV</th><th>Units</th><th>Invested</th>
          <th class="sep">Curr NAV</th><th>Total Units</th><th>Curr Value</th><th>P&amp;L</th>
        </tr>
      </thead>
      <tbody id="tb"><tr><td colspan="14" class="loading">Loading portfolio...</td></tr></tbody>
    </table>
  </div>
</div>

<!-- FUND MODAL -->
<div class="mb" id="fundModal">
<div class="modal">
  <h2 id="mTitle">Add Mutual Fund</h2>
  <input type="hidden" id="editId">
  <div class="fg" id="searchGrp">
    <label>Search Fund Name</label>
    <div class="sw">
      <input type="text" id="fsearch" placeholder="Type min 3 chars..." autocomplete="off">
      <div id="sr"></div>
    </div>
  </div>
  <div class="sfb" id="sfbox"><div id="sfname"></div><div style="font-size:.67rem;color:var(--accent);margin-top:2px" id="sfcode"></div></div>
  <input type="hidden" id="scode"><input type="hidden" id="sname">
  <div class="divider"></div>
  <div class="stitle">📦 Lumpsum / Existing Holdings</div>
  <div class="row2">
    <div class="fg"><label>Total Units Held</label><input type="number" id="lsUnits" placeholder="e.g. 245.678" step="0.001" min="0"></div>
    <div class="fg"><label>Avg Buying NAV (₹)</label><input type="number" id="lsNav" placeholder="e.g. 312.45" step="0.01" min="0"></div>
  </div>
  <div class="divider"></div>
  <div class="stitle">🔄 SIP Configuration</div>
  <div class="row2">
    <div class="fg"><label>SIP Amount/Month (₹) — 0 if stopped</label><input type="number" id="sipAmt" min="0" value="0"></div>
    <div class="fg"><label>SIP Day of Month — 0 if stopped</label><input type="number" id="sipDay" min="0" max="28" value="0"></div>
  </div>
  <div class="ma">
    <button class="bc" onclick="closeFundModal()">Cancel</button>
    <button class="bp" onclick="saveFund()" id="saveBtn">Save Fund</button>
  </div>
</div>
</div>

<!-- SIP LOG MODAL -->
<div class="mb" id="sipModal">
<div class="modal">
  <h2 id="sipModalTitle">SIP History</h2>
  <input type="hidden" id="sipFundId">
  <div class="sip-panel">
    <div class="sip-row sip-head"><span>Date</span><span>NAV (₹)</span><span>Units</span><span>Amount (₹)</span><span></span></div>
    <div id="sipLogRows"><div style="color:var(--muted);font-size:.79rem;padding:8px 0">Loading...</div></div>
  </div>
  <div class="divider"></div>
  <div class="stitle">+ Backfill / Add SIP Entry</div>
  <div class="row2">
    <div class="fg"><label>SIP Date</label><input type="date" id="mSipDate"></div>
    <div class="fg"><label>NAV on that date (₹)</label><input type="number" id="mSipNav" step="0.01" min="0"></div>
  </div>
  <div class="row2">
    <div class="fg"><label>Amount (₹)</label><input type="number" id="mSipAmt" step="1" min="0"></div>
    <div class="fg"><label>Units (blank = auto)</label><input type="number" id="mSipUnits" step="0.001" min="0" placeholder="auto = amt÷nav"></div>
  </div>
  <div class="ma">
    <button class="bc" onclick="closeSipModal()">Close</button>
    <button class="bp" onclick="addManualSip()">Add Entry</button>
  </div>
</div>
</div>

<div class="toast" id="toast"></div>
<script>
const fmt=n=>Number(n).toLocaleString('en-IN',{minimumFractionDigits:2,maximumFractionDigits:2});
const fmtU=n=>Number(n).toFixed(4);
let searchT=null;

document.getElementById('fsearch').addEventListener('input',function(){
  clearTimeout(searchT);const q=this.value.trim();
  if(q.length<3){document.getElementById('sr').style.display='none';return;}
  searchT=setTimeout(()=>doSearch(q),400);
});
async function doSearch(q){
  const box=document.getElementById('sr');
  box.innerHTML='<div class="sri">Searching...</div>';box.style.display='block';
  try{
    const r=await fetch('/api/search?q='+encodeURIComponent(q));
    const d=await r.json();
    if(!d.length){box.innerHTML='<div class="sri">No results found</div>';return;}
    box.innerHTML=d.map(x=>`<div class="sri" onclick="selFund('${x.code}',\`${x.name.replace(/`/g,"'")}\`)"><div class="sc2">${x.code}</div>${x.name}</div>`).join('');
  }catch{box.innerHTML='<div class="sri">Search error</div>';}
}
function selFund(code,name){
  document.getElementById('scode').value=code;document.getElementById('sname').value=name;
  document.getElementById('sfname').textContent=name;document.getElementById('sfcode').textContent='Code: '+code;
  document.getElementById('sfbox').style.display='block';
  document.getElementById('fsearch').value='';document.getElementById('sr').style.display='none';
}
document.addEventListener('click',e=>{if(!e.target.closest('.sw'))document.getElementById('sr').style.display='none';});

function openAddModal(){
  document.getElementById('mTitle').textContent='Add Mutual Fund';
  document.getElementById('editId').value='';
  ['scode','sname','lsUnits','lsNav'].forEach(id=>document.getElementById(id).value='');
  document.getElementById('sipAmt').value=0;document.getElementById('sipDay').value=0;
  document.getElementById('sfbox').style.display='none';
  document.getElementById('searchGrp').style.display='block';
  document.getElementById('fundModal').classList.add('active');
}
function openEditModal(f){
  document.getElementById('mTitle').textContent='Edit Fund';
  document.getElementById('editId').value=f.id;
  document.getElementById('scode').value=f.scheme_code;document.getElementById('sname').value=f.fund_name;
  document.getElementById('lsUnits').value=f.ls_units;document.getElementById('lsNav').value=f.ls_avg_nav;
  document.getElementById('sipAmt').value=f.sip_amount;document.getElementById('sipDay').value=f.sip_day;
  document.getElementById('sfname').textContent=f.fund_name;document.getElementById('sfcode').textContent='Code: '+f.scheme_code;
  document.getElementById('sfbox').style.display='block';document.getElementById('searchGrp').style.display='none';
  document.getElementById('fundModal').classList.add('active');
}
function closeFundModal(){document.getElementById('fundModal').classList.remove('active');}

async function saveFund(){
  const code=document.getElementById('scode').value;
  const lsU=document.getElementById('lsUnits').value;
  const lsN=document.getElementById('lsNav').value;
  if(!code||lsU===''||lsN===''){showToast('Fill all required fields',true);return;}
  const btn=document.getElementById('saveBtn');
  btn.textContent='Saving...';btn.disabled=true;
  const payload={scheme_code:code,fund_name:document.getElementById('sname').value,
    ls_units:lsU,ls_avg_nav:lsN,
    sip_amount:document.getElementById('sipAmt').value||0,
    sip_day:document.getElementById('sipDay').value||0};
  const id=document.getElementById('editId').value;
  try{
    const res=await fetch(id?'/api/funds/'+id:'/api/funds',
      {method:id?'PUT':'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    const d=await res.json();
    if(d.error){showToast(d.error,true);return;}
    closeFundModal();loadFunds();showToast(id?'Fund updated!':'Fund added!');
  }finally{btn.textContent='Save Fund';btn.disabled=false;}
}
async function deleteFund(id,name){
  if(!confirm('Remove "'+name+'"?'))return;
  await fetch('/api/funds/'+id,{method:'DELETE'});
  loadFunds();showToast('Fund removed');
}

async function openSipModal(fid,fname){
  document.getElementById('sipModalTitle').textContent='SIP History — '+fname;
  document.getElementById('sipFundId').value=fid;
  ['mSipDate','mSipNav','mSipAmt','mSipUnits'].forEach(id=>document.getElementById(id).value='');
  await loadSipLog(fid);
  document.getElementById('sipModal').classList.add('active');
}
function closeSipModal(){document.getElementById('sipModal').classList.remove('active');loadFunds();}
async function loadSipLog(fid){
  const res=await fetch('/api/funds/'+fid+'/sip');
  const rows=await res.json();
  const box=document.getElementById('sipLogRows');
  if(!rows.length){box.innerHTML='<div style="color:var(--muted);font-size:.79rem;padding:8px 0">No SIP entries yet.</div>';return;}
  box.innerHTML=rows.map(r=>`
    <div class="sip-row">
      <span>${r.sip_date}${r.auto_booked?'<span class="auto-tag">auto</span>':''}</span>
      <span>₹${parseFloat(r.nav_on_date).toFixed(2)}</span>
      <span>${parseFloat(r.units_bought).toFixed(4)}</span>
      <span>₹${fmt(r.amount)}</span>
      <span><button class="bd" onclick="delSip(${fid},${r.id})">✕</button></span>
    </div>`).join('');
}
async function addManualSip(){
  const fid=document.getElementById('sipFundId').value;
  const sipDate=document.getElementById('mSipDate').value;
  const nav=parseFloat(document.getElementById('mSipNav').value);
  const amt=parseFloat(document.getElementById('mSipAmt').value);
  const unitsInput=document.getElementById('mSipUnits').value;
  if(!sipDate||!nav||!amt){showToast('Fill Date, NAV and Amount',true);return;}
  const units=unitsInput?parseFloat(unitsInput):parseFloat((amt/nav).toFixed(4));
  const res=await fetch('/api/funds/'+fid+'/sip',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({sip_date:sipDate,nav_on_date:nav,units_bought:units,amount:amt})});
  const d=await res.json();
  if(d.error){showToast(d.error,true);return;}
  await loadSipLog(fid);showToast('SIP entry added!');
}
async function delSip(fid,sid){
  if(!confirm('Delete this SIP entry?'))return;
  await fetch('/api/funds/'+fid+'/sip/'+sid,{method:'DELETE'});
  await loadSipLog(fid);showToast('Entry deleted');
}

async function loadFunds(){
  try{
    const res=await fetch('/api/funds');
    const funds=await res.json();
    if(funds.error){document.getElementById('tb').innerHTML='<tr><td colspan="14" class="empty">Error: '+funds.error+'</td></tr>';return;}
    const tb=document.getElementById('tb');
    if(!funds.length){tb.innerHTML='<tr><td colspan="14" class="empty">No funds yet. Click "+ Add Fund"</td></tr>';updSummary([]);return;}
    tb.innerHTML=funds.map(f=>{
      const pc=f.pl>=0?'green':'red';
      const sipBadge=f.sip_active
        ?`<span class="badge bon">SIP ₹${fmt(f.sip_amount)}/mo · Day ${f.sip_day}</span>`
        :`<span class="badge boff">SIP Stopped</span>`;
      const lastSip=f.sip_log&&f.sip_log.length?f.sip_log[f.sip_log.length-1]:null;
      return `<tr>
        <td><div class="fn">${f.fund_name}</div>${sipBadge}
            <div class="sub">${f.sip_count} SIP(s) · ${fmtU(f.sip_units)} units</div></td>
        <td class="sep">${fmtU(f.ls_units)}</td>
        <td>₹${f.ls_avg_nav.toFixed(2)}</td>
        <td>₹${fmt(f.ls_invested)}</td>
        <td class="sep">${lastSip?lastSip.sip_date:'—'}</td>
        <td>${lastSip?'₹'+parseFloat(lastSip.nav_on_date).toFixed(2):'—'}</td>
        <td>${lastSip?parseFloat(lastSip.units_bought).toFixed(4):'—'}</td>
        <td>${lastSip?'₹'+fmt(f.sip_invested):'—'}</td>
        <td class="sep">₹${f.current_nav?parseFloat(f.current_nav).toFixed(2):'—'}<div class="sub">${f.nav_date||''}</div></td>
        <td>${fmtU(f.total_units)}</td>
        <td>₹${fmt(f.current_value)}</td>
        <td class="${pc}">${f.pl>=0?'+':''}₹${fmt(f.pl)}<div class="sub ${pc}">${f.pl>=0?'+':''}${f.pl_pct}%</div></td>
        <td><div class="acts">
          <button class="bs" onclick='openSipModal(${f.id},\`${f.fund_name.replace(/`/g,"'")}\`)'>SIP Log</button>
          <button class="be" onclick='openEditModal(${JSON.stringify(f).replace(/'/g,"&#39;")})'>Edit</button>
          <button class="bd" onclick="deleteFund(${f.id},\`${f.fund_name.replace(/`/g,"'")}\`)">✕</button>
        </div></td>
      </tr>`;
    }).join('');
    updSummary(funds);
  }catch(e){document.getElementById('tb').innerHTML='<tr><td colspan="14" class="empty">Failed to load. Check Google Sheet config.</td></tr>';}
}
function updSummary(funds){
  const inv=funds.reduce((s,f)=>s+f.total_invested,0);
  const ls=funds.reduce((s,f)=>s+f.ls_invested,0);
  const sip=funds.reduce((s,f)=>s+f.sip_invested,0);
  const cur=funds.reduce((s,f)=>s+f.current_value,0);
  const pl=cur-inv;const pct=inv?pl/inv*100:0;
  document.getElementById('sInv').textContent='₹'+fmt(inv);
  document.getElementById('sLs').textContent='₹'+fmt(ls);
  document.getElementById('sSip').textContent='₹'+fmt(sip);
  document.getElementById('sCur').textContent='₹'+fmt(cur);
  const pe=document.getElementById('sPL'),pce=document.getElementById('sPct');
  pe.textContent=(pl>=0?'+':'')+'₹'+fmt(pl);pe.className='v '+(pl>=0?'green':'red');
  pce.textContent=(pct>=0?'+':'')+pct.toFixed(2)+'%';pce.className='v '+(pct>=0?'green':'red');
}
async function doRefresh(){
  const btn=document.getElementById('refBtn');
  btn.innerHTML='<span class="spin"></span>Refreshing...';btn.disabled=true;
  try{
    const r=await fetch('/api/refresh',{method:'POST'});
    const d=await r.json();
    document.getElementById('lastRef').textContent='Updated: '+d.refreshed_at;
    await loadFunds();showToast('NAV refreshed!');
  }finally{btn.innerHTML='🔄 Refresh NAV Now';btn.disabled=false;}
}
function showToast(msg,err=false){
  const t=document.getElementById('toast');
  t.textContent=msg;t.style.background=err?'var(--red)':'var(--green)';
  t.style.color=err?'#fff':'#000';t.classList.add('show');
  setTimeout(()=>t.classList.remove('show'),3000);
}
loadFunds();
</script>
</body></html>"""

# ── SCHEDULER ─────────────────────────────────────────────────────────────────
scheduler = BackgroundScheduler(timezone="Asia/Kolkata")
scheduler.add_job(refresh_all_navs, 'cron', hour=18, minute=30)
scheduler.add_job(run_sip_booking,  'cron', hour=9,  minute=0)
scheduler.start()

init_sheets()
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, debug=False)