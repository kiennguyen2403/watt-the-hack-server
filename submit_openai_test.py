import asyncio
import io
import zipfile
import httpx
import uuid
import time
import os
import json

GATEWAY = os.environ.get("GATEWAY", "http://34.129.156.145")
HOST_HEADER = os.environ.get("HOST_HEADER", "eval.eliascorp.org")
TEAM_ID = "00000000-0000-0000-0000-000000000001"
TEAM_TOKEN = "test-token-123"

# We will create a controller that tries to import openai and make a network request
CONTROLLER_CODE = """
import openai
import os
import json

def controller(state: dict):
    # Try to make a network request to OpenAI
    try:
        # We don't have a real key, but we want to see if network works
        # If network works, this will raise AuthenticationError (401)
        # If network is blocked, this will raise APITimeoutError or APIConnectionError
        client = openai.OpenAI(api_key="sk-dummy-key-123")
        try:
            client.models.list(timeout=5.0)
            network_status = "SUCCESS"
        except openai.AuthenticationError as e:
            network_status = f"401_UNAUTHORIZED (Network OK!): {e}"
        except Exception as e:
            network_status = f"ERROR: {type(e).__name__}: {e}"
    except Exception as e:
        network_status = f"FATAL_IMPORT_OR_INIT_ERROR: {e}"
        
    # We deliberately raise an exception to print the network status in the evaluation logs
    # or we can just return it in a way that breaks evaluation to easily read it.
    raise RuntimeError(f"TEST_RESULTS: {network_status}")

"""

async def main():
    print("Building ZIP...")
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("requirements.txt", "openai==1.14.0\nhttpx==0.27.0\n")
        zf.writestr("strategy.py", CONTROLLER_CODE)
        zf.writestr("metadata.json", json.dumps({
            "strategy_name": "openai-test",
            "entrypoint": "strategy.py",
            "function_name": "controller",
            "gpu_required": False,
            "scenario_id": "duck_curve",
        }))
    zip_bytes = zip_buf.getvalue()

    boundary = "----StressBoundary" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="team_id"\r\n\r\n{TEAM_ID}\r\n'
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="submission.zip"\r\n'
        f"Content-Type: application/zip\r\n\r\n"
    ).encode() + zip_bytes + f"\r\n--{boundary}--\r\n".encode()

    headers = {
        "X-Team-Token": TEAM_TOKEN,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Host": HOST_HEADER
    }

    print("Submitting...")
    async with httpx.AsyncClient() as client:
        resp = await client.post(f"{GATEWAY}/submissions", content=body, headers=headers, timeout=10.0)
        print("POST Status:", resp.status_code)
        
        if resp.status_code not in (200, 201, 202):
            print("Failed to submit:", resp.text)
            return

        data = resp.json()
        sub_id = data["submission_id"]
        print(f"Submission ID: {sub_id}")

        print("Polling status...")
        for _ in range(60):
            await asyncio.sleep(2)
            r = await client.get(f"{GATEWAY}/submissions/{sub_id}", headers={"X-Team-Token": TEAM_TOKEN, "Host": HOST_HEADER})
            if r.status_code == 200:
                sdata = r.json()
                status = sdata.get("status")
                print(f"Status: {status}")
                if status in ("COMPLETED", "VALIDATION_FAILED", "BUILD_FAILED", "EVAL_FAILED", "TIMEOUT", "DISQUALIFIED"):
                    print("Terminal status reached.")
                    print("Message:", sdata.get("status_message"))
                    break

if __name__ == "__main__":
    asyncio.run(main())
