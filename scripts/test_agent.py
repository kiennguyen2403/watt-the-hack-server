import io
import json
import requests
import zipfile
import time
import uuid

API_URL = 'http://34.129.156.145'

# We'll post to the live server
STRATEGY_CODE = '''
import os
from openai import OpenAI

class Strategy:
    def __init__(self):
        self.client = OpenAI(api_key=os.environ.get('OPENAI_API_KEY'))

    def plan(self, initial_state):
        briefing = "Maintain a high battery level to avoid blackouts."
        for event in initial_state.get('events', []):
            if event.get('type') == 'qualitative_briefing':
                briefing = event.get('message', event.get('text', briefing))
        prompt = f"""You are an intelligent grid battery controller. 
The scenario briefing is: '{briefing}'.
Return a single float between 0 and 1 representing your target battery State-Of-Charge (SOC).
Just output the float, nothing else."""
        try:
            response = self.client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                temperature=0
            )
            target_soc = float(response.choices[0].message.content.strip())
        except Exception as e:
            target_soc = 0.5
        return {"target_soc": target_soc}

    def step(self, state):
        target_soc = state.get("agent_plan", {}).get("target_soc", 0.5)
        current_soc = state.get("soc", 0.0)
        error = target_soc - current_soc
        flow_kw = -50.0 * error
        return {
            "battery_flow_kw": max(-50.0, min(50.0, flow_kw)),
            "emergency_generator": 0.0,
            "curtail_solar": 0.0,
            "fcas_reserve_kw": 0.0,
        }
# test bypass hash 4
'''

buf = io.BytesIO()
with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
    zf.writestr('strategy.py', STRATEGY_CODE)
    zf.writestr('requirements.txt', 'openai\npandas\nnumpy\n')
    zf.writestr('metadata.json', json.dumps({"entrypoint": "strategy.py", "class_name": "Strategy", "strategy_name": "Agentic Strategy", "llm_required": True}))
buf.seek(0)

print("Submitting Agentic Strategy...")
headers = {"X-Team-Token": "test-token", "Host": "eval.yourdomain.com", "X-Team-Id": f"test-team-{uuid.uuid4().hex[:8]}"}
resp = requests.post(f"{API_URL}/submissions", headers=headers, files={"file": ("test.zip", buf, "application/zip")}, data={"llm_required": "true", "scenario_id": "ai_grid_shock", "team_id": "00000000-0000-0000-0000-000000000001"})
if resp.status_code == 202:
    sub_id = resp.json()['submission_id']
    print(f"Submitted: {sub_id}")
    while True:
        s = requests.get(f"{API_URL}/submissions/{sub_id}", headers=headers).json()
        if s['status'] in ('COMPLETED', 'EVAL_FAILED', 'BUILD_FAILED', 'TIMEOUT'):
            print(f"Status: {s['status']}")
            if s['status'] != 'COMPLETED':
                print(requests.get(f"{API_URL}/submissions/{sub_id}/logs", headers=headers).text[-1000:])
            else:
                print("Score:", requests.get(f"{API_URL}/submissions/{sub_id}/score", headers=headers).json())
            break
        time.sleep(2)
else:
    print("Failed:", resp.text)
# Hash change 1
