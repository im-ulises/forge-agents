"""CPU uses the standard library; GPU requires a CUDA-enabled PyTorch install."""
import json
import os
import platform
from pathlib import Path

mode = os.environ.get('FORGE_COMPUTE', 'cpu')
if mode == 'gpu':
    import torch
    if not torch.cuda.is_available():
        raise RuntimeError('La herramienta necesita PyTorch con CUDA. No se usará CPU como sustituto.')
    device = os.environ['FORGE_DEVICE']
    x = torch.ones((512, 512), device=device)
    y = x @ x
    torch.cuda.synchronize()
    result = {'mode': 'gpu', 'device': str(y.device), 'gpu': torch.cuda.get_device_name(0),
              'value': y[0, 0].item()}
else:
    result = {'mode': 'cpu', 'device': 'cpu', 'value': sum(i*i for i in range(100000))}
result['host'] = platform.node()
output = Path(os.environ['FORGE_JOB_DIR']) / 'compute-result.json'
output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps(result, ensure_ascii=False, indent=2))
