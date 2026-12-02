#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="${PUBLICATION_AUDIT_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
cd "$ROOT_DIR"

failures=0
warnings=0

section() {
  printf '\n== %s ==\n' "$1"
}

fail() {
  failures=$((failures + 1))
  printf 'FAIL: %s\n' "$1"
}

pass() {
  printf 'PASS: %s\n' "$1"
}

warn() {
  warnings=$((warnings + 1))
  printf 'WARN: %s\n' "$1"
}

section "Git status"
git status --short --branch

section "Tracked dangerous files"
dangerous_count="$(
  git ls-files \
    | grep -Ei '(^|/)(\.env($|\.)|.*\.(sqlite|sqlite3|db)(-|$)|id_(rsa|ed25519)$|.*\.(pem|p12|pfx|key)$|credentials?\.json$|secrets?\.json$)' \
    | grep -Eiv '(^|/)\.env(\.[^/]*)?\.example$' \
    | wc -l \
    || true
)"
if [[ "$dangerous_count" -gt 0 ]]; then
  fail "Tracked runtime, credential, database, or private-key file detected ($dangerous_count file(s)); paths withheld."
else
  pass "No tracked runtime, credential, database, or private-key files detected."
fi

section "Secret pattern scan"
secret_pattern='(AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----|[Bb]ot[[:space:]]+[0-9]{6,}:[A-Za-z0-9_-]{20,})'
secret_count="$(
  git grep -I -E "$secret_pattern" -- . \
    | grep -Ev '(^|/)(backend/tests/|frontend/tests/|scripts/dev/(test-)?publication-audit\.sh:|frontend/src/App\.tsx:|package-lock\.json:)' \
    | wc -l \
    || true
)"
if [[ "$secret_count" -gt 0 ]]; then
  fail "Potential secret material detected ($secret_count match(es)); values and paths withheld."
else
  pass "No high-confidence secret patterns detected."
fi

section "Private taxonomy scan"
private_terms_file="${PUBLICATION_AUDIT_PRIVATE_TERMS_FILE:-}"
if [[ -z "$private_terms_file" ]]; then
  warn "No private taxonomy file configured; CI validates this scanner with synthetic fixtures."
elif [[ ! -f "$private_terms_file" ]]; then
  fail "Configured private taxonomy file is unavailable."
elif PUBLICATION_AUDIT_PRIVATE_TERMS_FILE="$private_terms_file" python3 "$SCRIPT_DIR/publication_taxonomy.py"
then
  pass "Configured private taxonomy and reversible variants were not detected."
else
  taxonomy_status=$?
  if [[ "$taxonomy_status" -eq 2 ]]; then
    fail "Private taxonomy scan could not complete."
  else
    fail "Private taxonomy or a reversible encoded/compressed variant was detected."
  fi
fi

section "AI runtime boundary"
ai_boundary_count="$(
  git grep -n -I -E '(store[[:space:]]*=[[:space:]]*true|api[_-]?key[[:space:]]*=[[:space:]]*["'\''][^"'\'']+["'\''])' -- \
    backend frontend scripts .env.example 2>/dev/null \
    | grep -Ev '(^|/)(backend/tests/|frontend/tests/|scripts/dev/(test-)?publication-audit\.sh:)' \
    | wc -l \
    || true
)"
if [[ "$ai_boundary_count" -gt 0 ]]; then
  fail "Potential unsafe AI storage or embedded key assignment detected ($ai_boundary_count match(es)); details withheld."
else
  pass "No unsafe AI storage or embedded key assignment detected."
fi

section "Required ignore rules"
required_patterns=(
  '.env'
  '.env.*'
  '*.sqlite'
  '*.db'
  'data/'
  'backups/'
  'logs/'
  'reports/'
  '*.log'
  '__pycache__/'
  '.pytest_cache/'
  '.venv/'
  'node_modules/'
  'dist/'
  'frontend/playwright-report/'
  'frontend/test-results/'
  'audit/'
  '.publication-audit-private-terms'
)
missing=0
for pattern in "${required_patterns[@]}"; do
  if ! grep -Fqx "$pattern" .gitignore; then
    printf 'Missing ignore rule: %s\n' "$pattern"
    missing=$((missing + 1))
  fi
done
if [[ "$missing" -gt 0 ]]; then
  fail "Required ignore rules are incomplete."
else
  pass "Required local and generated artifacts are ignored."
fi

section "Local generated data warning"
local_generated="$(
  find data reports frontend/dist frontend/test-results frontend/playwright-report test-results playwright-report \
    -maxdepth 2 -type f 2>/dev/null | head -50 || true
)"
if [[ -n "$local_generated" ]]; then
  warn "Ignored generated files exist locally; paths withheld. Confirm they remain untracked."
else
  pass "No common generated runtime files found."
fi

section "License"
if [[ -f LICENSE ]]; then
  pass "LICENSE exists."
else
  fail "LICENSE is missing."
fi

section "Deployment security templates"
deploy_templates=()
while IFS= read -r template; do
  [[ -n "$template" ]] && deploy_templates+=("$template")
done < <(git ls-files 'deploy/env/*.example' 2>/dev/null || true)

deployment_failures=0
for template in "${deploy_templates[@]}"; do
  mode="$(grep -E '^ALPHAWAVE_DEPLOYMENT_MODE=' "$template" | tail -1 | cut -d= -f2- || true)"
  auth="$(grep -E '^ALPHAWAVE_AUTH_ENABLED=' "$template" | tail -1 | cut -d= -f2- || true)"
  secure_cookie="$(grep -E '^ALPHAWAVE_AUTH_COOKIE_SECURE=' "$template" | tail -1 | cut -d= -f2- || true)"
  dev_endpoints="$(grep -E '^APP_DEV_ENDPOINTS_ENABLED=' "$template" | tail -1 | cut -d= -f2- || true)"

  if [[ "$mode" != "private" && "$mode" != "public" ]]; then
    deployment_failures=$((deployment_failures + 1))
  fi
  if [[ "$auth" != "true" ]]; then
    deployment_failures=$((deployment_failures + 1))
  fi
  if [[ "$secure_cookie" != "true" ]]; then
    deployment_failures=$((deployment_failures + 1))
  fi
  if [[ -n "$dev_endpoints" && "$dev_endpoints" != "false" ]]; then
    deployment_failures=$((deployment_failures + 1))
  fi
  if grep -Eq '^OPENAPI_URL=/(openapi\.json|docs|redoc)$' "$template"; then
    deployment_failures=$((deployment_failures + 1))
  fi
done

if [[ "$deployment_failures" -gt 0 ]]; then
  fail "Deployment example security requirements are not satisfied ($deployment_failures issue(s)); paths withheld."
elif [[ "${#deploy_templates[@]}" -gt 0 ]]; then
  pass "Deployment examples fail closed."
else
  pass "No deployment environment examples are tracked."
fi

section "Result"
if [[ "$failures" -gt 0 ]]; then
  printf 'Publication audit failed with %s failure(s) and %s warning(s).\n' "$failures" "$warnings"
  exit 1
fi

printf 'Publication audit passed with %s warning(s).\n' "$warnings"
