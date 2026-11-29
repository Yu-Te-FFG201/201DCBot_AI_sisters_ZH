"""Download a pinned official ONNX model; never download during voice playback."""
import hashlib
import json
from pathlib import Path

import httpx

REVISION = '1e261b036686cd0017d500ee96acd1c4ba572a9d'
MODEL_PATH = 'src/silero_vad/data/silero_vad_16k_op15.onnx'
DESTINATION = Path(__file__).resolve().parents[1] / 'models' / 'silero-vad'


def main():
    DESTINATION.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        response = client.get(
            'https://api.github.com/repos/snakers4/silero-vad/contents/' + MODEL_PATH,
            params={'ref': REVISION},
        )
        response.raise_for_status()
        metadata = response.json()
        response = client.get(f'https://raw.githubusercontent.com/snakers4/silero-vad/{REVISION}/{MODEL_PATH}')
        response.raise_for_status()
        data = response.content
        blob = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
        if blob != metadata['sha'] or len(data) != metadata['size']:
            raise RuntimeError('Model does not match pinned GitHub blob')
        license_response = client.get(f'https://raw.githubusercontent.com/snakers4/silero-vad/{REVISION}/LICENSE')
        license_response.raise_for_status()
    temporary = DESTINATION / 'model.onnx.tmp'
    temporary.write_bytes(data)
    temporary.replace(DESTINATION / 'model.onnx')
    (DESTINATION / 'LICENSE').write_text(license_response.text, encoding='utf-8')
    provenance = {'repository': 'snakers4/silero-vad', 'revision': REVISION,
                  'path': MODEL_PATH, 'bytes': len(data), 'git_blob': blob,
                  'sha256': hashlib.sha256(data).hexdigest()}
    (DESTINATION / 'provenance.json').write_text(json.dumps(provenance, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(provenance, indent=2))


if __name__ == '__main__':
    main()
