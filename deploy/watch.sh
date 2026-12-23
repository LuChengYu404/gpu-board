# Template expanded by render.py. Only the configured two Compose services are managed.
set -u
bp=__BOARD__
cp=__COLLECTOR__
bn=$bp-board-1
cn=$cp-collector-1
repo=ghcr.io/luchengyu404/gpu-board
br=$repo:stable
cr=$repo:collector-stable
failed=
log() { echo "$(date -u +%FT%TZ) $*"; }
state() {
    docker inspect -f '{{.Id}} {{.Image}} {{.Config.Image}} {{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{.State.Health.Status}}' "$1"
}
mounts() {
    docker inspect -f '{{range .Mounts}}{{if ne .Type "tmpfs"}}{{println .Name .Destination .RW}}{{end}}{{end}}' "$1" | sed '/^$/d' | sort
}
label() {
    docker image inspect -f "{{index .Config.Labels \"org.opencontainers.image.$2\"}}" "$1"
}
image_id() { docker image inspect -f '{{.Id}}' "$1"; }
pull() { docker pull -q "$1" >/dev/null; }
valid() { printf '%s\n' "$1" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+$'; }
upgrade() {
    valid "$1" && [ "$1" != "$2" ] && [ "$(printf '%s\n' "$1" "$2" | sort -V | tail -1)" = "$2" ]
}
setting() {
    # Pass two public settings as literal environment values, never as shell or YAML.
    docker inspect -f "{{range .Config.Env}}{{if eq (index (split . \"=\") 0) \"$1\"}}{{println .}}{{end}}{{end}}" "${2:-$cn}" | sed "1s/^$1=//"
}
apply_board() {
    docker compose -p "$bp" -f - up -d --no-deps --no-build --pull never --force-recreate --wait --wait-timeout 100 board <<'BOARD'
__BOARD_YAML__
BOARD
}
apply_collector() {
    docker compose -p "$cp" -f - up -d --no-deps --no-build --pull never --force-recreate --wait --wait-timeout 90 collector <<'COLLECTOR'
__COLLECTOR_YAML__
COLLECTOR
}
deploy_pair() {
    if [ "$ob" != "$nb" ]; then
        changed_b=1
        apply_board && [ "$(state "$bn" | cut -d' ' -f2,6)" = "$nb healthy" ] || return 1
    fi
    if [ "$oc" != "$nc" ]; then
        [ "$(state "$cn")" = "$cs" ] && [ "$(image_id "$cr")" = "$nc" ] || return 1
        changed_c=1
        apply_collector || return 1
    fi
    [ "$(state "$bn" | cut -d' ' -f2,6)" = "$nb healthy" ] &&
    [ "$(state "$cn" | cut -d' ' -f2,6)" = "$nc healthy" ]
}
restore() {
    errors=0
    if [ "$changed_b" = 1 ]; then
        docker tag "$ob" "$br" && apply_board &&
            [ "$(state "$bn" | cut -d' ' -f2,6)" = "$ob healthy" ] || errors=1
    fi
    if [ "$changed_c" = 1 ]; then
        docker tag "$oc" "$cr" && apply_collector &&
            [ "$(state "$cn" | cut -d' ' -f2,6)" = "$oc healthy" ] || errors=1
    fi
    [ "$errors" = 0 ]
}
check() {
    bs=$(state "$bn") && cs=$(state "$cn") || return 1
    set -- $bs
    [ "$#" = 6 ] && [ "$3 $4 $5 $6" = "$br $bp board healthy" ] || { log 'skip: board pinned or unhealthy'; return 0; }
    ob=$2
    set -- $cs
    [ "$#" = 6 ] && [ "$3 $4 $5 $6" = "$cr $cp collector healthy" ] || { log 'skip: collector pinned or unhealthy'; return 0; }
    oc=$2
    [ "$(mounts "$bn")" = "$(printf '%s\n' "${bp}_board_config_v1 /config false" "${bp}_board_data /data true" | sort)" ] &&
        [ "$(mounts "$cn")" = "${cp}_vault /vault false" ] ||
        { log 'skip: unexpected mounts'; return 0; }
    [ "$(setting BOARD_ORIGIN "$bn")" = 'https://__IP__:8787' ] || { log 'skip: unexpected board origin'; return 0; }
    COLLECTOR_JSON=$(setting COLLECTOR_JSON)
    COLLECTOR_CA_PEM=$(setting COLLECTOR_CA_PEM)
    [ -n "$COLLECTOR_JSON" ] && [ -n "$COLLECTOR_CA_PEM" ] || { log 'skip: settings missing'; return 0; }
    export COLLECTOR_JSON COLLECTOR_CA_PEM
    old_b=$(label "$ob" version) && old_c=$(label "$oc" version) || return 1
    pull "$br" && nb=$(image_id "$br") && new=$(label "$nb" version) && valid "$new" || return 1
    if [ "$ob" = "$nb" ] && [ "$old_c" = "$new" ] &&
        [ "$(label "$oc" revision)" = "$(label "$nb" revision)" ]; then
        log "unchanged board and collector $new"
        return 0
    fi
    [ "$failed" != "$nb" ] || { log 'skip: previous failure'; return 0; }
    [ "$ob" = "$nb" ] || upgrade "$old_b" "$new" || { log 'skip: board version'; return 0; }
    pull "$repo:$new" && [ "$(image_id "$repo:$new")" = "$nb" ] || return 1
    pull "$repo:collector-$new" && nc=$(image_id "$repo:collector-$new") || return 1
    [ "$oc" = "$nc" ] || upgrade "$old_c" "$new" || { log 'skip: collector version'; return 0; }
    revision=$(label "$nb" revision) || return 1
    printf '%s\n' "$revision" | grep -Eq '^[0-9a-f]{40}$' &&
        [ "$(label "$nb" title)" = gpu-board ] &&
        [ "$(label "$nc" title)" = gpu-board-collector ] &&
        [ "$(label "$nc" version)" = "$new" ] &&
        [ "$(label "$nc" revision)" = "$revision" ] || { log 'skip: inconsistent pair'; return 1; }
    pull "$cr" && [ "$(image_id "$cr")" = "$nc" ] && [ "$(image_id "$br")" = "$nb" ] || return 1
    [ "$(state "$bn")" = "$bs" ] && [ "$(state "$cn")" = "$cs" ] || return 1
    docker tag "$ob" "$bp-local:previous" && docker tag "$oc" "$cp-local:previous" || return 1
    changed_b=0
    changed_c=0
    log "updating board $old_b and collector $old_c to $new"
    if deploy_pair; then
        log "healthy board and collector $new $revision"
        return 0
    fi
    failed=$nb
    log 'update failed; restoring changed services'
    restore && log "restored board $old_b and collector $old_c" || { log 'ROLLBACK FAILED'; return 1; }
}
while :; do
    check || log 'check failed; see preceding error'
    sleep 300
done
