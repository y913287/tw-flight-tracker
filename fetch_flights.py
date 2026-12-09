import json
import os
import time
from datetime import datetime, timedelta, timezone
import requests

CLIENT_ID = os.environ["TDX_CLIENT_ID"].strip()
CLIENT_SECRET = os.environ["TDX_CLIENT_SECRET"].strip()
AIRPORTS = ["KHH", "RMQ", "TPE", "TSA"]

# 1. 取得 TDX Access Token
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
    print("TDX 驗證失敗原因：", auth_res.status_code, auth_res.text)
    auth_res.raise_for_status()

token = auth_res.json()["access_token"]

headers = {
    "authorization": f"Bearer {token}",
    "User-Agent": "Mozilla/5.0",
}

# 2. 依序抓取四座機場當日離站航班（含 429 自動重試機制）
tw_tz = timezone(timedelta(hours=8))
all_data = {
    "updated_at": datetime.now(tw_tz).strftime("%Y-%m-%d %H:%M:%S"),
    "airports": {},
}

for code in AIRPORTS:
    url = f"https://tdx.transportdata.tw/api/basic/v2/Air/FIDS/Airport/Departure/{code}?$format=JSON"

    for attempt in range(3):
        res = requests.get(url, headers=headers, timeout=15)
        if res.status_code == 429:
            print(f"{code} 觸發頻率限制 (429)，等待 6 秒後進行第 {attempt + 1} 次重試...")
            time.sleep(6)
            continue
        break

    if not res.ok:
        print(f"抓取 {code} 失敗：", res.status_code, res.text)
        res.raise_for_status()

    flights = res.json()
    cleaned = []
    for f in flights:
        cleaned.append({
            "flight_no": f"{f.get('AirlineID', '')}{f.get('FlightNumber', '')}",
            "airline": f.get("AirlineID", ""),
            "destination": f.get("ArrivalAirportID", ""),
            "schedule_time": f.get("ScheduleDepartureTime", ""),
            "estimated_time": f.get("EstimatedDepartureTime", ""),
            "actual_time": f.get("ActualDepartureTime", ""),
            "status": f.get("DepartureRemark", ""),
            "terminal": f.get("Terminal", ""),
            "gate": f.get("Gate", ""),
        })

    cleaned.sort(key=lambda x: x["schedule_time"] or "")
    all_data["airports"][code] = cleaned
    print(f"成功抓取 {code}，共 {len(cleaned)} 筆航班")
    time.sleep(3)  # 拉長為間隔 3 秒，避開 TDX 頻率限制

# 3. 輸出成 JSON 檔案
os.makedirs("public", exist_ok=True)
with open("public/flights.json", "w", encoding="utf-8") as f:
    json.dump(all_data, f, ensure_ascii=False, indent=2)

print("Successfully updated public/flights.json")
