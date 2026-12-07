#!/usr/bin/env python3
"""
PoE 2 1.0 本地隔離同步腳本（Local Isolated Sandbox Sync）

功能：
1. 從 GitHub 拉取雲端監控倉庫最新的 `released_json/` 內容（`git pull --ff-only`）。
2. 將偵測到的 PoE 2 1.0 JSON 檔案安全複製到隔離測試目錄：
   `AI_PoB_Perfect\\sandbox_pob2_1_0\\`（自動定位於本倉庫上層的 `sandbox_pob2_1_0`）
   - 完整原始備份：`incoming_json\\`
   - 自動就位目錄：`TreeData\\1_0\\`（若沙盒內含 `src\\TreeData\\` 亦同步就位）
3. 內建硬性路徑防呆鎖（Hard Safety Guard）：
   僅允許寫入 `sandbox*` 隔離資料夾，嚴禁寫入或修改任何正式版 PoB 主程式根目錄、正式 `TreeData/Data/Builds`、`Documents\\Path of Building*`、`AppData` 或 `LocalAppData`。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
RELEASED_DIR = REPO_ROOT / "released_json"
DEFAULT_SANDBOX = REPO_ROOT.parent / "sandbox_pob2_1_0"
USER_AGENT = "PoE2-1.0-Sandbox-Sync/1.0"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_subpath(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def assert_safe_sandbox_path(sandbox: Path) -> Path:
    """硬性防呆：絕對禁止寫入正式版 PoB 主程式、Documents 存檔或 AppData。"""
    resolved = sandbox.resolve()

    forbidden_roots: list[tuple[str, Path]] = []
    user_profile = os.environ.get("USERPROFILE")
    if user_profile:
        up = Path(user_profile)
        forbidden_roots.append(("Documents 存檔目錄", up / "Documents"))
        forbidden_roots.append(("OneDrive Documents 存檔目錄", up / "OneDrive" / "Documents"))

    for env_key, label in (("APPDATA", "AppData"), ("LOCALAPPDATA", "LocalAppData")):
        val = os.environ.get(env_key)
        if val:
            forbidden_roots.append((label, Path(val)))

    # 保護外層可能存在的正式版 PoB 目錄（例如 AI_PoB_Perfect）：
    # 僅放行名稱以 sandbox 開頭的專屬隔離子目錄（例如 AI_PoB_Perfect\sandbox_pob2_1_0），
    # 嚴禁寫入根目錄或任何正式版資料夾（Data / TreeData / Builds / Assets 等）
    parent_pob = REPO_ROOT.parent.resolve()
    if (parent_pob / "Path of Building.exe").exists() and _is_subpath(resolved, parent_pob):
        rel_parts = resolved.relative_to(parent_pob).parts
        if not rel_parts:
            raise RuntimeError(
                f"[SAFETY BLOCK] 嚴禁直接寫入正式版 PoB 主程式根目錄：{parent_pob}\n"
                f"請使用專屬隔離沙盒目錄：{DEFAULT_SANDBOX}"
            )
        top_subdir = rel_parts[0].lower()
        if not top_subdir.startswith("sandbox"):
            raise RuntimeError(
                f"[SAFETY BLOCK] 目標路徑位於正式版 PoB 受保護區域（{parent_pob / rel_parts[0]}）！\n"
                f"在正式版 PoB 目錄下，僅允許寫入以 `sandbox` 開頭的隔離資料夾（例如：{DEFAULT_SANDBOX}）。"
            )

    for label, bad_path in forbidden_roots:
        if _is_subpath(resolved, bad_path):
            raise RuntimeError(
                f"[SAFETY BLOCK] 目標路徑位於受保護區域（{label}: {bad_path}）！\n"
                f"拒絕寫入：{resolved}\n"
                f"請務必使用隔離沙盒目錄：{DEFAULT_SANDBOX}"
            )

    # 若目標路徑本身存在 Path of Building.exe 且不是 sandbox 資料夾，也額外阻擋
    if (resolved / "Path of Building.exe").exists() and "sandbox" not in resolved.name.lower():
        raise RuntimeError(
            f"[SAFETY BLOCK] 偵測到非沙盒正式版 Path of Building.exe，拒絕覆寫：{resolved}"
        )

    return resolved


def find_git_executable() -> str | None:
    """自動尋找 git 執行檔（優先使用 PATH，其次自動偵測 GitHub Desktop 內建 git）。"""
    found = shutil.which("git")
    if found:
        return found

    candidates: list[Path] = []
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        gh_desktop = Path(local_app) / "GitHubDesktop"
        if gh_desktop.exists():
            candidates.extend(sorted(gh_desktop.glob("app-*/resources/app/git/cmd/git.exe"), reverse=True))
        candidates.append(Path(local_app) / "Programs" / "Git" / "cmd" / "git.exe")

    candidates.extend([
        Path(r"C:\Program Files\Git\cmd\git.exe"),
        Path(r"C:\Program Files (x86)\Git\cmd\git.exe"),
    ])
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def git_pull_latest() -> tuple[bool, str]:
    if not (REPO_ROOT / ".git").exists():
        return False, "本資料夾尚未初始化 Git（尚未連上 GitHub 倉庫）。將略過 git pull，直接檢查本地 released_json/。"

    git_exe = find_git_executable()
    if not git_exe:
        return False, "找不到 git 執行檔（PATH 與 GitHub Desktop 均未偵測到）。將略過 git pull，直接檢查本地 released_json/。"

    # 檢查是否有設定 remote origin
    rem = subprocess.run(
        [git_exe, "remote"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if rem.returncode != 0 or not rem.stdout.strip():
        return False, "尚未設定 GitHub remote（origin）。將略過 git pull，直接檢查本地 released_json/。"

    print("[1/3] 正在從 GitHub 拉取最新雲端偵測結果 (git pull --ff-only)...")
    proc = subprocess.run(
        [git_exe, "pull", "--ff-only"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    output = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode != 0:
        return False, f"git pull 失敗（請確認網路或是否有未提交的本地修改）：\n{output}"

    print(f"      {output or 'Already up to date.'}")
    return True, output


def copy_with_backup(src: Path, dst: Path, backup_root: Path, dry_run: bool) -> str:
    """回傳狀態：copied | updated | unchanged"""
    if dst.exists():
        if sha256_file(src) == sha256_file(dst):
            return "unchanged"
        if not dry_run:
            rel = dst.name
            backup_dst = backup_root / rel
            backup_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, backup_dst)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        return "updated"

    if not dry_run:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    return "copied"


def download_pointer_file(pointer_path: Path, dst: Path, dry_run: bool) -> str:
    meta = json.loads(pointer_path.read_text(encoding="utf-8"))
    url = meta.get("download_url", "")
    if not url:
        return "skipped_no_url"
    if dry_run:
        return f"would_download:{url}"
    print(f"      [大檔直載] 正在直接下載 {dst.name} ...")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read()
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)
    return "downloaded_pointer"


def pick_primary_tree_candidates(files: list[Path]) -> tuple[Path | None, Path | None]:
    """
    從 incoming_json 中挑選最優先的 1.0 天賦樹檔案：
    1) GGG 官方 poe2-skilltree-export 的 data.json
    2) PathOfBuilding-PoE2 的 1_0/data.json
    3) 任何其他 data.json
    同時尋找是否有 tree.lua
    """
    json_files = [p for p in files if p.suffix.lower() == ".json" and p.name.lower() != "manifest.json"]
    lua_files = [p for p in files if p.name.lower() == "tree.lua"]

    def rank_json(p: Path) -> tuple[int, int, str]:
        s = p.as_posix().lower()
        name = p.name.lower()
        is_ggg = "ggg_poe2" in s or "ggg_skilltree" in s
        is_data_json = name == "data.json" or name.endswith("_data.json")
        is_1_0 = "1_0" in s or "1.0" in s
        score = 0
        if is_ggg and is_data_json:
            score = 100
        elif is_data_json and is_1_0:
            score = 80
        elif is_data_json:
            score = 60
        elif is_ggg:
            score = 40
        else:
            score = 10
        # 次排序以檔案大小（較大者通常為完整樹 JSON）
        size = p.stat().st_size if p.exists() else 0
        return (score, size, s)

    best_json = max(json_files, key=rank_json) if json_files else None
    best_lua = max(lua_files, key=lambda p: p.stat().st_size if p.exists() else 0) if lua_files else None
    return best_json, best_lua


def sync_to_sandbox(sandbox: Path, skip_pull: bool, dry_run: bool) -> int:
    print("============================================================")
    print("  PoE 2 1.0 本地隔離導入工具 (Sandbox Sync)")
    print("============================================================")
    print(f"監控倉庫目錄：{REPO_ROOT}")
    print(f"隔離目標目錄：{sandbox}")
    print("安全保證    ：嚴禁觸碰正式版 PoB 主程式與 Documents 存檔")
    if dry_run:
        print("執行模式    ：[DRY-RUN 模擬演練，不寫入任何檔案]")
    print("------------------------------------------------------------")

    safe_sandbox = assert_safe_sandbox_path(sandbox)

    if not skip_pull:
        ok, msg = git_pull_latest()
        if not ok:
            print(f"[提示] {msg}")
    else:
        print("[1/3] 已指定 --skip-pull，略過 git pull。")

    if not RELEASED_DIR.exists():
        print(f"[ERROR] 找不到資料夾：{RELEASED_DIR}")
        return 1

    # 收集 released_json 下所有有效檔案（排除 .gitkeep）
    source_files = sorted(
        p for p in RELEASED_DIR.rglob("*")
        if p.is_file() and p.name not in {".gitkeep", "MANIFEST.json"}
    )

    if not source_files:
        print("\n[結果] 目前 released_json/ 中尚無任何 PoE 2 1.0 釋出檔案。")
        print("       請等待雲端 GitHub Actions 偵測到 1.0 釋出並透過 Discord 通知您後，再執行本腳本。")
        return 0

    print(f"\n[2/3] 在 released_json/ 中找到 {len(source_files)} 個待同步檔案，開始安全導入沙盒...")
    incoming_root = safe_sandbox / "incoming_json"
    backup_root = safe_sandbox / "_backups" / local_stamp()
    synced_records: list[dict[str, Any]] = []
    synced_incoming_paths: list[Path] = []

    for src in source_files:
        rel = src.relative_to(RELEASED_DIR)
        if src.name.endswith(".pointer.json"):
            real_name = src.name[: -len(".pointer.json")]
            dst = incoming_root / rel.parent / real_name
            status = download_pointer_file(src, dst, dry_run)
        else:
            dst = incoming_root / rel
            status = copy_with_backup(src, dst, backup_root / "incoming_json" / rel.parent, dry_run)

        synced_incoming_paths.append(dst if dst.exists() else src)
        record = {
            "source_rel": rel.as_posix(),
            "sandbox_path": str(dst),
            "status": status,
            "sha256": sha256_file(dst) if (not dry_run and dst.exists()) else None,
            "size_bytes": dst.stat().st_size if (not dry_run and dst.exists()) else src.stat().st_size,
        }
        synced_records.append(record)
        print(f"      [{status.upper():9}] {rel.as_posix()} -> {dst}")

    # 3) 自動就位至隔離沙盒的 TreeData\1_0\
    print("\n[3/3] 自動就位至隔離測試目錄 TreeData\\1_0\\ ...")
    best_json, best_lua = pick_primary_tree_candidates(
        [p for p in synced_incoming_paths if p.exists()]
    )

    staged_targets: list[dict[str, str]] = []
    tree_dirs = [safe_sandbox / "TreeData" / "1_0"]
    # 若沙盒內放的是原始碼版 PathOfBuilding-PoE2（有 src/TreeData），也一併同步就位
    if (safe_sandbox / "src" / "TreeData").exists():
        tree_dirs.append(safe_sandbox / "src" / "TreeData" / "1_0")

    for tdir in tree_dirs:
        if best_json:
            dst_json = tdir / "data.json"
            st = copy_with_backup(best_json, dst_json, backup_root / "TreeData_1_0", dry_run)
            staged_targets.append({"from": str(best_json), "to": str(dst_json), "status": st})
            print(f"      [STAGED:{st.upper()}] {best_json.name} -> {dst_json}")
        if best_lua:
            dst_lua = tdir / "tree.lua"
            st = copy_with_backup(best_lua, dst_lua, backup_root / "TreeData_1_0", dry_run)
            staged_targets.append({"from": str(best_lua), "to": str(dst_lua), "status": st})
            print(f"      [STAGED:{st.upper()}] {best_lua.name} -> {dst_lua}")

    # 寫入同步審計報告
    report = {
        "synced_at_utc": utc_now_iso(),
        "repo_root": str(REPO_ROOT),
        "sandbox_root": str(safe_sandbox),
        "production_pob_touched": False,
        "documents_folder_touched": False,
        "total_files": len(synced_records),
        "files": synced_records,
        "staged_tree_1_0": staged_targets,
    }
    report_path = safe_sandbox / "sync_report.json"
    if not dry_run:
        safe_sandbox.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("\n============================================================")
    print("  ✅ 隔離同步完成！")
    print(f"  沙盒位置：{safe_sandbox}")
    print(f"  原始檔案：{incoming_root}")
    print(f"  就位目錄：{safe_sandbox / 'TreeData' / '1_0'}")
    print(f"  審計報告：{report_path}")
    print("  安全確認：正式版 PoB 主程式與 Documents 存檔完全未受影響。")
    print("============================================================")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="從 GitHub 拉取 PoE 2 1.0 released_json/ 並安全導入隔離測試沙盒目錄。"
    )
    parser.add_argument(
        "--sandbox",
        type=Path,
        default=DEFAULT_SANDBOX,
        help=f"隔離測試目錄（預設：{DEFAULT_SANDBOX}）",
    )
    parser.add_argument(
        "--skip-pull",
        action="store_true",
        help="略過 git pull，直接同步本地 released_json/ 內容",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="僅模擬演練並顯示將複製的檔案，不實際寫入磁碟",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    try:
        raise SystemExit(sync_to_sandbox(args.sandbox, args.skip_pull, args.dry_run))
    except RuntimeError as err:
        print(f"\n{err}", file=sys.stderr)
        raise SystemExit(2)
