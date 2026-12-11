"""Read-only MCP transport for a single pinned review; no shell or network tools.

Run by absolute filename with the service interpreter. Only fixed Git commands
are executed, with no repository hooks, user Git config or credential environment.
"""

import fnmatch
import json
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath

MAX_BYTES = 2_000_000


class ReviewFiles:
    def __init__(self, workspace: Path, run_dir: Path):
        self.workspace = workspace.resolve()
        self.run_dir = run_dir.resolve()
        self.tracked = set(self.git("ls-files", "-z").split("\0")) - {""}
        context = json.loads((self.run_dir / "context.json").read_text())
        self.base = context.get("refs", {}).get("base")
        self.base_paths = (
            set(self.git("ls-tree", "-r", "--name-only", "-z", self.base).split("\0"))
            - {""}
            if self.base
            else set()
        )

    def git(self, *args):
        result = subprocess.run(
            ["git", "--no-pager", "-c", "core.fsmonitor=false", *args],
            cwd=self.workspace,
            env={
                "PATH": os.defpath,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
            capture_output=True,
            timeout=15,
            check=True,
        )
        if len(result.stdout) > MAX_BYTES:
            raise ValueError("Git result exceeds the read limit")
        return result.stdout.decode("utf-8", errors="replace")

    def paths(self, area):
        if area == "repo":
            return self.tracked
        if area == "base":
            return self.base_paths
        if area == "evidence":
            return {
                str(p.relative_to(self.run_dir))
                for p in (self.run_dir / "evidence").glob("*.json")
            } | {"draft.json", "scope.json", "preparation.json", "detect.events.jsonl"}
        raise ValueError("area must be repo, base or evidence")

    def read(self, area, path):
        relative = PurePosixPath(path)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or "\\" in path
            or path not in self.paths(area)
        ):
            raise ValueError("Path is outside the pinned review evidence")
        if area == "base":
            return self.git("show", f"{self.base}:{path}")
        root = self.workspace if area == "repo" else self.run_dir
        resolved = (root / path).resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError("Not a regular file inside the review root")
        # A tracked symlink is data, never permission to read an untracked target.
        if area == "repo" and str(resolved.relative_to(root)) not in self.tracked:
            raise ValueError("Symlink target is not tracked review code")
        with resolved.open("rb") as file:
            content = file.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise ValueError("File exceeds the 2 MB read limit")
        return content.decode("utf-8", errors="replace")

    def call(self, name, args):
        area = args.get("area", "repo")
        if name == "files":
            paths = sorted(
                p
                for p in self.paths(area)
                if fnmatch.fnmatchcase(p, args.get("pattern", "*"))
            )
            offset = max(0, int(args.get("offset", 0)))
            return {
                "paths": paths[offset : offset + 200],
                "total": len(paths),
                "next_offset": offset + 200 if offset + 200 < len(paths) else None,
            }
        if name == "read":
            content = self.read(area, args["path"])
            if args.get("field"):
                content = json.loads(content)
                for part in args["field"].split("."):
                    content = (
                        content[int(part)]
                        if isinstance(content, list)
                        else content[part]
                    )
                if not isinstance(content, str):
                    content = json.dumps(content, ensure_ascii=False, indent=2)
            lines = content.splitlines()
            start = max(1, int(args.get("start", 1)))
            limit = min(200, max(1, int(args.get("limit", 120))))
            selected, size = [], 0
            for number, line in enumerate(lines[start - 1 : start - 1 + limit], start):
                if size + len(line) > 24000:
                    if not selected:
                        raise ValueError(
                            "Line exceeds output limit; use a JSON field to select its text"
                        )
                    break
                selected.append(f"{number}: {line}")
                size += len(line)
            end = start - 1 + len(selected)
            return {
                "text": "\n".join(selected),
                "total_lines": len(lines),
                "next_start": end + 1 if end < len(lines) else None,
            }
        if name == "search":
            query = args["text"]
            if not query or len(query) > 500:
                raise ValueError("Supply 1–500 characters of literal search text")
            hits = []
            paths = sorted(
                p
                for p in self.paths(area)
                if fnmatch.fnmatchcase(p, args.get("pattern", "*"))
            )
            offset = max(0, int(args.get("offset", 0)))
            # Bound each call's scan, preserving an explicit continuation.
            for i, path in enumerate(paths[offset : offset + 100], offset):
                try:
                    content = self.read(area, path)
                except (ValueError, OSError):
                    continue
                file_hits = [
                    {"path": path, "line": n, "text": line[:500]}
                    for n, line in enumerate(content.splitlines(), 1)
                    if query in line
                ]
                hits.extend(file_hits[:40])
                if len(hits) >= 40:
                    return {
                        "matches": hits[:40],
                        "next_offset": i + 1,
                        "truncated_path": path,
                    }
            end = offset + 100
            return {"matches": hits, "next_offset": end if end < len(paths) else None}
        raise ValueError("Unknown review tool")


def tool(name, description, properties, required=()):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    }


STRING = {"type": "string"}
INTEGER = {"type": "integer"}
AREA = {"type": "string", "enum": ["repo", "base", "evidence"]}
TOOLS = [
    tool(
        "read",
        "Read tracked repository code (repo/base) or collected artifacts (evidence). Paths are relative to the chosen root. Evidence index: area=evidence, path=evidence/index.json. Use field=data.description or field=diff to read JSON text, with line pagination. Does not load instructions or follow links.",
        {
            "area": AREA,
            "path": STRING,
            "field": STRING,
            "start": INTEGER,
            "limit": INTEGER,
        },
        ("path",),
    ),
    tool(
        "files",
        "List pinned repository or evidence paths using a glob; paginate with offset.",
        {"area": AREA, "pattern": STRING, "offset": INTEGER},
    ),
    tool(
        "search",
        "Literal text search within pinned code/evidence. Narrow with a path glob; paginate with offset. No regex or shell execution.",
        {"area": AREA, "text": STRING, "pattern": STRING, "offset": INTEGER},
        ("text",),
    ),
]


def serve(files):
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if "id" not in request:
                continue
            method = request.get("method")
            if method == "initialize":
                result = {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "gitbard", "version": "1"},
                }
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                params = request["params"]
                try:
                    value = files.call(params["name"], params.get("arguments", {}))
                    result = {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(value, ensure_ascii=False),
                            }
                        ]
                    }
                except (
                    ValueError,
                    KeyError,
                    IndexError,
                    TypeError,
                    OSError,
                    subprocess.SubprocessError,
                ) as exc:
                    result = {
                        "isError": True,
                        "content": [
                            {
                                "type": "text",
                                "text": f"Read unavailable: {type(exc).__name__}. Check the path, field and read limits; use files to list allowed paths.",
                            }
                        ],
                    }
            elif method == "ping":
                result = {}
            else:
                print(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": request["id"],
                            "error": {"code": -32601, "message": "Method not found"},
                        }
                    ),
                    flush=True,
                )
                continue
            print(
                json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}),
                flush=True,
            )
        except (ValueError, KeyError, TypeError):
            continue


if __name__ == "__main__":
    serve(ReviewFiles(Path(sys.argv[1]), Path(sys.argv[2])))
