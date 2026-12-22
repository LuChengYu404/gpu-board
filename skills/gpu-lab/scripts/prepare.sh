#!/usr/bin/env bash
# Prepare one detached checkout from a local repository. COMMIT is written last.
set -euo pipefail
set -o noclobber
umask 077
die() { printf 'prepare: %s\n' "$1" >&2; exit 1; }
[[ $# == 4 ]] || die '用法：bash prepare.sh REPO_DIR FULL_COMMIT RUNS_DIR RUN_ID'
[[ -n $1 && -n $3 && ! $1$3 =~ [[:cntrl:]] ]] || die '目录参数无效'
[[ $2 =~ ^([0-9a-fA-F]{40}|[0-9a-fA-F]{64})$ ]] || die '请提供完整的 commit ID'
[[ $4 =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$ ]] || die 'RUN_ID 格式无效'

# Ignore inherited Git repository overrides. Do not fetch missing objects or
# invoke checkout hooks, submodule updates, or smudge filters (including LFS).
unset CDPATH GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_NAMESPACE
unset GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_CONFIG
unset GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS GIT_QUARANTINE_PATH
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ALLOW_PROTOCOL=''
export GIT_NO_LAZY_FETCH=1 GIT_NO_REPLACE_OBJECTS=1 GIT_LFS_SKIP_SMUDGE=1
repo=$(cd -P -- "$1" && pwd -P) || die '仓库目录不存在'
git_opts=(-c core.hooksPath=/dev/null -c core.fsmonitor= -c submodule.recurse=false)
g() { git "${git_opts[@]}" -C "$repo" "$@"; }
[[ $(g rev-parse --show-toplevel) == "$repo" ]] || die 'REPO_DIR 必须是 Git 工作区根目录'
sha=$(printf '%s' "$2" | tr 'A-F' 'a-f')
[[ $(g rev-parse --verify --quiet "${sha}^{commit}") == "$sha" ]] ||
    die '本地未找到该完整 commit，请先核对目标仓库和版本'
while IFS= read -r -d '' key; do
    [[ $key != *=* && ! $key =~ [[:cntrl:]] ]] || die '不支持的 Git 过滤器名称'
    git_opts+=(-c "${key%.*}.process=" -c "${key%.*}.smudge=cat" -c "${key%.*}.required=false")
done < <(g config --null --name-only --get-regexp '^filter\..*\.(process|smudge)$' || true)

# Resolve the nearest existing ancestor first. Reject a path under the source
# checkout even if a symlink points there and the final directories are missing.
base=$3
[[ $base == /* ]] || base="$(pwd -P)/$base"
suffix=''
while [[ ! -d $base ]]; do
    [[ ! -e $base && ! -L $base ]] || die '输出目录包含文件或失效链接'
    part=${base##*/}
    base=${base%/*}
    [[ -n $base ]] || base=/
    case "$part" in
        ''|.) ;;
        ..) die '请去除不存在目录后的 .. 路径段' ;;
        *) suffix="/$part$suffix" ;;
    esac
done
base=$(cd -P -- "$base" && pwd -P) || die '无法解析输出目录'
runs="${base%/}$suffix"
[[ "$runs/" != "${repo%/}/"* ]] || die '输出目录不得位于原仓库内'
[[ -n $runs ]] || runs=/
mkdir -p -- "$runs"
run="${runs%/}/$4"
mkdir -- "$run" || die '无法新建运行目录，请检查权限或改用未占用的 RUN_ID'
mkdir -- "$run/outputs"
g worktree add --detach "$run/code" "$sha" >&2
head=$(git "${git_opts[@]}" -C "$run/code" rev-parse --verify HEAD)
[[ $head == "$sha" ]] || die '工作区 HEAD 与目标 commit 不一致'
printf '%s\n' "$head" > "$run/COMMIT"
printf '%s\n' "$run"
