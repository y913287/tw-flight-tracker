import json
import os
import time
from datetime import datetime, timedelta, timezone
import requests

CLIENT_ID = os.environ["TDX_CLIENT_ID"].strip()
CLIENT_SECRET = os.environ["TDX_CLIENT_SECRET"].strip()
AIRPORTS = ["KHH", "TNN", "RMQ", "TPE", "TSA"]

# 台灣國內線機場代碼（用於過濾並剔除所有國內航班，僅保留國際及兩岸航線）
DOMESTIC_AIRPORTS = {
    "TPE", "TSA", "KHH", "RMQ", "TNN", "CYI",
    "MZG", "KNH", "LZN", "MFK", "TTT", "HUN",
    "GNI", "KYD", "CMJ", "WOT", "PIF", "HCN",
}

# 台灣籍航空（自台灣出發時通常為實際執飛方）
TW_CARRIERS = {"CI", "BR", "JX", "IT", "AE", "B7"}

# 目的地國籍主要航空對應（輔助判斷執飛方）
REGION_CARRIERS = {
    "JP": {"JL", "NH", "MM", "GK", "BC", "7G", "HD"},
    "KR": {"KE", "OZ", "TW", "LJ", "7C", "ZE", "BX", "RS", "YP"},
    "CN": {"HK", "CX", "UO", "HX", "NX", "CA", "MU", "CZ", "MF", "ZH", "HO", "FM", "HU"},
    "SEA": {"SQ", "TR", "TG", "FD", "SL", "VZ", "VN", "VJ", "QH", "PR", "5J", "Z2", "MH", "AK", "D7", "OD", "GA", "ID", "BI"},
}


def get_operating_score(f):
    """計算航班為『實際執飛主班次』的信心分數，分數最高者保留為主列"""
    airline = (f.get("airline") or "").strip()
    flight_no = (f.get("flight_no") or "").strip()
    op_airline = (f.get("op_airline") or "").strip()

    score = 0
    if op_airline:
        if op_airline == airline:
            score += 200
        else:
            score -= 200

    if airline in TW_CARRIERS:
        score += 60

    for carriers in REGION_CARRIERS.values():
        if airline in carriers:
            score += 35
            break

    digits = "".join(ch for ch in flight_no if ch.isdigit())
    if 1 <= len(digits) <= 3:
        score += 25

    return score


def deduplicate_flights(flights):
    """將同目的地、同表定時間（且登機門不衝突）的共用班號合併，僅保留實際執飛主班次"""
    groups = []
    for f in flights:
        placed = False
        for g in groups:
            rep = g[0]
            same_dest = f["destination"] == rep["destination"]
            same_time = f["schedule_time"] == rep["schedule_time"]
            gate_a = (f.get("gate") or "").strip()
            gate_b = (rep.get("gate") or "").strip()
            gate_compatible = (not gate_a) or (not gate_b) or (gate_a == gate_b)

            if same_dest and same_time and gate_compatible:
                g.append(f)
                placed = True
                break
        if not placed:
            groups.append([f])

    deduped = []
    for g in groups:
        g.sort(key=get_operating_score, reverse=True)
        primary = dict(g[0])
        codeshares = sorted({
            item["flight_no"]
            for item in g[1:]
            if item["flight_no"] and item["flight_no"] != primary["flight_no"]
        })
        primary["codeshares"] = codeshares
        primary.pop("op_airline", None)
        deduped.append(primary)

    deduped.sort(key=lambda x: x["schedule_time"] or "")
    return deduped


def parse_fids(f):
    return {
        "flight_no": f"{f.get('AirlineID', '')}{f.get('FlightNumber', '')}",
        "airline": f.get("AirlineID", ""),
        "op_airline": f.get("OperatingAirlineID", ""),
        "destination": f.get("ArrivalAirportID", ""),
        "schedule_time": f.get("ScheduleDepartureTime", ""),
        "estimated_time": f.get("EstimatedDepartureTime", ""),
        "actual_time": f.get("ActualDepartureTime", ""),
        "status": f.get("DepartureRemark", ""),
        "terminal": f.get("Terminal", ""),
        "gate": f.get("Gate", ""),
    }


def fetch_with_retry(url, headers, label):
    for attempt in range(3):
        res = requests.get(url, headers=headers, timeout=25)
        if res.status_code == 429:
            print(f"   [{label}] 遇到 429 頻率限制，等待 10 秒後進行第 {attempt + 1} 次重試...", flush=True)
            time.sleep(10)
            continue
        return res
    return res


print("1. 正在向 TDX 取得存取權杖 (Token)...", flush=True)
auth_url = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
auth_res = requests.post(
    auth_url,
    data={
        "grant_type": "client_credentials",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    },
    headers={"User-Agent": "Mozilla/5.0"},
    timeout=15,
)
if not auth_res.ok:
    print("TDX 驗證失敗原因：", auth_res.status_code, auth_res.text, flush=True)
    auth_res.raise_for_status()

token = auth_res.json()["access_token"]
headers = {
    "authorization": f"Bearer {token}",
    "User-Agent": "Mozilla/5.0",
}

tw_tz = timezone(timedelta(hours=8))
now_tw = datetime.now(tw_tz)
today_str = now_tw.strftime("%Y-%m-%d")

all_data = {
    "updated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
    "live": {code: [] for code in AIRPORTS},
    "routes": {code: {} for code in AIRPORTS},
}

# 2. 抓取當日即時離站動態（僅保留國際及兩岸航線，並排除共用班號）
print("2. 正在抓取五大機場當日【國際線】即時離站動態 (FIDS)...", flush=True)
fids_url = "https://tdx.transportdata.tw/api/basic/v2/Air/FIDS/Airport/Departure?$format=JSON"
fids_res = fetch_with_retry(fids_url, headers, "FIDS")

if fids_res.ok:
    raw_by_airport = {code: [] for code in AIRPORTS}
    for f in fids_res.json():
        dep = f.get("DepartureAirportID", "")
        dest = f.get("ArrivalAirportID", "")
        if dep in raw_by_airport and dest and dest not in DOMESTIC_AIRPORTS:
            raw_by_airport[dep].append(parse_fids(f))

    for code in AIRPORTS:
        before_cnt = len(raw_by_airport[code])
        cleaned = deduplicate_flights(raw_by_airport[code])
        all_data["live"][code] = cleaned
        print(f"   - {code} 國際即時動態：原始 {before_cnt} 筆 -> 排除共掛後 {len(cleaned)} 筆", flush=True)
else:
    print(f"   FIDS 抓取失敗 ({fids_res.status_code})，跳過即時動態", flush=True)

time.sleep(3)

# 3. 僅抓取【國際定期航班表】，整理五大機場可飛往的海外航點
print("3. 正在抓取【國際定期航班表】(排除國內線)...", flush=True)
intl_schedule_url = "https://tdx.transportdata.tw/api/basic/v2/Air/Schedule/International?$format=JSON"
raw_schedules = {code: [] for code in AIRPORTS}

s_res = fetch_with_retry(intl_schedule_url, headers, "國際定期班表")
if s_res.ok:
    for item in s_res.json():
        dep = item.get("DepartureAirportID", "")
        dest = item.get("ArrivalAirportID", "")
        if dep not in raw_schedules or not dest or dest in DOMESTIC_AIRPORTS:
            continue

        end_date = item.get("ScheduleEndDate", "")
        if end_date and end_date < today_str:
            continue

        days = []
        day_keys = [
            ("Monday", "一"), ("Tuesday", "二"), ("Wednesday", "三"),
            ("Thursday", "四"), ("Friday", "五"), ("Saturday", "六"), ("Sunday", "日"),
        ]
        for eng, zh in day_keys:
            if item.get(eng):
                days.append(zh)

        raw_schedules[dep].append({
            "flight_no": f"{item.get('AirlineID', '')}{item.get('FlightNumber', '')}",
            "airline": item.get("AirlineID", ""),
            "op_airline": item.get("OperatingAirlineID", ""),
            "destination": dest,
            "schedule_time": item.get("DepartureTime", ""),
            "arrival_time": item.get("ArrivalTime", ""),
            "days": days,
            "gate": "",
        })
    print("   - 國際定期班表讀取完成", flush=True)
else:
    print(f"   - 國際定期班表回傳 {s_res.status_code}", flush=True)

for code in AIRPORTS:
    # 若某機場（如台南）定期班表暫無資料，則從當日國際 FIDS 動態補齊航線結構
    source_list = raw_schedules[code] if raw_schedules[code] else all_data["live"][code]
    deduped_sched = deduplicate_flights(source_list)

    dest_map = {}
    for item in deduped_sched:
        dest = item["destination"]
        if not dest or dest in DOMESTIC_AIRPORTS:
            continue
        dest_map.setdefault(dest, []).append({
            "flight_no": item["flight_no"],
            "airline": item["airline"],
            "departure_time": item["schedule_time"],
            "arrival_time": item.get("arrival_time", ""),
            "days": item.get("days", []),
            "codeshares": item.get("codeshares", []),
        })

    all_data["routes"][code] = dest_map
    print(f"   - {code} 國際直飛航點：共 {len(dest_map)} 個目的地", flush=True)

os.makedirs("public", exist_ok=True)
with open("public/flights.json", "w", encoding="utf-8") as f:
    json.dump(all_data, f, ensure_ascii=False, indent=2)

print("4. 完成！已成功更新 public/flights.json（僅含國際航線）", flush=True)
