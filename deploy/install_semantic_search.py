"""Install verified ONNX assets for local Chinese history retrieval."""

import hashlib
from pathlib import Path
from urllib.request import urlopen
from shutil import copyfileobj


ROOT = Path(__file__).resolve().parents[1]
MODEL_DIR = ROOT / "models" / "bge-small-zh-v1.5"
SOURCE = "https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/75c43b069aac4d136ba6bc1122f995fedcfd2781"
ASSETS = {
    "onnx/model_quantized.onnx": "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc",
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
}


def matches(path: Path, expected: str) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected


def install(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for asset, expected in ASSETS.items():
        destination = directory / Path(asset).name
        if matches(destination, expected):
            continue
        download = destination.with_suffix(destination.suffix + ".part")
        if not matches(download, expected):
            with urlopen(f"{SOURCE}/{asset}?download=true", timeout=20) as source, download.open('wb') as output:
                copyfileobj(source, output)
        if not matches(download, expected):
            raise RuntimeError(f"Incorrect checksum for {asset}")
        download.replace(destination)


def main() -> None:
    install(MODEL_DIR)
    print(f"Verified semantic search assets in {MODEL_DIR}")


if __name__ == "__main__":
    main()
