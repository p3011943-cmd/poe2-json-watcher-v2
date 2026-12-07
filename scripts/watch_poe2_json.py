#!/usr/bin/env python3
"""
PoE 2 1.0 Official JSON & PathOfBuilding-PoE2 Cloud Watcher
Runs inside GitHub Actions every 10 minutes (zero third-party dependencies).

Monitors:
1. GGG Official GitHub organization (`grindinggear`), specifically `poe2-skilltree-export`
   plus any newly created PoE 2 data/tree repositories (releases, tags, branches, commits).
2. `PathOfBuildingCommunity/PathOfBuilding-PoE2` test/dev/beta/1.0 branches
   (`src/TreeData/1_0*`, `TreeData/1_0*`, `src/Data/*1_0*`, `src/GameVersions.lua`).

When a new 1.0 JSON (or changed SHA) is detected:
- Downloads it into `released_json/<source>/<ref>/...`
- Updates `released_json/MANIFEST.json` and `state/last_seen.json`
- Sends a Discord Webhook alert via `DISCORD_WEBHOOK_URL`
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
RELEASED_DIR = ROOT_DIR / "released_json"
STATE_FILE = ROOT_DIR / "state" / "last_seen.json"
MANIFEST_FILE = RELEASED_DIR / "MANIFEST.json"

GITHUB_API = "https://api.github.com"
USER_AGENT = "PoE2-1.0-Cloud-Watcher/1.0 (+https://github.com)"
MAX_GIT_FILE_BYTES = 90 * 1024 * 1024  # Keep safely under GitHub's 100 MB limit

# Matches 1.0 / 1_0 / 1.0.0 / v1.0 / 1_0_0 without matching 0.1.0 or 11.0 or 1.05
RE_V1_0 = re.compile(r"(?<![0-9])v?1[._]0(?:[._][0-9]+)?(?![0-9])", re.IGNORECASE)
RE_POB_WATCH_BRANCH = re.compile(
    r"^(dev|beta|master|main)$|(1[._]0|release|pre|test|tree|patch)", re.IGNORECASE
)
RE_GGG_POE2_REPO = re.compile(r"poe2|pathofexile2", re.IGNORECASE)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_v1_0_marker(text: str) -> bool:
    if not text:
        return False
    # Explicitly exclude 0.1.0 / 0_1_0 false positives
    if re.search(r"(?<![0-9])0[._]1[._]0(?![0-9])", text):
        cleaned = re.sub(r"(?<![0-9])0[._]1[._]0(?![0-9])", "", text)
        return bool(RE_V1_0.search(cleaned))
    return bool(RE_V1_0.search(text))


def sanitize_segment(segment: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", segment.strip("/")) or "default"


def github_headers(accept: str = "application/vnd.github+json") -> dict[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def http_get_json(url: str) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers=github_headers())
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        print(f"[WARN] HTTP {exc.code} for {url}: {body}")
        return exc.code, None
    except Exception as exc:
        print(f"[WARN] Request failed for {url}: {exc}")
        return 0, None


def http_download_bytes(url: str, max_bytes: int = MAX_GIT_FILE_BYTES) -> tuple[bytes | None, int]:
    req = urllib.request.Request(url, headers=github_headers(accept="*/*"))
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            content_len = resp.headers.get("Content-Length")
            if content_len and content_len.isdigit() and int(content_len) > max_bytes:
                return None, int(content_len)
            chunks: list[bytes] = []
            total = 0
            while True:
                buf = resp.read(256 * 1024)
                if not buf:
                    break
                total += len(buf)
                if total > max_bytes:
                    return None, total
                chunks.append(buf)
            return b"".join(chunks), total
    except Exception as exc:
        print(f"[WARN] Download failed for {url}: {exc}")
        return None, 0


def load_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json_file(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def record_downloaded_file(
    rel_dest: Path,
    content: bytes | None,
    *,
    source_name: str,
    repo: str,
    ref: str,
    remote_path: str,
    download_url: str,
    remote_sha: str,
    size_hint: int,
    manifest: dict[str, Any],
    events: list[dict[str, Any]],
) -> None:
    abs_dest = RELEASED_DIR / rel_dest
    abs_dest.parent.mkdir(parents=True, exist_ok=True)

    if content is None:
        # File exceeded GitHub 90MB threshold: save a pointer file so local sync can fetch directly
        pointer_path = abs_dest.with_suffix(abs_dest.suffix + ".pointer.json")
        pointer_payload = {
            "type": "large_file_pointer",
            "source": source_name,
            "repo": repo,
            "ref": ref,
            "remote_path": remote_path,
            "download_url": download_url,
            "remote_sha": remote_sha,
            "size_bytes_hint": size_hint,
            "detected_at_utc": utc_now_iso(),
        }
        save_json_file(pointer_path, pointer_payload)
        rel_key = pointer_path.relative_to(RELEASED_DIR).as_posix()
        entry = {
            "source": source_name,
            "repo": repo,
            "ref": ref,
            "remote_path": remote_path,
            "local_path": f"released_json/{rel_key}",
            "download_url": download_url,
            "remote_sha": remote_sha,
            "sha256": None,
            "size_bytes": size_hint,
            "is_pointer": True,
            "updated_at_utc": utc_now_iso(),
        }
        manifest["files"][rel_key] = entry
        events.append(entry)
        print(f"[NEW-POINTER] {rel_key} ({size_hint} bytes, too large for git)")
        return

    abs_dest.write_bytes(content)
    digest = sha256_bytes(content)
    rel_key = abs_dest.relative_to(RELEASED_DIR).as_posix()
    entry = {
        "source": source_name,
        "repo": repo,
        "ref": ref,
        "remote_path": remote_path,
        "local_path": f"released_json/{rel_key}",
        "download_url": download_url,
        "remote_sha": remote_sha,
        "sha256": digest,
        "size_bytes": len(content),
        "is_pointer": False,
        "updated_at_utc": utc_now_iso(),
    }
    manifest["files"][rel_key] = entry
    events.append(entry)
    print(f"[NEW] {rel_key} ({len(content):,} bytes, sha256={digest[:12]})")


def check_ggg_official(
    state: dict[str, Any],
    manifest: dict[str, Any],
    events: list[dict[str, Any]],
    include_latest_non_1_0: bool,
) -> None:
    print("=== Checking GGG Official GitHub (grindinggear) ===")
    known_repos = set(state.setdefault("ggg_known_repos", []))
    repos_to_check: dict[str, dict[str, Any]] = {}

    status, org_repos = http_get_json(f"{GITHUB_API}/orgs/grindinggear/repos?per_page=100&sort=updated")
    if status == 200 and isinstance(org_repos, list):
        for r in org_repos:
            full_name = r.get("full_name", "")
            repo_name = r.get("name", "")
            if RE_GGG_POE2_REPO.search(repo_name):
                repos_to_check[full_name] = r
                if known_repos and full_name not in known_repos:
                    events.append(
                        {
                            "source": "GGG Official (New Repo)",
                            "repo": full_name,
                            "ref": r.get("default_branch", "main"),
                            "remote_path": "(new repository created)",
                            "local_path": "(metadata alert)",
                            "download_url": r.get("html_url", f"https://github.com/{full_name}"),
                            "size_bytes": 0,
                            "is_alert_only": True,
                            "updated_at_utc": utc_now_iso(),
                        }
                    )
        # Update baseline repo list
        state["ggg_known_repos"] = sorted(
            known_repos | {r.get("full_name", "") for r in org_repos if r.get("full_name")}
        )

    # Always ensure primary official PoE2 skilltree export repo is included
    default_primary = "grindinggear/poe2-skilltree-export"
    if default_primary not in repos_to_check:
        st, info = http_get_json(f"{GITHUB_API}/repos/{default_primary}")
        if st == 200 and isinstance(info, dict):
            repos_to_check[default_primary] = info
        else:
            print(f"[INFO] {default_primary} not publicly reachable (HTTP {st}); will keep retrying.")

    seen = state.setdefault("artifacts", {})

    for full_name, repo_meta in repos_to_check.items():
        short_repo = sanitize_segment(full_name.split("/")[-1])
        default_branch = repo_meta.get("default_branch") or "master"

        # 1) Check Releases
        st, releases = http_get_json(f"{GITHUB_API}/repos/{full_name}/releases?per_page=15")
        if st == 200 and isinstance(releases, list):
            for idx, rel in enumerate(releases):
                tag = rel.get("tag_name") or ""
                name = rel.get("name") or ""
                body = rel.get("body") or ""
                matched = is_v1_0_marker(tag) or is_v1_0_marker(name) or is_v1_0_marker(body[:400])
                if not matched and not (include_latest_non_1_0 and idx == 0):
                    continue

                rel_id = str(rel.get("id", tag))
                assets = rel.get("assets") or []
                downloaded_any = False

                for asset in assets:
                    a_name = asset.get("name", "")
                    a_url = asset.get("browser_download_url", "")
                    a_id = str(asset.get("id", a_name))
                    a_updated = asset.get("updated_at", "")
                    key = f"ggg_release_asset::{full_name}::{tag}::{a_name}"
                    sig = f"{a_id}:{a_updated}"
                    if seen.get(key) == sig:
                        downloaded_any = True
                        continue

                    if a_name.lower().endswith(".json"):
                        data, size = http_download_bytes(a_url)
                        rel_dest = Path(f"ggg_{short_repo}") / sanitize_segment(tag or rel_id) / sanitize_segment(a_name)
                        record_downloaded_file(
                            rel_dest,
                            data,
                            source_name="GGG Official Release",
                            repo=full_name,
                            ref=tag,
                            remote_path=a_name,
                            download_url=a_url,
                            remote_sha=sig,
                            size_hint=size,
                            manifest=manifest,
                            events=events,
                        )
                        seen[key] = sig
                        downloaded_any = True
                    elif a_name.lower().endswith(".zip"):
                        data, size = http_download_bytes(a_url)
                        if data:
                            try:
                                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                                    for member in zf.namelist():
                                        if member.lower().endswith(".json") and not member.endswith("/"):
                                            z_bytes = zf.read(member)
                                            clean_member = Path(*[sanitize_segment(p) for p in Path(member).parts])
                                            rel_dest = Path(f"ggg_{short_repo}") / sanitize_segment(tag or rel_id) / clean_member
                                            record_downloaded_file(
                                                rel_dest,
                                                z_bytes,
                                                source_name="GGG Official Release (ZIP)",
                                                repo=full_name,
                                                ref=tag,
                                                remote_path=f"{a_name}!/{member}",
                                                download_url=a_url,
                                                remote_sha=sig,
                                                size_hint=len(z_bytes),
                                                manifest=manifest,
                                                events=events,
                                            )
                                            downloaded_any = True
                                seen[key] = sig
                            except zipfile.BadZipFile:
                                print(f"[WARN] Bad zip asset: {a_name}")

                # Also inspect files at the release tag itself (e.g., data.json in repo root)
                if tag:
                    _scan_repo_tree_for_json(
                        full_name=full_name,
                        source_name="GGG Official Tag",
                        ref=tag,
                        dest_prefix=Path(f"ggg_{short_repo}") / sanitize_segment(tag),
                        require_v1_path=False,
                        state=state,
                        manifest=manifest,
                        events=events,
                    )

        # 2) Check Tags (in case GGG pushes a tag without creating a GitHub Release)
        st, tags = http_get_json(f"{GITHUB_API}/repos/{full_name}/tags?per_page=25")
        if st == 200 and isinstance(tags, list):
            for idx, tag_obj in enumerate(tags):
                tag_name = tag_obj.get("name", "")
                if is_v1_0_marker(tag_name) or (include_latest_non_1_0 and idx == 0):
                    _scan_repo_tree_for_json(
                        full_name=full_name,
                        source_name="GGG Official Tag",
                        ref=tag_name,
                        dest_prefix=Path(f"ggg_{short_repo}") / sanitize_segment(tag_name),
                        require_v1_path=False,
                        state=state,
                        manifest=manifest,
                        events=events,
                    )

        # 3) Check Branches (default branch + any 1.0 branch)
        st, branches = http_get_json(f"{GITHUB_API}/repos/{full_name}/branches?per_page=30")
        if st == 200 and isinstance(branches, list):
            for br in branches:
                br_name = br.get("name", "")
                commit_sha = (br.get("commit") or {}).get("sha", "")
                is_1_0_branch = is_v1_0_marker(br_name)
                if is_1_0_branch:
                    _scan_repo_tree_for_json(
                        full_name=full_name,
                        source_name="GGG Official Branch",
                        ref=br_name,
                        dest_prefix=Path(f"ggg_{short_repo}") / f"branch_{sanitize_segment(br_name)}",
                        require_v1_path=False,
                        state=state,
                        manifest=manifest,
                        events=events,
                    )
                elif br_name == default_branch:
                    # Check latest commit message on default branch for 1.0 announcement
                    br_key = f"ggg_default_commit::{full_name}::{br_name}"
                    if seen.get(br_key) != commit_sha:
                        c_st, commit_obj = http_get_json(
                            f"{GITHUB_API}/repos/{full_name}/commits/{urllib.parse.quote(commit_sha)}"
                        )
                        msg = ""
                        if c_st == 200 and isinstance(commit_obj, dict):
                            msg = ((commit_obj.get("commit") or {}).get("message") or "")
                        if is_v1_0_marker(msg) or include_latest_non_1_0:
                            _scan_repo_tree_for_json(
                                full_name=full_name,
                                source_name="GGG Official Default Branch",
                                ref=br_name,
                                dest_prefix=Path(f"ggg_{short_repo}") / f"branch_{sanitize_segment(br_name)}",
                                require_v1_path=False,
                                state=state,
                                manifest=manifest,
                                events=events,
                            )
                        seen[br_key] = commit_sha


def _scan_repo_tree_for_json(
    *,
    full_name: str,
    source_name: str,
    ref: str,
    dest_prefix: Path,
    require_v1_path: bool,
    state: dict[str, Any],
    manifest: dict[str, Any],
    events: list[dict[str, Any]],
    allowed_extensions: tuple[str, ...] = (".json",),
    path_prefixes: tuple[str, ...] = (),
) -> None:
    seen = state.setdefault("artifacts", {})
    encoded_ref = urllib.parse.quote(ref, safe="")
    st, tree_resp = http_get_json(
        f"{GITHUB_API}/repos/{full_name}/git/trees/{encoded_ref}?recursive=1"
    )
    if st != 200 or not isinstance(tree_resp, dict):
        return

    tree_items = tree_resp.get("tree") or []
    for item in tree_items:
        if item.get("type") != "blob":
            continue
        remote_path = item.get("path", "")
        lower_path = remote_path.lower()
        if not any(lower_path.endswith(ext) for ext in allowed_extensions):
            continue
        if path_prefixes and not any(remote_path.startswith(pfx) for pfx in path_prefixes):
            continue
        if require_v1_path and not is_v1_0_marker(remote_path):
            continue

        blob_sha = item.get("sha", "")
        artifact_key = f"blob::{full_name}::{ref}::{remote_path}"
        if seen.get(artifact_key) == blob_sha:
            continue

        raw_url = (
            f"https://raw.githubusercontent.com/{full_name}/"
            f"{urllib.parse.quote(ref, safe='/')}/{urllib.parse.quote(remote_path, safe='/')}"
        )
        data, size = http_download_bytes(raw_url)
        clean_rel = Path(*[sanitize_segment(p) for p in Path(remote_path).parts])
        rel_dest = dest_prefix / clean_rel
        record_downloaded_file(
            rel_dest,
            data,
            source_name=source_name,
            repo=full_name,
            ref=ref,
            remote_path=remote_path,
            download_url=raw_url,
            remote_sha=blob_sha,
            size_hint=size,
            manifest=manifest,
            events=events,
        )
        seen[artifact_key] = blob_sha


def check_pob_poe2(
    state: dict[str, Any],
    manifest: dict[str, Any],
    events: list[dict[str, Any]],
    include_latest_non_1_0: bool,
) -> None:
    full_name = "PathOfBuildingCommunity/PathOfBuilding-PoE2"
    print(f"=== Checking {full_name} (Test / Dev / Beta / 1.0 Branches) ===")

    st, branches = http_get_json(f"{GITHUB_API}/repos/{full_name}/branches?per_page=100")
    if st != 200 or not isinstance(branches, list):
        print(f"[WARN] Could not list branches for {full_name} (HTTP {st})")
        return

    seen = state.setdefault("artifacts", {})
    watched_branches: list[dict[str, Any]] = []
    for br in branches:
        name = br.get("name", "")
        if RE_POB_WATCH_BRANCH.search(name):
            watched_branches.append(br)

    print(f"[INFO] Watching {len(watched_branches)} PoB-PoE2 branch(es): {[b.get('name') for b in watched_branches]}")

    for br in watched_branches:
        br_name = br.get("name", "")
        commit_sha = (br.get("commit") or {}).get("sha", "")
        branch_key = f"pob_branch_tip::{br_name}"

        # Fast-path skip if branch tip commit hasn't changed since last scan (unless debug flag on)
        if seen.get(branch_key) == commit_sha and not include_latest_non_1_0:
            continue

        is_1_0_branch = is_v1_0_marker(br_name)
        dest_prefix = Path("pob_poe2") / sanitize_segment(br_name)

        # Scan TreeData & Data folders for 1.0 / 1_0 JSON (and tree.lua in 1_0 folder)
        _scan_repo_tree_for_json(
            full_name=full_name,
            source_name=f"PoB-PoE2 ({br_name})",
            ref=br_name,
            dest_prefix=dest_prefix,
            require_v1_path=(not is_1_0_branch and not include_latest_non_1_0),
            state=state,
            manifest=manifest,
            events=events,
            allowed_extensions=(".json", "tree.lua"),
            path_prefixes=("src/TreeData/", "TreeData/", "src/Data/", "Data/"),
        )

        # Early warning: inspect src/GameVersions.lua for "1_0" declaration
        for gv_path in ("src/GameVersions.lua", "GameVersions.lua"):
            gv_url = (
                f"https://raw.githubusercontent.com/{full_name}/"
                f"{urllib.parse.quote(br_name, safe='/')}/{gv_path}"
            )
            gv_bytes, _ = http_download_bytes(gv_url, max_bytes=2 * 1024 * 1024)
            if not gv_bytes:
                continue
            text = gv_bytes.decode("utf-8", errors="replace")
            if re.search(r'["\']1_0["\']|\b1_0\b', text):
                gv_key = f"pob_gameversions_1_0::{br_name}"
                gv_hash = sha256_bytes(gv_bytes)[:16]
                if seen.get(gv_key) != gv_hash:
                    seen[gv_key] = gv_hash
                    events.append(
                        {
                            "source": f"PoB-PoE2 Early Signal ({br_name})",
                            "repo": full_name,
                            "ref": br_name,
                            "remote_path": gv_path,
                            "local_path": "(GameVersions.lua mentions 1_0)",
                            "download_url": f"https://github.com/{full_name}/blob/{br_name}/{gv_path}",
                            "size_bytes": len(gv_bytes),
                            "is_alert_only": True,
                            "updated_at_utc": utc_now_iso(),
                        }
                    )
            break

        seen[branch_key] = commit_sha


def send_discord_notification(events: list[dict[str, Any]], is_test: bool = False) -> None:
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url:
        print("[WARN] DISCORD_WEBHOOK_URL is not set; skipping Discord notification.")
        return

    gh_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    repo_link = f"https://github.com/{gh_repo}/tree/main/released_json" if gh_repo else ""

    if is_test and not events:
        embed = {
            "title": "PoE 2 1.0 雲端監控測試成功",
            "description": (
                "GitHub Actions 與 Discord Webhook 連線正常！\n"
                "目前系統每 **10 分鐘** 在雲端自動巡檢一次：\n"
                "• GGG 官方 `grindinggear/poe2-skilltree-export`（及新 PoE 2 倉庫）\n"
                "• `PathOfBuildingCommunity/PathOfBuilding-PoE2` 測試／開發／1.0 分支"
            ),
            "color": 0x3498DB,
            "fields": [
                {"name": "檢查時間 (UTC)", "value": utc_now_iso(), "inline": True},
                {"name": "狀態", "value": "待命監控中（尚無新 1.0 釋出）", "inline": True},
            ],
            "footer": {"text": "PoE 2 1.0 Cloud Watcher • 本地零干擾隔離架構"},
        }
    else:
        lines: list[str] = []
        for ev in events[:15]:
            size_kb = (ev.get("size_bytes") or 0) / 1024
            size_txt = f" ({size_kb:,.1f} KB)" if size_kb > 0 else ""
            lines.append(
                f"• **[{ev['source']}]** `{ev['repo']}` @ `{ev['ref']}`\n"
                f"  檔案：`{ev['remote_path']}`{size_txt}\n"
                f"  已存入：`{ev['local_path']}`"
            )
        if len(events) > 15:
            lines.append(f"…另有 {len(events) - 15} 個檔案已同步至 `released_json/`。")

        desc = "\n".join(lines)
        if len(desc) > 3800:
            desc = desc[:3780] + "\n…（清單已截斷，請至 GitHub 檢視完整內容）"

        fields = [
            {"name": "偵測筆數", "value": str(len(events)), "inline": True},
            {"name": "偵測時間 (UTC)", "value": utc_now_iso(), "inline": True},
            {
                "name": "下一步（一鍵隔離導入）",
                "value": (
                    "回家或有空時，雙擊本地 **`sync_to_sandbox.bat`**，\n"
                    "即可將最新檔案安全拉取到 `C:\\PoE_Strategy_Suite\\sandbox_pob2_1_0\\`（完全不影響正式版 PoB）。"
                ),
                "inline": False,
            },
        ]
        if repo_link:
            fields.append({"name": "GitHub 檔案位置", "value": repo_link, "inline": False})

        embed = {
            "title": "🚨 偵測到 PoE 2 1.0 官方 / PoB 測試分支新 JSON 釋出！",
            "description": desc,
            "color": 0x2ECC71,
            "fields": fields,
            "footer": {"text": "PoE 2 1.0 Cloud Watcher • 已自動下載並提交至 released_json/"},
        }

    payload = json.dumps({"username": "PoE2 1.0 雲端監控哨兵", "embeds": [embed]}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            print(f"[OK] Discord notification sent (HTTP {resp.status}).")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        print(f"[ERROR] Discord webhook failed (HTTP {exc.code}): {body}", file=sys.stderr)
    except Exception as exc:
        print(f"[ERROR] Discord webhook error: {exc}", file=sys.stderr)


def main() -> int:
    force_test = os.environ.get("FORCE_TEST_DISCORD", "false").lower() == "true"
    include_latest_non_1_0 = os.environ.get("INCLUDE_LATEST_NON_1_0", "false").lower() == "true"

    RELEASED_DIR.mkdir(parents=True, exist_ok=True)
    state = load_json_file(
        STATE_FILE,
        {"schema_version": 1, "last_checked_utc": None, "ggg_known_repos": [], "artifacts": {}},
    )
    manifest = load_json_file(
        MANIFEST_FILE,
        {"schema_version": 1, "updated_at_utc": None, "files": {}},
    )

    events: list[dict[str, Any]] = []

    check_ggg_official(state, manifest, events, include_latest_non_1_0)
    check_pob_poe2(state, manifest, events, include_latest_non_1_0)

    # Only update state/manifest files on disk when real artifacts/baseline changed
    # so we don't generate noisy empty commits every 10 minutes!
    if events:
        state["last_checked_utc"] = utc_now_iso()
        manifest["updated_at_utc"] = utc_now_iso()
        save_json_file(STATE_FILE, state)
        save_json_file(MANIFEST_FILE, manifest)
        send_discord_notification(events, is_test=False)
        print(f"[DONE] Detected {len(events)} new PoE 2 1.0 update(s).")
    else:
        # Persist newly recorded branch tips or known GGG repos only if changed
        old_state = load_json_file(STATE_FILE, {})
        if (
            old_state.get("artifacts") != state.get("artifacts")
            or old_state.get("ggg_known_repos") != state.get("ggg_known_repos")
        ):
            state["last_checked_utc"] = utc_now_iso()
            save_json_file(STATE_FILE, state)
        if force_test:
            send_discord_notification([], is_test=True)
        print("[DONE] No new PoE 2 1.0 JSON releases detected in this check.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
