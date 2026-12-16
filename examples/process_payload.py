"""Example configured profile: data in, local artifact out. No external dependencies."""
import json
import os
from pathlib import Path

payload = json.loads(Path(os.environ['FORGE_PAYLOAD_PATH']).read_text(encoding='utf-8'))
numbers = payload.get('numbers', [])
if not isinstance(numbers, list) or any(type(x) not in (int, float) for x in numbers):
    raise ValueError('numbers debe ser una lista de números')
result = {'count': len(numbers), 'sum': sum(numbers)}
output = Path(os.environ['FORGE_JOB_DIR']) / 'result.json'
output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps(result, ensure_ascii=False))
print('Archivo guardado en:', output)
