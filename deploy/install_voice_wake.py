"""Install checksum-pinned CPU keyword spotting assets; no service is started."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import tempfile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
MODEL_DIR = ROOT / "models" / "voice-wake"
MODEL_ID = "sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20"
ARCHIVE_NAME = MODEL_ID + ".tar.bz2"
SOURCE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/" + ARCHIVE_NAME
# GitHub release asset 331699066: digest published by GitHub, 32,885,699 bytes.
ARCHIVE_SHA256 = "68447f4fbc67e70eee3a93961f36e81e98f47aef73ce7e7ca00885c6cd3616a6"
ASSETS = {
    "encoder": ("encoder-epoch-13-avg-2-chunk-16-left-64.int8.onnx", "encoder.int8.onnx"),
    "decoder": ("decoder-epoch-13-avg-2-chunk-16-left-64.onnx", "decoder.onnx"),
    "joiner": ("joiner-epoch-13-avg-2-chunk-16-left-64.int8.onnx", "joiner.int8.onnx"),
    "tokens": ("tokens.txt", "tokens.txt"),
    "lexicon": ("en.phone", "en.phone"),
}
KEYWORD_POLICY = "hey_or_ok_prefix_v1"
ROLE_NAMES = {"i401": "四零一", "u2501": "二五零一"}
DEFAULT_KEYWORDS = [
    {"phrase": "嘿四零一", "target": "i401"},
    {"phrase": "OK四零一", "target": "i401"},
    {"phrase": "嘿二五零一", "target": "u2501"},
    {"phrase": "OK二五零一", "target": "u2501"},
]


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def download(destination: Path) -> None:
    if destination.is_file() and digest(destination) == ARCHIVE_SHA256:
        return
    temporary = destination.with_suffix(destination.suffix + ".part")
    with urlopen(SOURCE, timeout=60) as response, temporary.open("wb") as output:
        shutil.copyfileobj(response, output, length=1024 * 1024)
    if digest(temporary) != ARCHIVE_SHA256:
        raise RuntimeError("Model archive checksum mismatch; installed assets left untouched")
    temporary.replace(destination)


def validate_keywords(keywords: list[dict]) -> list[dict]:
    if not isinstance(keywords, list) or not 1 <= len(keywords) <= 32:
        raise ValueError("Provide 1-32 keyword definitions")
    result, seen = [], set()
    for keyword in keywords:
        if not isinstance(keyword, dict):
            raise ValueError("Each keyword must be an object")
        phrase, target = keyword.get("phrase", ""), keyword.get("target", "")
        if target not in ROLE_NAMES or not isinstance(phrase, str):
            raise ValueError("Each keyword needs target i401/u2501 and a Hey/OK-prefixed phrase")
        match = re.fullmatch(r"(嘿|OK)\s*([\u4e00-\u9fff]+)", phrase.strip(), flags=re.IGNORECASE)
        if match is None or match[2] != ROLE_NAMES[target]:
            raise ValueError("Wake phrases must start with 嘿 or OK and name the matching identity")
        phrase = ("OK" if match[1].upper() == "OK" else "嘿") + match[2]
        if phrase in seen:
            raise ValueError("Duplicate keyword phrase")
        result.append({"phrase": phrase, "target": target})
        seen.add(phrase)
    if {item["target"] for item in result} != {"i401", "u2501"}:
        raise ValueError("Configure at least one phrase for each of i401 and u2501")
    return result


def encode_keywords(keywords: list[dict], tokens_path: Path, lexicon_path: Path | None = None) -> str:
    # Same phone+ppinyin conversion as sherpa_onnx.text2token. English OK uses
    # the verified archive's lexicon, followed by Chinese partial pinyin.
    # Avoid text2token's otherwise unrelated sentencepiece dependency.
    from pypinyin import pinyin
    from pypinyin.contrib.tone_convert import to_initials, to_finals_tone
    vocabulary = {line.split()[0] for line in tokens_path.read_text(encoding="utf-8").splitlines() if line.strip()}
    keywords = validate_keywords(keywords)
    ok_phones = None
    if any(item["phrase"].startswith("OK") for item in keywords):
        if lexicon_path is None or not Path(lexicon_path).is_file():
            raise ValueError("OK keywords require the verified English lexicon")
        with Path(lexicon_path).open(encoding="utf-8") as lexicon:
            for line in lexicon:
                fields = line.split()
                if fields and fields[0] == "OK":
                    ok_phones = fields[1:]
        if not ok_phones:
            raise ValueError("Verified English lexicon has no pronunciation for OK")
    lines = []
    for item in keywords:
        english_prefix = item["phrase"].startswith("OK")
        encoded = list(ok_phones) if english_prefix else []
        chinese = item["phrase"][2:] if english_prefix else item["phrase"]
        for syllable in (row[0] for row in pinyin(chinese)):
            initial = to_initials(syllable, strict=False)
            final = to_finals_tone(syllable, strict=False)
            encoded.extend(part for part in (initial, final) if part)
        if not encoded or any(token not in vocabulary for token in encoded):
            raise ValueError(f"Keyword cannot be represented by model tokens: {item['phrase']}")
        lines.append(" ".join(encoded) + " @" + item["phrase"])
    return "\n".join(lines) + "\n"


def extract_assets(archive: Path, staging: Path) -> dict[str, dict]:
    if digest(archive) != ARCHIVE_SHA256:
        raise RuntimeError("Model archive checksum mismatch")
    wanted = {f"{MODEL_ID}/{source}": (key, target) for key, (source, target) in ASSETS.items()}
    files, names = {}, set()
    with tarfile.open(archive, "r:bz2") as bundle:
        for member in bundle:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or "\\" in member.name or ":" in member.name or member.issym() or member.islnk():
                raise RuntimeError("Unsafe path/link in model archive")
            if member.name in names:
                raise RuntimeError("Duplicate path in model archive")
            names.add(member.name)
            if member.name not in wanted:
                continue
            if not member.isfile() or member.size > 32 * 1024 * 1024:
                raise RuntimeError("Invalid model asset in archive")
            key, target = wanted[member.name]
            source = bundle.extractfile(member)
            if source is None:
                raise RuntimeError("Unreadable model asset")
            destination = staging / target
            with source, destination.open("wb") as output:
                shutil.copyfileobj(source, output)
            files[key] = {"path": target, "sha256": digest(destination), "bytes": destination.stat().st_size}
    if set(files) != set(ASSETS):
        raise RuntimeError("Pinned archive missing required model assets")
    return files


def install(directory: Path = MODEL_DIR, *, archive: Path | None = None, keywords: list[dict] | None = None) -> dict:
    keywords = validate_keywords(DEFAULT_KEYWORDS if keywords is None else keywords)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if archive is None:
        archive = directory / ARCHIVE_NAME
        download(archive)
    with tempfile.TemporaryDirectory(prefix="voice-wake-", dir=directory) as folder:
        staging = Path(folder)
        files = extract_assets(Path(archive), staging)
        keyword_file = staging / "keywords.txt"
        keyword_file.write_text(encode_keywords(keywords, staging / "tokens.txt", staging / "en.phone"), encoding="utf-8")
        files["keywords"] = {"path": keyword_file.name, "sha256": digest(keyword_file), "bytes": keyword_file.stat().st_size}
        manifest = {
            "schema_version": 1, "model_id": MODEL_ID, "sample_rate": 16000,
            "chunk_size": 16, "provider": "cpu", "num_threads": 1,
            "source": SOURCE, "archive_sha256": ARCHIVE_SHA256,
            "source_asset_id": 331699066, "files": files, "keywords": keywords,
            "keyword_policy": KEYWORD_POLICY,
            "documentation": "https://k2-fsa.github.io/sherpa/onnx/kws/pretrained_models/index.html",
        }
        (staging / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        # Manifest is the commit marker. Downloads/extraction/tokenization must
        # all succeed before replacing any installed assets.
        for asset in files.values():
            (staging / asset["path"]).replace(directory / asset["path"])
        (staging / "manifest.json").replace(directory / "manifest.json")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, default=MODEL_DIR)
    parser.add_argument("--archive", type=Path, help="Use an already downloaded archive; checksum is still required")
    parser.add_argument("--keyword", action="append", metavar="TARGET=PHRASE", help="Override defaults; repeat Hey/OK-prefixed i401/u2501 phrases")
    args = parser.parse_args()
    keywords = None
    if args.keyword:
        keywords = []
        for item in args.keyword:
            target, separator, phrase = item.partition("=")
            if not separator:
                parser.error("--keyword must be TARGET=PHRASE")
            keywords.append({"target": target, "phrase": phrase})
    install(args.model_dir, archive=args.archive, keywords=keywords)
    print(f"Verified CPU voice-wake assets in {args.model_dir}; no service was started.")


if __name__ == "__main__":
    main()
