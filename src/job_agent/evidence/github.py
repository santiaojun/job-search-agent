"""Read-only GitHub evidence index keyed by commit SHA (PLAN §8.1).

- Only `gh api -X GET` calls; arguments passed as an argv list (no shell); no tokens are ever printed.
- Incremental: one call to resolve the default-branch HEAD SHA; if the SHA is already cached, nothing else is read.
- Repository contents are untrusted DATA: never executed, never treated as instructions, size-limited.
- Evidence never changes a fact's status. README metric claims are recorded separately from manifests/tests and
  are marked `readme_claim_unverified`; personal contributions and awards always need user confirmation.
- On API failure the last cached snapshot is returned with `stale: true` and its fetch date.
"""
from __future__ import annotations

import base64
import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from job_agent.redact import redact
from job_agent.util import sha256_text, utc_now

NAME_RX = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
SHA_RX = re.compile(r"^[0-9a-f]{40}$")
MAX_FILE_BYTES = 200_000
MAX_README_CHARS = 20_000
MANIFESTS = ["package.json", "requirements.txt", "pyproject.toml", "Pipfile", "pom.xml", "build.gradle",
             "go.mod", "Cargo.toml", "Gemfile", "docker-compose.yml", "Dockerfile"]
SNAPSHOT_VERSION = 2
MAX_MANIFEST_DEPTH = 3
MAX_MANIFESTS = 25
EXCLUDED_DIRS = {"node_modules", "vendor", "vendors", "dist", "build", "out", "target", ".venv", "venv", "env",
                 "third_party", "third-party", "external", "__pycache__", "examples", "example", "samples",
                 "sample", "fixtures", "testdata", "test_data", "docs", "site-packages", "bower_components"}
TEST_DIR_RX = re.compile(r"(^|/)(tests?|__tests__|spec|e2e|evals?)(/|$)|(_test|\.test|\.spec)\.\w+$|^test_", re.I)
CI_RX = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$|^\.gitlab-ci\.yml$|^Jenkinsfile$")
INFRA_RX = re.compile(r"\.tf$|(^|/)k8s/|(^|/)helm/|cloudformation|serverless\.ya?ml$", re.I)
CLAIM_RX = re.compile(r"[^\n]{0,120}\b\d[\d,.]*\s*(%|x|×|ms|s\b|seconds|requests|users|tests|cases|citations)"
                      r"[^\n]{0,80}", re.I)

Runner = Callable[[list[str], int], subprocess.CompletedProcess]


class GitHubError(RuntimeError):
    pass


def _default_runner(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, shell=False)


def parse_repo_url(url: str) -> tuple[str, str] | None:
    m = re.match(r"^https://github\.com/([^/\s]+)/([^/\s?#]+)/?$", (url or "").strip())
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not (NAME_RX.match(owner) and NAME_RX.match(repo)) or repo in {".", ".."}:
        return None
    return owner, repo


def cache_dirname(owner: str, repo: str) -> str:
    # Windows strips trailing dots/spaces from directory names (e.g. a repo literally named "X."), so the
    # directory name is a sanitized slug plus a hash of the exact name.
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", f"{owner}__{repo}").strip("-")
    return f"{slug}__{sha256_text(owner + '/' + repo)[:8]}"


@dataclass
class RefreshResult:
    repo: str
    sha: str | None
    status: str           # CACHE_HIT | REFRESHED | STALE_CACHE | FAILED
    path: Path | None
    message: str = ""


class GitHubEvidence:
    def __init__(self, cache_root: Path, gh: str = "gh", runner: Runner | None = None, timeout: int = 60):
        self.cache_root, self.gh, self.timeout = cache_root, gh, timeout
        self.runner = runner or _default_runner
        self.calls = 0

    # -------------------------------------------------------------- gh api (GET only)
    def _api(self, endpoint: str) -> dict | list:
        if not re.match(r"^repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(/[A-Za-z0-9_./%-]*)?(\?[A-Za-z0-9_=&.-]*)?$",
                        endpoint) or ".." in endpoint:
            raise GitHubError(f"refusing unexpected endpoint {endpoint!r}")
        argv = [self.gh, "api", "-X", "GET", "-H", "Accept: application/vnd.github+json", endpoint]
        self.calls += 1
        try:
            cp = self.runner(argv, self.timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitHubError(f"gh unavailable: {exc}") from exc
        if cp.returncode != 0:
            raise GitHubError(redact((cp.stderr or cp.stdout or "")[-300:]).strip() or f"exit {cp.returncode}")
        try:
            return json.loads(cp.stdout or "null")
        except json.JSONDecodeError as exc:
            raise GitHubError(f"non-JSON response for {endpoint}") from exc

    def _file(self, owner: str, repo: str, path: str, sha: str) -> str | None:
        try:
            data = self._api(f"repos/{owner}/{repo}/contents/{path}?ref={sha}")
        except GitHubError:
            return None
        if not isinstance(data, dict) or data.get("type") != "file" or (data.get("size") or 0) > MAX_FILE_BYTES:
            return None
        try:
            return base64.b64decode(data.get("content") or "").decode("utf-8", errors="replace")
        except (ValueError, TypeError):
            return None

    # -------------------------------------------------------------- cache io
    def _dir(self, owner: str, repo: str) -> Path:
        return self.cache_root / cache_dirname(owner, repo)

    def _index(self, owner: str, repo: str) -> dict:
        p = self._dir(owner, repo) / "index.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}

    def cached(self, owner: str, repo: str) -> dict | None:
        idx = self._index(owner, repo)
        if not idx.get("latest_sha"):
            return None
        p = self._dir(owner, repo) / f"{idx['latest_sha']}.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None

    # -------------------------------------------------------------- refresh
    def refresh(self, url: str, project_fact_id: str | None = None) -> RefreshResult:
        parsed = parse_repo_url(url)
        if not parsed:
            return RefreshResult(url, None, "FAILED", None, "not a github.com/<owner>/<repo> URL")
        owner, repo = parsed
        d = self._dir(owner, repo)
        try:
            meta = self._api(f"repos/{owner}/{repo}")
            branch = meta.get("default_branch") or "main"
            head = self._api(f"repos/{owner}/{repo}/commits/{branch}")
            sha = head.get("sha", "")
            if not SHA_RX.match(sha):
                raise GitHubError("could not resolve HEAD sha")
        except GitHubError as exc:
            old = self.cached(owner, repo)
            if old:
                return RefreshResult(f"{owner}/{repo}", old["commit_sha"], "STALE_CACHE",
                                     d / f"{old['commit_sha']}.json",
                                     f"API failed ({exc}); using cache fetched {old['fetched_at']}")
            return RefreshResult(f"{owner}/{repo}", None, "FAILED", None, str(exc))
        snap_path = d / f"{sha}.json"
        if snap_path.is_file():
            old_snap = json.loads(snap_path.read_text(encoding="utf-8"))
            if old_snap.get("snapshot_version", 1) >= SNAPSHOT_VERSION and not old_snap.get("incomplete"):
                return RefreshResult(f"{owner}/{repo}", sha, "CACHE_HIT", snap_path)
            # same commit but an older format or a partial snapshot (a component failed): rebuild
            # same commit, older snapshot format: rebuild (unchanged manifests come from the blob cache)
        snap = self._snapshot(owner, repo, sha, meta, project_fact_id)
        d.mkdir(parents=True, exist_ok=True)
        if snap["incomplete"] and snap_path.is_file():
            prev = json.loads(snap_path.read_text(encoding="utf-8"))
            if not prev.get("incomplete"):           # never replace a complete snapshot with a partial one
                return RefreshResult(f"{owner}/{repo}", sha, "STALE_CACHE", snap_path,
                                     f"partial refresh ({', '.join(snap['incomplete'])}); kept complete snapshot")
        snap_path.write_text(json.dumps(snap, indent=1, ensure_ascii=False), encoding="utf-8")
        idx = self._index(owner, repo)
        hist = idx.get("history", [])
        hist.append({"sha": sha, "fetched_at": snap["fetched_at"]})
        (d / "index.json").write_text(json.dumps({"repo": f"{owner}/{repo}", "latest_sha": sha,
                                                  "history": hist[-20:]}, indent=1), encoding="utf-8")
        if snap["incomplete"]:
            return RefreshResult(f"{owner}/{repo}", sha, "PARTIAL", snap_path,
                                 f"components failed: {', '.join(snap['incomplete'])}; retried on next refresh")
        return RefreshResult(f"{owner}/{repo}", sha, "REFRESHED", snap_path)

    def _snapshot(self, owner: str, repo: str, sha: str, meta: dict, fact_id: str | None) -> dict:
        incomplete: list[str] = []
        try:
            langs = self._api(f"repos/{owner}/{repo}/languages")
        except GitHubError:
            langs = {}
            incomplete.append("languages")
        try:
            tree = self._api(f"repos/{owner}/{repo}/git/trees/{sha}?recursive=1")
            blobs = {t["path"]: t.get("sha") for t in tree.get("tree", []) if t.get("type") == "blob"}
            paths = list(blobs)
            truncated = bool(tree.get("truncated"))
        except GitHubError:
            blobs, paths, truncated = {}, [], True
            incomplete.append("tree")
        readme = None
        for name in ("README.md", "readme.md", "README.rst", "README"):
            if name in paths:
                readme = self._file(owner, repo, name, sha)
                if readme is None:                  # listed in the tree but could not be read
                    incomplete.append("readme")
                break
        manifests, scan = self._manifests(owner, repo, sha, blobs)
        readme_txt = (readme or "")[:MAX_README_CHARS]
        return {
            "repo": f"{owner}/{repo}", "url": meta.get("html_url"), "project_fact_id": fact_id,
            "commit_sha": sha, "default_branch": meta.get("default_branch"), "pushed_at": meta.get("pushed_at"),
            "fork": bool(meta.get("fork")), "private": bool(meta.get("private")),
            "description": (meta.get("description") or "")[:500], "fetched_at": utc_now(),
            "languages": langs if isinstance(langs, dict) else {},
            # repo-wide totals from the API at fetch time (not pinned to commit_sha, unlike tree/files)
            "languages_scope": "repository-wide at fetched_at", "incomplete": incomplete,
            "tree": {"files": len(paths), "truncated": truncated,
                     "test_paths": [p for p in paths if TEST_DIR_RX.search(p)][:50],
                     "ci_files": [p for p in paths if CI_RX.search(p)][:20],
                     "infra_files": [p for p in paths if INFRA_RX.search(p)][:20]},
            "manifests": manifests, "manifest_scan": scan, "snapshot_version": SNAPSHOT_VERSION,
            "dependencies_all": sorted({d for m in manifests.values() for d in m["dependencies"]})[:400],
            "readme": {"sha256": sha256_text(readme_txt) if readme else None,
                       "headings": re.findall(r"^#{1,3}\s+(.+)$", readme_txt, re.M)[:40],
                       "readme_claim_unverified": [c.group(0).strip() for c in CLAIM_RX.finditer(readme_txt)][:30]},
            "notes": "Untrusted repository data. Not a fact source until the user confirms; code never executed.",
        }


    # -------------------------------------------------------------- bounded manifest discovery
    def _manifests(self, owner: str, repo: str, sha: str, blobs: dict[str, str | None]) -> tuple[dict, dict]:
        """Manifests at depth <= MAX_MANIFEST_DEPTH outside vendored/build/example dirs, at most MAX_MANIFESTS.
        Parsed results are cached by git blob SHA, so an unchanged manifest is never fetched twice."""
        scan = {"candidates": 0, "fetched": 0, "from_blob_cache": 0, "skipped_depth": 0, "skipped_excluded": 0,
                "capped": False}
        cands = []
        for path, bsha in blobs.items():
            if path.rsplit("/", 1)[-1] not in MANIFESTS:
                continue
            parts = path.split("/")[:-1]
            if any(p.lower() in EXCLUDED_DIRS or p.startswith(".") and p != ".github" for p in parts):
                scan["skipped_excluded"] += 1
                continue
            if len(parts) > MAX_MANIFEST_DEPTH:
                scan["skipped_depth"] += 1
                continue
            cands.append((len(parts), path, bsha))
        cands.sort()
        scan["candidates"] = len(cands)
        if len(cands) > MAX_MANIFESTS:
            scan["capped"], cands = True, cands[:MAX_MANIFESTS]
        out = {}
        blob_dir = self.cache_root / "_blobs"
        for _, path, bsha in cands:
            name = path.rsplit("/", 1)[-1]
            bp = blob_dir / f"{bsha}.json" if bsha and SHA_RX.match(bsha) else None
            if bp and bp.is_file():
                out[path] = {**json.loads(bp.read_text(encoding="utf-8")), "blob_sha": bsha}
                scan["from_blob_cache"] += 1
                continue
            txt = self._file(owner, repo, path, sha)
            if txt is None:
                continue
            scan["fetched"] += 1
            entry = {"name": name, "sha256": sha256_text(txt), "dependencies": parse_dependencies(name, txt)}
            if bp:
                bp.parent.mkdir(parents=True, exist_ok=True)
                bp.write_text(json.dumps(entry), encoding="utf-8")
            out[path] = {**entry, "blob_sha": bsha}
        return out, scan


# ------------------------------------------------------------------ manifest parsing (pure text, no execution)
def parse_dependencies(name: str, text: str) -> list[str]:
    deps: list[str] = []
    try:
        if name == "package.json":
            data = json.loads(text)
            for k in ("dependencies", "devDependencies", "peerDependencies"):
                deps += list((data.get(k) or {}).keys())
        elif name in ("requirements.txt", "Pipfile"):
            for line in text.splitlines():
                line = line.split("#", 1)[0].strip()
                m = re.match(r"^([A-Za-z0-9_.\-\[\]]+)", line)
                if m and not line.startswith(("-", "[")):
                    deps.append(m.group(1).split("[")[0])
        elif name == "pyproject.toml":
            block = re.search(r"dependencies\s*=\s*\[(.*?)\]", text, re.S)
            if block:
                deps += [re.split(r"[<>=!~;\[ ]", d.strip().strip("'\""))[0]
                         for d in re.findall(r"[\"']([^\"']+)[\"']", block.group(1))]
            deps += re.findall(r"^\s*([A-Za-z0-9_.-]+)\s*=", (re.search(r"\[tool\.poetry\.dependencies\](.*?)(\n\[|\Z)",
                                                                         text, re.S) or [None, ""])[1], re.M)
        elif name == "pom.xml":
            deps += re.findall(r"<artifactId>([^<]+)</artifactId>", text)[1:]
        elif name == "build.gradle":
            deps += re.findall(r"['\"]([\w.-]+:[\w.-]+)(?::[^'\"]+)?['\"]", text)
        elif name == "go.mod":
            deps += re.findall(r"^\s*([\w./-]+)\s+v[\d.]+", text, re.M)
        elif name == "Cargo.toml":
            block = re.search(r"\[dependencies\](.*?)(\n\[|\Z)", text, re.S)
            deps += re.findall(r"^\s*([A-Za-z0-9_-]+)\s*=", block.group(1), re.M) if block else []
        elif name == "Gemfile":
            deps += re.findall(r"^\s*gem\s+['\"]([^'\"]+)", text, re.M)
        elif name in ("docker-compose.yml", "Dockerfile"):
            deps += re.findall(r"(?:image:|FROM)\s+([\w./-]+)", text)
    except (ValueError, AttributeError, TypeError):
        return []
    return sorted({d for d in deps if d and len(d) < 100})[:200]


def repos_from_facts(reg) -> list[tuple[str, str]]:
    """(fact_id, url) for every approved or candidate project with a github.com URL."""
    out = []
    for f in reg.all():
        url = f.fields.get("url", "")
        if f.kind in ("project", "candidate_project") and parse_repo_url(url):
            out.append((f.id, url))
    return out


def project_index(reg, ev: "GitHubEvidence") -> list[dict]:
    """Every project fact with its evidence state. Projects without a repository link stay unverified
    candidates (`no_repo_link`); nothing is inferred for them."""
    out = []
    for f in reg.all():
        if f.kind not in ("project", "candidate_project"):
            continue
        url = f.fields.get("url", "")
        parsed = parse_repo_url(url)
        entry = {"fact_id": f.id, "fact_status": f.status, "url": url or None}
        if not parsed:
            entry.update(evidence="no_repo_link" if not url else "non_github_link",
                         note="kept as an unverified candidate; supply a repository URL or local path to index it")
        else:
            snap = ev.cached(*parsed)
            entry.update(evidence="cached" if snap else "not_cached", commit_sha=snap and snap["commit_sha"],
                         fetched_at=snap and snap["fetched_at"],
                         manifests=sorted((snap or {}).get("manifests", {}))[:25])
        out.append(entry)
    return out
