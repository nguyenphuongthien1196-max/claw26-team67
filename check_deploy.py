import asyncio, base64, httpx

CLIENT_ID = '39fa260b-40f5-49a7-a2ac-f3b26b164d0c'
CLIENT_SECRET = 'e75b68d8-b9f1-4284-b111-5cc3292c3608'
RUNTIME_ID = 'runtime-fba78324-994e-42f1-97c5-43373af3b452'
PROD_URL = 'https://endpoint-465232ac-e97d-48eb-b0c3-1b14f9ebc2d2.agentbase-runtime.aiplatform.vngcloud.vn'

async def main():
    creds = base64.b64encode(f'{CLIENT_ID}:{CLIENT_SECRET}'.encode()).decode()
    async with httpx.AsyncClient() as c:
        r = await c.post('https://iam.api.vngcloud.vn/accounts-api/v2/auth/token',
            headers={'Authorization': f'Basic {creds}', 'Content-Type': 'application/x-www-form-urlencoded'},
            data={'grant_type': 'client_credentials'}, timeout=30)
        token = r.json()['access_token']
        h = {'Authorization': f'Bearer {token}'}
        r2 = await c.get(f'https://agentbase.api.vngcloud.vn/runtime/agent-runtimes/{RUNTIME_ID}/endpoints', headers=h, timeout=15)
        for ep in r2.json().get('listData', []):
            print(f"Endpoint {ep['name']}: v{ep['version']} | {ep['status']} | {ep['currentReplicaCount']} replicas")

        # Test production
        r3 = await c.get(PROD_URL + '/', timeout=20)
        print(f'GET /: {r3.status_code}')
        r4 = await c.get(PROD_URL + '/ping', timeout=20)
        print(f'GET /ping: {r4.status_code} - {r4.text[:100]}')

asyncio.run(main())
