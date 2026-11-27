"""核对并查看编译器联调所用的输入文件。"""

import argparse
import hashlib
import json
from pathlib import Path


def load(root):
    """按清单核验样本原始字节后返回文本和 JSON。"""
    root = Path(root)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    files = {}
    for name in ("program.txt", "inputs.json"):
        item = (root / name).read_bytes()
        if hashlib.sha256(item).hexdigest() != manifest["sha256"][name]:
            raise ValueError(f"{name} 的字节与交接清单不一致")
        files[name] = item.decode("utf-8")
    return files["program.txt"], json.loads(files["inputs.json"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["inspect", "show"])
    parser.add_argument("--fixtures", default="fixtures")
    args = parser.parse_args()
    source, records = load(args.fixtures)
    if args.action == "show":
        print(source, end="")
    else:
        print(json.dumps({"源程序行数": len(source.splitlines()), "输入项": sorted(records)},
                         ensure_ascii=False))


if __name__ == "__main__":
    main()
