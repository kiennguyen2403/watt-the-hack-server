#!/usr/bin/env python3
"""
extract_code.py — Retrieve a submission's zip file from the cluster database and extract it locally.
Usage: python scripts/extract_code.py <submission-id>
"""
import sys
import subprocess
import zipfile
import io
import os

if len(sys.argv) < 2:
    print("Usage: python scripts/extract_code.py <submission-id>")
    sys.exit(1)

submission_id = sys.argv[1]
out_dir = f"extracted_{submission_id}"

print(f"Fetching code for submission {submission_id}...")

cmd = [
    "kubectl", "exec", "-n", "eval-platform", "postgres-0", "--", 
    "psql", "-U", "eval", "-d", "evaldb", "-tAc", 
    f"SELECT encode(zip_data, 'hex') FROM submission_artifacts WHERE submission_id='{submission_id}';"
]

result = subprocess.run(cmd, capture_output=True, text=True)
hex_data = result.stdout.strip()

if not hex_data:
    print("Error: Submission not found or has no artifacts.")
    sys.exit(1)

os.makedirs(out_dir, exist_ok=True)
binary_data = bytes.fromhex(hex_data)

try:
    with zipfile.ZipFile(io.BytesIO(binary_data)) as z:
        z.extractall(out_dir)
    print(f"Success! Code extracted to ./{out_dir}")
except zipfile.BadZipFile:
    print("Error: The data retrieved is not a valid zip file.")
    sys.exit(1)
