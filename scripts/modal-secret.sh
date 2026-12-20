#!/usr/bin/env sh
# Push the tokens from .env to the Modal secret, through evnx.
#
#   scripts/modal-secret.sh            # secret "kenly-qgen" in the active Modal environment
#   scripts/modal-secret.sh dev        # into the Modal environment "dev"
#
# evnx checks .env against the contract first, then writes only the two tokens to a
# private temp file (mode 0600) that Modal reads and this script deletes. Values never
# appear on the command line, in shell history or in `ps`. Needs no python-dotenv.
set -eu
SECRET=kenly-qgen
KEYS="KENLY_QGEN_LLM_KEY,KENLY_QGEN_API_TOKEN"
ENV_ARG=""
[ $# -ge 1 ] && ENV_ARG="-e $1"

command -v evnx >/dev/null || { echo "evnx is not installed: https://evnx.dev" >&2; exit 1; }
command -v modal >/dev/null || { echo "modal is not installed: pip install modal" >&2; exit 1; }

evnx validate -q || { echo "Fix .env first (evnx validate)." >&2; exit 1; }

umask 077
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT INT TERM
evnx convert --to json --include "$KEYS" -o "$tmp" --no-gitignore --force >/dev/null
# shellcheck disable=SC2086
modal secret create "$SECRET" --from-json "$tmp" --force $ENV_ARG
echo "Pushed $KEYS to the Modal secret '$SECRET'. Run 'modal deploy modal_app.py' so new containers use them."
