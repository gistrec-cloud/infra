#!/usr/bin/env bash
# Back up every registered app .env (and auth-users login file, knob
# auth_users: true) into 1Password (one Document per file), so a dead host
# never takes app secrets with it. What to back up
# comes from ansible/apps.yml — the registry survives any single host; the
# hosts themselves are only audited for env-looking files that are NOT
# registered (drift = warning + non-zero exit).
#
# Idempotent: re-run after any secret change — changed items are updated in
# place (keeping item history), unchanged ones are skipped.
#
# Usage:
#   scripts/backup-envs.sh            # everything in apps.yml
#   scripts/backup-envs.sh russia-03  # only apps on the named host(s)
#   scripts/backup-envs.sh --list     # show the plan, read nothing
#
# Hosts/users/keys come from the gitignored ansible inventory; the app layout
# from the gitignored apps.yml. Nothing secret lives in this script.
set -euo pipefail

VAULT="Gistrec Cloud"
TAG="dotenv-backup"
# germany-02 is not our box (netdata only) — never read files there.
EXCLUDE="germany-02"

# Colour only on a terminal, per stream (NO_COLOR honoured): changed = green,
# unchanged = dim, FAIL = red, WARN = yellow.
c_ok="" c_dim="" c_end="" c_fail="" c_warn="" c_eend=""
if [ -z "${NO_COLOR:-}" ]; then
  [ -t 1 ] && { c_ok=$'\033[1;32m'; c_dim=$'\033[2m'; c_end=$'\033[0m'; }
  [ -t 2 ] && { c_fail=$'\033[1;31m'; c_warn=$'\033[33m'; c_eend=$'\033[0m'; }
fi

cd "$(dirname "$0")/../ansible"
REG="apps.yml"
[ -f "$REG" ] || { echo "${c_fail}FAIL: $REG not found — copy apps.yml.example and fill it in${c_eend}" >&2; exit 1; }

list_only=false
filter=()
for arg in "$@"; do
  case "$arg" in
    --list) list_only=true ;;
    *) filter+=("$arg") ;;
  esac
done
in_filter() {
  [ ${#filter[@]} -eq 0 ] && return 0
  local x; for x in "${filter[@]}"; do [ "$x" = "$1" ] && return 0; done
  return 1
}

# One inventory read for the whole run, with a dummy vault password so ansible
# never invokes .vault_pass (= an `op read` network round-trip — a 1Password
# hiccup would kill the run; nothing in host vars is encrypted). The dummy must
# be non-empty: ansible rejects an empty vault password as invalid.
vpf=$(mktemp)
echo dotenv-backup-dummy > "$vpf"
# Uploads stage through a local scratch file: op reads stdin to EOF and keeps
# whatever arrived, so streaming straight from ssh would turn a dropped
# connection into a truncated "latest" version of the Document.
TMP=$(mktemp)
trap 'rm -f "$vpf" "$TMP"' EXIT
INV=$(ANSIBLE_VAULT_PASSWORD_FILE="$vpf" ansible-inventory --list)

# A typo'd host filter matches nothing and exits 0 — a no-op that looks like
# a fresh backup. Refuse unknown names before any ssh or op side effects.
if [ ${#filter[@]} -gt 0 ]; then
  known=$(python3 -c 'import json,sys
[print(h) for h in json.load(sys.stdin)["_meta"]["hostvars"]]' <<<"$INV")
  for x in "${filter[@]}"; do
    grep -qxF -- "$x" <<<"$known" \
      || { echo "${c_fail}FAIL: unknown host '$x' (known: $(xargs <<<"$known"))${c_eend}" >&2; exit 1; }
  done
fi

# ansible-inventory JSON keeps Jinja UNRENDERED (the key file is
# "~/.ssh/vps-{{ inventory_hostname }}.pub" fleet-wide since 2026-07) —
# template connection vars through ansible itself (debug runs locally).
sshc_host="" sshc_line=""
render_conn() { # <host> — "ip|user|keyfile", cached per host
  if [ "$1" != "$sshc_host" ]; then
    # Force json: ansible.cfg renders debug as yaml, but the sed below parses the
    # json "msg" field (else it extracts nothing → "could not render conn vars").
    sshc_line=$(ANSIBLE_VAULT_PASSWORD_FILE="$vpf" ANSIBLE_CALLBACK_RESULT_FORMAT=json \
        ansible "$1" -m ansible.builtin.debug \
        -a 'msg={{ ansible_host }}|{{ ansible_user }}|{{ ansible_ssh_private_key_file }}' \
      | sed -n 's/.*"msg": "\(.*\)".*/\1/p')
    sshc_host=$1
  fi
  printf '%s' "$sshc_line"
}

# Registry -> one line per secret file: "app<TAB>host<TAB>relative-path"
ENTRIES=$(python3 - "$REG" <<'PY'
import sys, yaml
apps = (yaml.safe_load(open(sys.argv[1])) or {}).get("apps") or {}
for name, a in apps.items():
    d = a.get("dir", ".")
    # env defaults to [.env]; an EXPLICIT `env: []` means "no env files"
    # (static sites and system endpoints). auth_users adds the login file.
    files = list(a.get("env") if "env" in a else [".env"])
    if a.get("auth_users"):
        files.append("auth-users")
    for e in files:
        rel = e if d == "." else f"{d}/{e}"
        print(f"{name}\t{a['host']}\t{rel}")
PY
)

# ── one op round-trip for the whole run: title -> item id ──
# `op item get <title>` fails identically for "absent", "ambiguous" and
# "1Password locked"; reading those as "absent" mints duplicate Documents
# (backup-repo-files.sh once made three that way). Refuse to run when op
# is unreachable; the per-title lookups below are then purely local.
if ! $list_only; then
  ITEMS=$(op item list --vault "$VAULT" --format json) || {
    echo "${c_fail}FAIL: op item list failed (1Password locked?) — aborting before any create${c_eend}" >&2
    exit 1
  }
fi
ids_for() { # <title> — matching item ids, one per line
  python3 -c 'import json,sys
[print(i["id"]) for i in json.load(sys.stdin) if i.get("title") == sys.argv[1]]' "$1" <<<"$ITEMS"
}

sshc_for() { # <host> — fills the global sshc array
  local ip user key
  IFS='|' read -r ip user key <<<"$(render_conn "$1")"
  [ -n "$ip" ] && [ -n "$user" ] && [ -n "$key" ] \
    || { echo "${c_fail}FAIL: could not render connection vars for $1${c_eend}" >&2; exit 1; }
  key="${key/#\~/$HOME}"
  # -n: stdin from /dev/null, so ssh calls inside read loops cannot swallow
  # the loop's own input.
  sshc=(ssh -n -o IdentitiesOnly=yes -o ConnectTimeout=15 -i "$key" "$user@$ip")
}

fail=0

# ── Backup pass: exactly what the registry declares ──
while IFS=$'\t' read -r app host rel; do
  [ -n "$app" ] || continue
  in_filter "$host" || continue

  # Item name: the app, plus a suffix when it has several env files
  # (.env.en -> -en, prod.env -> -prod); auth-users gets its own prefix.
  base="${rel##*/}"
  case "$base" in
    auth-users) title="auth-users $app"; fname="$app.auth-users" ;;
    .env)   title="dotenv $app";               fname="$app.env" ;;
    .env.*) title="dotenv $app-${base#.env.}"; fname="$app-${base#.env.}.env" ;;
    *)      title="dotenv $app-${base%.env}";  fname="$app-${base%.env}.env" ;;
  esac

  if $list_only; then
    echo "$host: ~/$rel -> \"$title\""
    continue
  fi

  sshc_for "$host"
  if ! want=$("${sshc[@]}" "sha256sum < \"\$HOME/$rel\"" 2>/dev/null | cut -d' ' -f1) || [ -z "$want" ]; then
    echo "${c_fail}FAIL $title — cannot read ~/$rel on $host (file missing / registry drift / SSH failure)${c_eend}" >&2
    fail=1
    continue
  fi

  ids=$(ids_for "$title")
  if [ "$(printf '%s\n' "$ids" | sed '/^$/d' | wc -l | tr -d ' ')" -gt 1 ]; then
    echo "${c_fail}FAIL $title — several 1P items share this title; keep the newest, archive the rest:${c_eend}" >&2
    printf '%s\n' "$ids" | sed 's/^/  op item delete --archive /' >&2
    fail=1
    continue
  fi
  id="$ids" # one item id, or empty when the Document doesn't exist yet

  # 1P already holds these exact bytes — skip the re-upload (no version churn);
  # a failed get falls through to a normal re-upload.
  if [ -n "$id" ]; then
    stored=$(op document get "$id" --vault "$VAULT" | shasum -a 256 | cut -d' ' -f1) || stored=""
    if [ "$stored" = "$want" ]; then
      echo "${c_dim}OK   $title (unchanged, sha256 verified)${c_end}"
      continue
    fi
  fi

  if ! "${sshc[@]}" "cat \"\$HOME/$rel\"" > "$TMP"; then
    echo "${c_fail}FAIL $title — ssh dropped while downloading ~/$rel from $host${c_eend}" >&2
    fail=1
    continue
  fi
  # $want came from a separate ssh call; a mismatch means a truncated
  # download or a mid-run edit — either way this payload must not reach 1P.
  have=$(shasum -a 256 < "$TMP" | cut -d' ' -f1)
  if [ "$have" != "$want" ]; then
    echo "${c_fail}FAIL $title — ~/$rel changed between hash and download ($have != $want)${c_eend}" >&2
    fail=1
    continue
  fi

  # op reads stdin only from a PIPE — a plain file redirect dies with
  # "expected data on stdin but none found" (op 2.35).
  if [ -n "$id" ]; then
    if ! cat "$TMP" | op document edit "$id" --vault "$VAULT" - >/dev/null; then
      echo "${c_fail}FAIL $title — op document edit failed${c_eend}" >&2
      fail=1
      continue
    fi
    action="updated"
  else
    if ! id=$(cat "$TMP" | op document create - --vault "$VAULT" \
        --title "$title" --file-name "$fname" --tags "$TAG" \
        --format json | python3 -c 'import json,sys
d=json.load(sys.stdin); print(d.get("uuid") or d.get("id"))'); then
      echo "${c_fail}FAIL $title — op document create failed${c_eend}" >&2
      fail=1
      continue
    fi
    action="created"
  fi

  if ! got=$(op document get "$id" --vault "$VAULT" | shasum -a 256 | cut -d' ' -f1); then
    echo "${c_fail}FAIL $title — cannot read the Document back to verify${c_eend}" >&2
    fail=1
    continue
  fi
  if [ "$want" = "$got" ]; then
    echo "${c_ok}OK   $title ($action, sha256 verified)${c_end}"
  else
    echo "${c_fail}FAIL $title — hash mismatch after upload${c_eend}" >&2
    fail=1
  fi
done <<<"$ENTRIES"

$list_only && exit 0

# ── Audit pass: env-looking + auth-users files the registry misses ──
# (single-quoted on purpose — $HOME and the pipeline expand on the remote host)
# shellcheck disable=SC2016
FIND_CMD='
{ pm2 jlist 2>/dev/null | python3 -c "import json,sys; [print(p[\"pm2_env\"][\"pm_cwd\"] + \"/.env\") for p in json.load(sys.stdin)]" 2>/dev/null || true
  find "$HOME" -maxdepth 3 \( -name ".env" -o -name ".env.*" -o -name "*.env" -o -name "auth-users" \) \
    -not -name "*.example" -not -name "*.bak" -not -name "*.save" \
    -not -name "*.backup-*" -not -path "*/node_modules/*" 2>/dev/null || true
} | sort -u | while read -r f; do [ -f "$f" ] && echo "$f"; done'

while IFS= read -r host; do
  [ "$host" = "$EXCLUDE" ] && continue
  in_filter "$host" || continue
  regset=$(awk -F'\t' -v h="$host" '$2==h {print $3}' <<<"$ENTRIES")
  sshc_for "$host"
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    rel="${f#/home/*/}"
    if ! grep -qxF "$rel" <<<"$regset"; then
      echo "${c_warn}WARN unregistered env file on $host: ~/$rel — add it to ansible/$REG${c_eend}" >&2
      fail=1
    fi
  done < <("${sshc[@]}" "$FIND_CMD")
done < <(python3 -c 'import json,sys; [print(h) for h in json.load(sys.stdin)["_meta"]["hostvars"]]' <<<"$INV")

exit $fail
