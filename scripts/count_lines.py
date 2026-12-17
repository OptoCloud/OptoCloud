"""Count unique default-branch source files without checking out or running any repo."""

import hashlib
import json
import subprocess
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

SKIP = set("vendor vendors node_modules third_party third-party thirdparty external deps packages dist generated build obj target .venv venv".split())
SOURCE = set("""
c cc cpp cxx h hh hpp hxx inl ipp ino cppm cu cs csx fs fsx vb go rs zig asm s
swift m mm java kt kts scala dart lua py pyw rb php pl r jl sh bash zsh ps1 psm1
js jsx mjs cjs ts tsx mts cts svelte vue html css scss sass less sql graphql
glsl vert frag geom comp hlsl shader gd sol ex exs erl hs clj cmake proto
""".split())


def collect(repo, root):
    # Keep paths, source, signed archive URLs and API errors out of public logs.
    with tempfile.TemporaryFile() as temp:
        try:
            result = subprocess.run(
                ["gh", "api", f"repos/{repo['full_name']}/zipball"],
                stdout=temp, stderr=subprocess.DEVNULL, timeout=180,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Repository archive download timed out") from None
        if result.returncode:
            raise RuntimeError("Repository archive unavailable. Check METRICS_TOKEN access.")
        with zipfile.ZipFile(temp) as archive:
            for info in archive.infolist():
                path = PurePosixPath(info.filename.lower())
                ext = path.suffix[1:]
                if ext not in SOURCE or SKIP.intersection(path.parts[1:-1]):
                    continue
                if path.name.endswith((".min.js", ".min.css", ".g.cs", ".generated.cs", ".d.ts")):
                    continue
                content = archive.read(info)
                if content.startswith(b"version https://git-lfs.github.com/spec/v1"):
                    continue
                # Content-addressing avoids both archive path traversal and duplicate copies.
                dest = root / (hashlib.sha256(content).hexdigest() + "." + ext)
                try:
                    with dest.open("xb") as file:
                        file.write(content)
                except FileExistsError:
                    pass


def include_language_repo(repo, excluded, overrides):
    if repo["owner"]["login"].lower() != "optocloud" or repo["fork"] or repo["node_id"] in excluded:
        return False
    if repo["archived"]:
        override = overrides.get(repo["node_id"]) or overrides.get(repo["name"])
        if override:
            return override != "vibecoded"
    return "vibecoded" not in repo["topics"]


def count_lines(excluded, overrides):
    pages = json.loads(subprocess.check_output([
        "gh", "api", "--paginate", "--slurp", "user/repos?affiliation=owner&per_page=100",
    ]))
    repos = [r for page in pages for r in page if include_language_repo(r, excluded, overrides)]
    if not any(r["private"] for r in repos):
        raise RuntimeError("No private repositories visible. Check METRICS_TOKEN.")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda repo: collect(repo, root), repos))
        rows = json.loads(subprocess.check_output([
            "scc", "--no-min-gen", "--format", "json", str(root),
        ]))
    counts = {row["Name"]: row["Code"] for row in rows if row["Code"]}
    # .h files can belong to either language.
    native = sum(counts.pop(key, 0) for key in ("C", "C Header", "C++", "C++ Header"))
    if native:
        counts["C/C++"] = native
    if not counts:
        raise ValueError("No source lines found")
    return counts
