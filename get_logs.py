import asyncio, base64, json, httpx, time
from datetime import datetime, timezone

CLIENT_ID = '39fa260b-40f5-49a7-a2ac-f3b26b164d0c'
CLIENT_SECRET = 'e75b68d8-b9f1-4284-b111-5cc3292c3608'
RUNTIME_ID = 'runtime-fba78324-994e-42f1-97c5-43373af3b452'
ENDPOINT_ID = 'endpoint-465232ac-e97d-48eb-b0c3-1b14f9ebc2d2'

async def main():
    creds = base64.b64encode(f'{CLIENT_ID}:{CLIENT_SECRET}'.encode()).decode()
    async with httpx.AsyncClient() as c:
        r = await c.post('https://iam.api.vngcloud.vn/accounts-api/v2/auth/token',
            headers={'Authorization': f'Basic {creds}', 'Content-Type': 'application/x-www-form-urlencoded'},
            data={'grant_type': 'client_credentials'}, timeout=30)
        token = r.json()['access_token']
        h = {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'}

        # Check endpoint
        r_ep = await c.get(f'https://agentbase.api.vngcloud.vn/runtime/agent-runtimes/{RUNTIME_ID}/endpoints', headers=h, timeout=15)
        for ep in r_ep.json().get('listData', []):
            print(f"Endpoint: v{ep['version']} | {ep['status']} | {ep['currentReplicaCount']} replicas")

        # Try different timestamp formats for logs
        now_s = int(time.time())
        five_min_ago_s = now_s - 600
        now_iso = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        five_min_ago_iso = datetime.fromtimestamp(five_min_ago_s, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')

        for payload in [
            {"from": 0, "limit": 50},
            {"from": 0, "limit": 50, "fromTimestamp": str(five_min_ago_s), "toTimestamp": str(now_s)},
            {"from": 0, "limit": 50, "fromTimestamp": five_min_ago_iso, "toTimestamp": now_iso},
        ]:
            r_logs = await c.post(
                f'https://agentbase.api.vngcloud.vn/runtime/agent-runtimes/{RUNTIME_ID}/endpoints/{ENDPOINT_ID}/logs',
                headers=h, json=payload, timeout=15)
            print(f'\nLogs with {list(payload.keys())}: {r_logs.status_code}')
            if r_logs.status_code == 200:
                logs = r_logs.json()
                records = logs.get('logs', [])
                print(f'  Total: {logs.get("totalCount", 0)} records')
                for rec in records[-15:]:
                    print(f"  {rec.get('timestamp', '')} | {rec.get('content', '')[:200]}")
                break
            else:
                print(f'  Error: {r_logs.text[:200]}')

asyncio.run(main())
