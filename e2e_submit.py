import asyncio
import io
import zipfile
import httpx

async def main():
    # 1. Create dummy submission in-memory
    print("Creating dummy submission ZIP...")
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("requirements.txt", "pandas==2.0.3\n")
        zf.writestr("controller.py", (
            "class Controller:\n"
            "    def act(self, obs):\n"
            "        return {'battery_charge': 0, 'diesel_gen': 0}\n"
        ))
    
    zip_bytes = zip_buf.getvalue()

    print("Submitting to Gateway...")
    async with httpx.AsyncClient() as client:
        # Assuming port-forward or local gateway on 8000
        # Gateway expects auth header: Authorization: Bearer <TEAM_TOKEN>
        headers = {"Authorization": "Bearer TEAM_TEST_TOKEN"}
        
        # We need a team token in the DB for this to work, but we'll try it
        # You may need to create a test team in DB first
        files = {"file": ("submission.zip", zip_bytes, "application/zip")}
        
        try:
            resp = await client.post("http://localhost:8000/api/v1/submit", headers=headers, files=files)
            print("Status:", resp.status_code)
            print("Response:", resp.text)
            
            if resp.status_code == 200:
                data = resp.json()
                sub_id = data["submission_id"]
                print(f"Success! Submission ID: {sub_id}")
                print("To check status, query the database or wait for evaluation.")
            else:
                print("Failed to submit. Ensure team token exists and gateway is running.")
                
        except httpx.ConnectError:
            print("Could not connect to Gateway at http://localhost:8000. Make sure it is running.")

if __name__ == "__main__":
    asyncio.run(main())
