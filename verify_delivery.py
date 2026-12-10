"""Check an offline delivery without importing its code.

delivery.json has four required fields: entry (one .py path), inputs (paths
needed to run entry), products (nonempty list of output paths), and refs
(an object mapping RFC 6901 pointers in result.json to declared file paths).
Use root-relative paths with / separators. The three file roles are disjoint.
For a trusted redraw, copy only entry and inputs into an empty directory,
retaining their relative names. Run there and compare newly created products.
"""

import json
import stat
import sys
from pathlib import Path, PurePosixPath


def fail(message):
    raise ValueError(message)


def check_path(value):
    if not isinstance(value, str) or not value or "\\" in value:
        fail(f"not a POSIX relative file path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in value.split("/")):
        fail(f"unsafe file path: {value!r}")
    if ':' in value:
        fail(f"drive or stream path is not allowed: {value!r}")
    return value


def inventory(root):
    files = set()
    pending = [root]
    while pending:
        for item in pending.pop().iterdir():
            info = item.lstat()
            if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                fail(f"linked file or directory: {item}")
            if stat.S_ISDIR(info.st_mode):
                pending.append(item)
            elif stat.S_ISREG(info.st_mode):
                files.add(item.relative_to(root).as_posix())
            else:
                fail(f"expected regular file or directory: {item}")
    return files


def pointer_value(document, pointer):
    if pointer == "":
        return document
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        fail(f"invalid JSON Pointer: {pointer!r}")
    current = document
    for raw in pointer[1:].split("/"):
        i = 0
        token = ""
        while i < len(raw):
            if raw[i] == "~":
                if i + 1 >= len(raw) or raw[i + 1] not in "01":
                    fail(f"invalid JSON Pointer escape: {pointer}")
                token += "~" if raw[i + 1] == "0" else "/"
                i += 2
            else:
                token += raw[i]
                i += 1
        if isinstance(current, dict) and token in current:
            current = current[token]
        elif isinstance(current, list) and token.isascii() and token.isdigit() and (token == "0" or not token.startswith("0")):
            index = int(token)
            if index >= len(current):
                fail(f"JSON Pointer index out of range: {pointer}")
            current = current[index]
        else:
            fail(f"JSON Pointer does not resolve: {pointer}")
    return current


def main():
    if len(sys.argv) != 2:
        fail("usage: python verify_delivery.py OUTPUT")
    root = Path(sys.argv[1]).resolve(strict=True)
    if not root.is_dir():
        fail("OUTPUT must be a directory")
    actual = inventory(root)
    manifest_path = root / "delivery.json"
    result_path = root / "result.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    result = json.loads(result_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or set(manifest) != {"entry", "inputs", "products", "refs"}:
        fail("delivery.json schema: entry, inputs, products, refs required")
    if not isinstance(result, (dict, list)):
        fail("result.json must be a JSON object or array")
    paths = [manifest["entry"]]
    for key in ("inputs", "products"):
        if not isinstance(manifest[key], list) or any(not isinstance(p, str) for p in manifest[key]):
            fail(f"delivery.json {key} must be an array of paths")
        paths.extend(manifest[key])
    if not isinstance(manifest["entry"], str) or not manifest["entry"].lower().endswith(".py"):
        fail("delivery.json entry must be a Python redraw script")
    if not manifest["products"]:
        fail("delivery.json products must declare at least one deliverable")
    if not isinstance(manifest["refs"], dict):
        fail("delivery.json refs must map JSON Pointers to paths")
    if "result.json" in paths or "delivery.json" in paths:
        fail("contract files cannot be declared as redraw files")
    seen = set()
    for value in paths:
        check_path(value)
        if value in seen:
            fail(f"duplicate declared file or overlapping roles: {value}")
        seen.add(value)
    for pointer, value in manifest["refs"].items():
        check_path(value)
        if value not in seen:
            fail(f"refs target is not declared as entry/input/product: {value}")
        if pointer_value(result, pointer) != value:
            fail(f"result.json value at {pointer!r} does not match {value!r}")
    # 常见合同的产物表和来源 path 必须实际被声明，不能靠漏填指针绕过核对。
    def check_refs(node, pointer="", artifact=False):
        if isinstance(node, dict):
            for key, value in node.items():
                child = pointer + "/" + key.replace("~", "~0").replace("/", "~1")
                check_refs(value, child, key in {"artifacts", "path"} or (artifact and key not in {"type", "kind", "format", "description", "label", "name"}))
        elif isinstance(node, list):
            for i, value in enumerate(node):
                check_refs(value, pointer + "/" + str(i), artifact)
        elif isinstance(node, str):
            suffix = PurePosixPath(node).suffix.lower()
            # 对未知合同字段，只推断独立的常用文件名；不要把句子、网址或版本号当成本地路径。
            bare_file = (suffix in {'.csv', '.json', '.tsv', '.xlsx', '.svg', '.png', '.pdf', '.py', '.txt', '.tif', '.tiff', '.eps'} and not any(c.isspace() for c in node))
            local = '://' not in node and not node.startswith(('doi:', 'urn:', '10.'))
            if (node in seen or (local and (bare_file or (artifact and suffix and not any(c.isspace() for c in suffix))))) and pointer not in manifest['refs']:
                fail(f"missing refs declaration for {pointer}")
    check_refs(result)
    expected = seen | {"delivery.json", "result.json"}
    if actual != expected:
        fail(f"file set mismatch; undeclared={sorted(actual - expected)}, missing={sorted(expected - actual)}")
    for value in seen:
        with (root / value).open('rb') as handle:
            handle.read(1)
    print("delivery verified")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"delivery verification failed: {error}", file=sys.stderr)
        sys.exit(1)
