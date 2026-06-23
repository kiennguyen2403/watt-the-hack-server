import json
s1 = "\n{\"a\": 1}"
s2 = "\\n{\"a\": 1}"

print("s1 repr:", repr(s1))
try:
    json.loads(s1)
    print("s1 loads OK")
except Exception as e:
    print("s1 loads Error:", e)

print("s2 repr:", repr(s2))
try:
    json.loads(s2)
    print("s2 loads OK")
except Exception as e:
    print("s2 loads Error:", type(e).__name__, str(e))
