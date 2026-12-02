#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(git rev-parse --show-toplevel)"
terms_file="${PUBLICATION_AUDIT_PRIVATE_TERMS_FILE:-$(git config --path --get taskd.privateTermsFile || true)}"
if [[ -z "$terms_file" ]]; then
  terms_file="$root/.publication-audit-private-terms"
elif [[ "$terms_file" != /* ]]; then
  terms_file="$root/$terms_file"
fi
if [[ ! -f "$terms_file" ]]; then
  echo 'Publication blocked. Configure a private terms file with git config --local taskd.privateTermsFile /absolute/path.' >&2
  exit 2
fi
cd "$root"
export PUBLICATION_AUDIT_PRIVATE_TERMS_FILE="$terms_file"
exec python3 "$SCRIPT_DIR/publication_taxonomy.py" --pre-push
