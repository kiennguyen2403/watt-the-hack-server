import traceback

s1 = "\n{\"a\": 1}"
s2 = "\\n{\"a\": 1}"

try:
    raise ValueError(f"Payload was: {repr(s1)}")
except ValueError as e:
    traceback.print_exc()

print("---")

try:
    raise ValueError(f"Payload was: {repr(s2)}")
except ValueError as e:
    traceback.print_exc()
