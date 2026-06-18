import asyncio, base64, httpx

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

        # Get all logs, sorted oldest first
        r_logs = await c.post(
            f'https://agentbase.api.vngcloud.vn/runtime/agent-runtimes/{RUNTIME_ID}/endpoints/{ENDPOINT_ID}/logs',
            headers=h, json={"from": 0, "limit": 500}, timeout=30)

        print(f'Logs status: {r_logs.status_code}')
        if r_logs.status_code != 200:
            print(r_logs.text[:500])
            return

        logs = r_logs.json()
        records = logs.get('logs', [])
        print(f'Total: {logs.get("totalCount", 0)} records, showing {len(records)}')

        # Sort by timestamp ascending
        records.sort(key=lambda r: r.get('timestamp', ''))

        # Print all logs
        for rec in records:
            ts = rec.get('timestamp', '')[:23]  # trim nanoseconds
            content = rec.get('content', '')
            print(f"{ts} | {content}")

asyncio.run(main())
