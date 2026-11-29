#!/usr/bin/env bash
# Loaded by BOT_start.sh with the DCBOT control lock held.

read_public_release() {
    python3 -I -B - <<'PY'
import json
import re
import sys
from urllib.request import Request, urlopen

url = "https://api.github.com/repos/Yu-Te-FFG201/201DCBot_AI_sisters_ZH/releases/latest"
try:
    with urlopen(Request(url, headers={"User-Agent": "DC-Sounder/Linux-update",
                                      "Accept": "application/vnd.github+json"}), timeout=8) as response:
        release = json.loads(response.read(2 * 1024**2))
    tag = release["tag_name"]
    if not re.fullmatch(r"v(0|[1-9][0-9]{0,4})(\.(0|[1-9][0-9]{0,4})){2}", tag):
        raise ValueError
    if release.get("draft") is not False or release.get("prerelease") is not False:
        raise ValueError
    print(tag)
except (OSError, ValueError, TypeError, KeyError):
    print("無法取得公開 GitHub 的正式版本；未更新。", file=sys.stderr)
    sys.exit(1)
PY
}

fetch_public_release() {
    local url='https://github.com/Yu-Te-FFG201/201DCBot_AI_sisters_ZH.git'
    local origin
    origin=$(git remote get-url origin) || return
    [[ "$origin" == "$url" || "$origin" == "${url%.git}" ]] || {
        echo "origin 不是正式的公開倉庫；未更新。" >&2
        return 1
    }
    GIT_TERMINAL_PROMPT=0 timeout 45 git fetch --atomic --no-tags --no-recurse-submodules "$url" \
        refs/heads/main:refs/remotes/origin/main "refs/tags/$1:refs/tags/$1"
}

backup_public_update_memories() {
    timeout 30 python3 -I -B - "$PROJECT_DIR/data" "$1" <<'PY'
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

source, backup = map(Path, sys.argv[1:])
for db in sorted(source.rglob("*.sqlite3")):
    if not db.is_file():
        continue
    destination = backup / db.relative_to(source)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as reader,
          closing(sqlite3.connect(destination)) as writer):
        reader.backup(writer)
PY
}

public_update_preflight() {
    local stage="$1" commit="$2"
    shift 2
    git archive "$commit" | tar -xf - -C "$stage" || return
    local path
    for path in "$@"; do
        [[ "$path" == bot/*.py && -f "$PROJECT_DIR/$path" && ! -L "$PROJECT_DIR/$path" ]] || continue
        cp -- "$PROJECT_DIR/$path" "$stage/$path" || return
    done
    [[ ! -f "$PROJECT_DIR/.env" ]] || ln -s -- "$PROJECT_DIR/.env" "$stage/.env" || return
    (
        cd "$stage"
        env -u DC_SOUNDER_PROFILE_DIR -u PYTHONPATH "$PROJECT_DIR/.venv/bin/python" -B -m bot.preflight
    )
}

wait_updated_bot() {
    local attempt
    for ((attempt=0; attempt<25; attempt++)); do
        session_exists || return 1
        "$PROJECT_DIR/run.sh" --health >/dev/null 2>&1 && return 0
        sleep 2
    done
    return 1
}

update_public() (
    umask 077
    local check_only=0
    if [[ $# == 1 && "$1" == --check ]]; then
        check_only=1
    elif [[ $# != 0 ]]; then
        echo "用法：$0 update [--check]" >&2
        return 2
    fi
    cd "$PROJECT_DIR"
    [[ "$(git rev-parse --show-toplevel 2>/dev/null)" == "$PROJECT_DIR" ]] || {
        echo "找不到此專案的 Git 歷史；請用 git clone 取得原始碼後再更新。" >&2; return 1;
    }
    [[ "$(git symbolic-ref --quiet --short HEAD)" == main ]] || {
        echo "正式目錄必須在 main 分支；未更新。" >&2; return 1;
    }
    [[ ! -e "$(git rev-parse --git-path MERGE_HEAD)" &&
       ! -d "$(git rev-parse --git-path rebase-merge)" &&
       ! -d "$(git rev-parse --git-path rebase-apply)" ]] || {
        echo "有尚未完成的 Git 操作；未更新。" >&2; return 1;
    }
    local old tag new path parent mode
    local -a changed local_edits=() keep=() replace=()
    old=$(git rev-parse HEAD)
    tag=$(read_public_release) || return
    [[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 1
    fetch_public_release "$tag" || return
    new=$(git rev-parse --verify "refs/tags/$tag^{commit}") || return
    if ! git merge-base --is-ancestor "$new" refs/remotes/origin/main; then
        echo "發布標籤不在公開 main 歷史上；未更新。" >&2
        return 1
    fi
    if [[ "$old" == "$new" ]]; then
        echo "正式版已是 $tag，無需重啟。"
        return 0
    fi
    if git merge-base --is-ancestor "$new" "$old" &&
       git merge-base --is-ancestor "$old" refs/remotes/origin/main; then
        echo "目前原始碼包含 $tag，且比該正式版新；不降級、不重啟。"
        return 0
    fi
    if ! git merge-base --is-ancestor "$old" "$new"; then
        echo "版本不在可直接前進的公開 main 歷史上；未更新。" >&2
        return 1
    fi
    git diff --cached --quiet || { echo "有已暫存的本機改動；未更新。" >&2; return 1; }

    mapfile -d '' -t changed < <(git diff --name-only --no-renames -z "$old" "$new")
    mapfile -d '' -t local_edits < <(git diff --name-only -z)
    for path in "${changed[@]}"; do
        case "$path" in
            requirements*.txt|stt/requirements*.txt)
                echo "新版變更了依賴清單，請先確認相依版本；未更新。" >&2; return 1 ;;
            README.md|.gitignore|.gitattributes|.env.example|BOT_start.sh|run.sh|bot/*.py|bot/web/*.js|bot/web/*.css|bot/web/*.html|bot/web/*.png|deploy/*.py|deploy/update_public.sh|stt/*.py|docs/*.md) ;;
            *) printf '新版包含不在部署範圍的檔案：%q；未更新。\n' "$path" >&2; return 1 ;;
        esac
        # Do not overwrite ignored local files or traverse private symlinks.
        parent="$path"
        while [[ "$parent" == */* ]]; do
            parent=${parent%/*}
            if [[ -L "$parent" || ( -e "$parent" && ! -d "$parent" ) ]]; then
                printf '本機路徑不允許覆寫：%q；未更新。\n' "$parent" >&2; return 1
            fi
        done
        mode=$(git ls-tree "$new" -- "$path")
        if [[ -L "$path" || ( -n "$mode" && "$mode" != 100644* && "$mode" != 100755* ) ]] ||
           { [[ -e "$path" ]] && ! git cat-file -e "$old:$path"; }; then
            printf '本機與新版路徑不相容：%q；未更新。\n' "$path" >&2; return 1
        fi
        if ! git diff --quiet -- "$path"; then
            case "$path" in
                README.md|bot/web/favicon.png)
                    [[ -f "$path" ]] || { echo "本機覆寫檔不是一般檔案；未更新。" >&2; return 1; }
                    keep+=("$path"); continue ;;
            esac
            printf '新版與本機設定或程式改動重疊：%q；未更新。\n' "$path" >&2; return 1
        fi
        replace+=("$path")
    done
    printf '可更新到 %s（%s -> %s）。\n' "$tag" "${old:0:7}" "${new:0:7}"
    if ((check_only)); then
        echo "僅檢查，未改動程式或重啟 DCBOT。"
        return 0
    fi
    local instance="$PROJECT_DIR/logs/dc_sounder.instance.lock"
    if ! session_exists && [[ -f "$instance" ]] && ! flock -n "$instance" true; then
        echo "有未受 screen 管理的 DCBOT 正在執行；未更新。" >&2
        return 1
    fi

    local work backup base phase=prepare was_running=0 finished=0
    local -a touched_overrides=()
    base="${PROJECT_DIR}_backups"
    mkdir -p -- "$base"
    backup=$(mktemp -d "$base/public-update.$tag.XXXXXX")
    work=$(mktemp -d)

    # Restore only the paths switched by this command, not the whole worktree.
    restore_public_update() {
        local rc=$? head file
        trap - EXIT INT TERM HUP
        if [[ "$phase" != prepare && "$finished" == 0 ]]; then
            echo "更新未完成，嘗試恢復原程式。" >&2
            if session_exists && ! stop_bot; then
                echo "無法停止新版，未覆寫執行中的程式。" >&2
                return 1
            fi
            head=$(git rev-parse HEAD)
            if [[ "$head" == "$new" ]]; then
                if ((${#replace[@]})); then
                    git --literal-pathspecs restore --source="$old" --staged --worktree -- "${replace[@]}" || return 1
                fi
                git read-tree "$old" && git update-ref -m 'Roll back failed public deployment' HEAD "$old" "$new" || return 1
            elif [[ "$head" != "$old" ]]; then
                echo "Git 版本被其他操作變更，請人工檢查。" >&2
                return 1
            elif ! git diff --cached --quiet ||
                 { ((${#replace[@]})) && ! git --literal-pathspecs diff --quiet -- "${replace[@]}"; }; then
                echo "程式目錄已有其他改動，為避免覆寫請人工檢查。" >&2
                return 1
            fi
            for file in "${touched_overrides[@]}"; do
                cp -p -- "$backup/local/$file" "$file" || return 1
            done
            if ((was_running)); then
                DC_SOUNDER_SKIP_AUX_START=1 start_bot && wait_updated_bot || {
                    echo "原版本未能恢復就緒，請檢查 DCBOT 日誌。" >&2; return 1;
                }
                echo "已恢復原版本，原記憶未覆寫。"
            fi
        fi
        rm -rf -- "$work"
        if ((rc)); then printf '本機備份：%s\n' "$backup" >&2; fi
        return "$rc"
    }
    trap restore_public_update EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM HUP

    public_update_preflight "$work" "$new" "${local_edits[@]}" || return
    for path in "${keep[@]}"; do
        mkdir -p -- "$backup/local/$(dirname "$path")"
        cp -p -- "$path" "$backup/local/$path"
    done
    printf 'before=%s\nafter=%s\nrelease=%s\n' "$old" "$new" "$tag" >"$backup/versions.txt"
    if session_exists; then
        stop_bot || return
        was_running=1
    fi
    if [[ -f "$instance" ]] && ! flock -n "$instance" true; then
        echo "DCBOT 尚未釋放程序鎖；未更新。" >&2
        return 1
    fi
    phase=stopped
    backup_public_update_memories "$backup/data" || return
    [[ "$(git rev-parse HEAD)" == "$old" ]] && git diff --cached --quiet || return 1
    for path in "${replace[@]}"; do
        git --literal-pathspecs diff --quiet -- "$path" || return 1
        # Normalize only paths verified unchanged against HEAD. A fast-forward
        # can otherwise reject a file whose only difference is CRLF.
        if git cat-file -e "$old:$path"; then
            git --literal-pathspecs restore --source="$old" --worktree -- "$path" || return
        fi
    done
    for path in "${keep[@]}"; do
        cmp -s -- "$backup/local/$path" "$path" || return 1
        touched_overrides+=("$path")
        git --literal-pathspecs restore --source="$old" --worktree -- "$path" || return
    done
    git merge --ff-only --no-autostash --no-overwrite-ignore "$new" || return
    for path in "${keep[@]}"; do cp -p -- "$backup/local/$path" "$path" || return; done
    if ((was_running)); then
        DC_SOUNDER_SKIP_AUX_START=1 start_bot && wait_updated_bot || return 1
    else
        echo "DCBOT 原本已停止，更新後維持停止。"
    fi
    finished=1
    printf '已更新到 %s。本機備份：%s\n' "$tag" "$backup"
)
