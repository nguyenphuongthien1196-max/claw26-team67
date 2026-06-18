"""Patch runtime with the newly pushed image."""
import asyncio, base64, json
import httpx

CLIENT_ID = '39fa260b-40f5-49a7-a2ac-f3b26b164d0c'
CLIENT_SECRET = 'e75b68d8-b9f1-4284-b111-5cc3292c3608'
RUNTIME_ID = 'runtime-fba78324-994e-42f1-97c5-43373af3b452'
ENDPOINT_ID = 'endpoint-465232ac-e97d-48eb-b0c3-1b14f9ebc2d2'
NEW_IMAGE = "vcr.vngcloud.vn/111480-abp111762/fnb-vietnam-chatbot:v20260618fix4"

ENV_VARS = {
    "LLM_API_KEY": "vn-AUgfEgy51_se53-k49JG_8Vg3xQzwIbbdd2f1657694fd7bee72b44220134e28GLqV8bCUV8bT-Gjt4_rK7bmkX-q-sH",
    "LLM_BASE_URL": "https://maas-llm-aiplatform-hcm.api.vngcloud.vn/v1",
    "LLM_MODEL": "google/gemma-4-31b-it",
    "AGENT_ENDPOINT_URL": "https://endpoint-465232ac-e97d-48eb-b0c3-1b14f9ebc2d2.agentbase-runtime.aiplatform.vngcloud.vn",
    "UI_PORT": "3000",
    "MEMORY_ID": "memory-d9d04167-98e0-4649-a85f-10934e1fef52",
    "MEMORY_STRATEGY_ID": "ltms-4f0f8dc4-cd29-4d08-b5b7-c3976ce5d098",
    "GREENNODE_CLIENT_ID": "39fa260b-40f5-49a7-a2ac-f3b26b164d0c",
    "GREENNODE_CLIENT_SECRET": "e75b68d8-b9f1-4284-b111-5cc3292c3608",
}

async def main():
    creds = base64.b64encode(f'{CLIENT_ID}:{CLIENT_SECRET}'.encode()).decode()
    async with httpx.AsyncClient() as c:
        r = await c.post('https://iam.api.vngcloud.vn/accounts-api/v2/auth/token',
            headers={'Authorization': f'Basic {creds}', 'Content-Type': 'application/x-www-form-urlencoded'},
            data={'grant_type': 'client_credentials'}, timeout=30)
        token = r.json()['access_token']
        headers = {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'}

        # PATCH runtime with new image
        patch_body = {
            "imageUrl": NEW_IMAGE,
            "imageAuth": {
                "enabled": True,
                "useAgentBaseRegistryCredentials": True,
                "username": "111480-gui111762",
            },
            "description": "",
            "command": [],
            "args": [],
            "environmentVariables": ENV_VARS,
            "flavorId": "runtime-s2-general-2x4",
            "autoscaling": {
                "minReplicas": 1,
                "maxReplicas": 1,
                "cpuUtilization": 50,
                "memoryUtilization": 50,
            },
        }
        r2 = await c.patch(
            f'https://agentbase.api.vngcloud.vn/runtime/agent-runtimes/{RUNTIME_ID}',
            headers=headers, json=patch_body, timeout=30)
        print(f'PATCH runtime: {r2.status_code}')
        if r2.status_code not in (200, 201):
            print(r2.text)
            return

        # Get new version number
        r_ver = await c.get(
            f'https://agentbase.api.vngcloud.vn/runtime/agent-runtimes/{RUNTIME_ID}/versions',
            headers=headers, timeout=15)
        versions = r_ver.json().get('listData', [])
        new_version = max(v['version'] for v in versions) if versions else None
        print(f'New version: {new_version}')

        # Check endpoint
        r_ep = await c.get(
            f'https://agentbase.api.vngcloud.vn/runtime/agent-runtimes/{RUNTIME_ID}/endpoints',
            headers=headers, timeout=15)
        endpoints = r_ep.json().get('listData', [])
        for ep in endpoints:
            print(f"Endpoint: {ep.get('name')} | version={ep.get('version')} | status={ep.get('status')} | replicas={ep.get('currentReplicaCount')}")

        print(f'\nDeployed: {NEW_IMAGE}')
        print(f'Production URL: https://endpoint-465232ac-e97d-48eb-b0c3-1b14f9ebc2d2.agentbase-runtime.aiplatform.vngcloud.vn')

asyncio.run(main())
