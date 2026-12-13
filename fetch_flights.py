import json
import os
import time
from datetime import datetime, timedelta, timezone
import requests

CLIENT_ID = os.environ["TDX_CLIENT_ID"].strip()
CLIENT_SECRET = os.environ["TDX_CLIENT_SECRET"].strip()
AIRPORTS = ["KHH", "RMQ", "TPE", "TSA"]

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
    # 1. TDX 若明確提供 OperatingAirlineID，直接作為最高依據
    if op_airline:
        if op_airline == airline:
            score += 200
        else:
            score -= 200

    # 2. 台灣出發班機，本土航空優先於外籍共掛
    if airline in TW_CARRIERS:
        score += 60

    # 3. 目的地常見直飛航空加分（排除美加歐等純轉機共掛）
    for carriers in REGION_CARRIERS.values():
        if airline in carriers:
            score += 35
            break

    # 4. 數字部分為 1~3 碼通常是主飛班號（如 BR108）；4 碼多為共掛班號（如 AC6547）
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
            # 若兩筆都有登機門且不同，代表是兩架不同飛機；否則視為同一架飛機的共掛班號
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
        # 依執飛分數由高到低排序，第一筆即為實際執飛航班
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

# 2. 抓取當日即時離站動態並排除共用班號
print("2. 正在抓取當日即時離站動態 (FIDS)...", flush=True)
fids_url = "https://tdx.transportdata.tw/api/basic/v2/Air/FIDS/Airport/Departure?$format=JSON"
fids_res = fetch_with_retry(fids_url, headers, "FIDS")

if fids_res.ok:
    raw_by_airport = {code: [] for code in AIRPORTS}
    for f in fids_res.json():
        dep = f.get("DepartureAirportID", "")
        if dep in raw_by_airport:
            raw_by_airport[dep].append(parse_fids(f))

    for code in AIRPORTS:
        before_cnt = len(raw_by_airport[code])
        cleaned = deduplicate_flights(raw_by_airport[code])
        all_data["live"][code] = cleaned
        print(f"   - {code} 即時動態：原始 {before_cnt} 筆 -> 排除共掛後 {len(cleaned)} 筆", flush=True)
else:
    print(f"   FIDS 抓取失敗 ({fids_res.status_code})，跳過即時動態", flush=True)

time.sleep(3)

# 3. 抓取定期航班表，整理『有飛哪些目的地與每週班次』
print("3. 正在抓取定期航班表 (國際 + 國內航線總覽)...", flush=True)
schedule_urls = [
    ("國際定期班表", "https://tdx.transportdata.tw/api/basic/v2/Air/Schedule/International?$format=JSON"),
    ("國內定期班表", "https://tdx.transportdata.tw/api/basic/v2/Air/Schedule/Domestic?$format=JSON"),
]

raw_schedules = {code: [] for code in AIRPORTS}
for label, s_url in schedule_urls:
    s_res = fetch_with_retry(s_url, headers, label)
    if s_res.ok:
        for item in s_res.json():
            dep = item.get("DepartureAirportID", "")
            if dep not in raw_schedules:
                continue
            # 過濾已過期的舊班表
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
                "destination": item.get("ArrivalAirportID", ""),
                "schedule_time": item.get("DepartureTime", ""),
                "arrival_time": item.get("ArrivalTime", ""),
                "days": days,
                "gate": "",
            })
        print(f"   - {label} 讀取完成", flush=True)
    else:
        print(f"   - {label} 回傳 {s_res.status_code}", flush=True)
    time.sleep(3)

# 整理每個機場的航線總表（依目的地分組並排除共用班號）
for code in AIRPORTS:
    # 若定期班表暫時無資料，自動用當日 FIDS 補齊航線結構
    source_list = raw_schedules[code] if raw_schedules[code] else all_data["live"][code]
    deduped_sched = deduplicate_flights(source_list)

    dest_map = {}
    for item in deduped_sched:
        dest = item["destination"]
        if not dest:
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
    print(f"   - {code} 可飛航點：共 {len(dest_map)} 個目的地", flush=True)

os.makedirs("public", exist_ok=True)
with open("public/flights.json", "w", encoding="utf-8") as f:
    json.dump(all_data, f, ensure_ascii=False, indent=2)

print("4. 完成！已成功更新 public/flights.json", flush=True)
