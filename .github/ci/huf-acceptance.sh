#!/usr/bin/env bash
set -euo pipefail

if [[ ${GITHUB_ACTIONS:-} != true || ${RUNNER_ENVIRONMENT:-} != github-hosted ]]; then
    echo "Huf acceptance requires a disposable GitHub-hosted runner." >&2
    exit 1
fi

suite=${1:?Specify compatibility or cypress}
case "$suite" in
    compatibility|cypress) ;;
    *) echo "Unknown acceptance suite: $suite" >&2; exit 1 ;;
esac

source_dir=${GITHUB_WORKSPACE:?}
artifacts=${RUNNER_TEMP:?}/huf-acceptance-results
bench_dir="$RUNNER_TEMP/huf-acceptance-bench"
mkdir -p "$artifacts"
exec > >(tee "$artifacts/acceptance.log") 2>&1

export GIT_TERMINAL_PROMPT=0 BENCH_DISABLE_UV=1
export DEV_SERVER=1
export DINEXT_RAVEN_CORPORATE=0
unset CYPRESS_RECORD_KEY DINEXT_RAVEN_CORPORATE_CHAT_ONLY

readonly FRAPPE_SHA=de9b663eb808e8ffbe7d38a0a3233a45745831a6
readonly ERPNEXT_SHA=548e80297397ba5d3ca4fb111a923fe784a37f4e
readonly RAVEN_SHA=3de9620f9ca55c2b5a16a86a7b011cecaf34d543
readonly ADAPTER_SHA=b1ef35480ea7c2c972737312f3355decdf5fe028
readonly SITE=localhost
readonly BASE_URL=http://localhost:8000

test "$(git -C "$source_dir" rev-parse HEAD)" = "$HUF_SHA"
test "$(git -C "$source_dir" rev-parse --is-shallow-repository)" = false
printf '%s\n' "huf $HUF_SHA" "frappe $FRAPPE_SHA" "erpnext $ERPNEXT_SHA" \
    "raven $RAVEN_SHA" "dinext_huf_raven $ADAPTER_SHA" > "$artifacts/revisions.txt"

checkout_app() {
    local repo=$1 revision=$2 destination=$3
    git init -q "$destination"
    git -C "$destination" fetch -q --depth=1 "https://github.com/Dinext-pro/$repo.git" "$revision"
    git -C "$destination" checkout -q -b acceptance-pinned FETCH_HEAD
    test "$(git -C "$destination" rev-parse HEAD)" = "$revision"
}

check_junit() {
    python "$source_dir/.github/ci/check-acceptance-junit.py" "$@"
}

checkout_app dinext_platform "$FRAPPE_SHA" "$RUNNER_TEMP/huf-acceptance-sources/frappe"
bench init --python "$(command -v python)" --no-backups --no-procfile --skip-assets \
    --skip-redis-config-generation --frappe-path "$RUNNER_TEMP/huf-acceptance-sources/frappe" \
    --frappe-branch acceptance-pinned "$bench_dir"
cd "$bench_dir"
test "$(git -C apps/frappe rev-parse HEAD)" = "$FRAPPE_SHA"

checkout_app dinext_erp "$ERPNEXT_SHA" apps/erpnext
checkout_app raven "$RAVEN_SHA" apps/raven
checkout_app dinext_huf_raven "$ADAPTER_SHA" apps/dinext_huf_raven
ln -s "$source_dir" apps/huf

# Use the adapter's release ancestry check and its Frappe v15 installation profile.
view="$bench_dir/env/share/dinext-huf-v15"
constraints="$view/constraints.txt"
env/bin/python apps/dinext_huf_raven/scripts/huf_v15_profile.py apps/huf \
    --view "$view" --constraints "$constraints"
env/bin/pip install -c "$constraints" -e apps/erpnext -e apps/raven \
    -e "$view" -e apps/dinext_huf_raven
if [[ $suite == compatibility ]]; then
    env/bin/pip install unittest-xml-reporting==3.2.0
fi
env/bin/pip check
printf '%s\n' frappe erpnext raven huf dinext_huf_raven > sites/apps.txt

bench set-config -g redis_cache redis://127.0.0.1:6379
bench set-config -g redis_queue redis://127.0.0.1:6379
bench set-config -g redis_socketio redis://127.0.0.1:6379
bench new-site "$SITE" --db-host 127.0.0.1 --mariadb-user-host-login-scope="%" \
    --mariadb-root-password ci --admin-password ci-admin
bench use "$SITE"
bench --site "$SITE" set-config host_name "$BASE_URL"
bench --site "$SITE" set-config developer_mode 1
bench --site "$SITE" set-config allow_tests 1
for app in erpnext raven huf dinext_huf_raven; do
    bench --site "$SITE" install-app "$app"
done
bench --site "$SITE" migrate
bench --site "$SITE" clear-cache
bench --site "$SITE" list-apps

if [[ $suite == compatibility ]]; then
    (
        cd sites
        ../env/bin/python - <<'PY'
import frappe

frappe.init(site="localhost")
frappe.connect()
try:
    owner = frappe.db.get_value("DocType", "Agent Flow Run", "module")
    if not callable(frappe.get_attr("huf.ai.channels.outbound.outbox.retry_due")):
        raise SystemExit("Huf outbound retry is unavailable.")
    if owner != "Huf" or not frappe.db.table_exists("Agent Flow Run"):
        raise SystemExit("Migrated site is missing Huf's Agent Flow Run schema.")
finally:
    frappe.destroy()
PY
    )

    # Run each suite separately so missing, empty or skipped suites cannot pass.
    failed=0
    for module in \
        huf.ai.tests.test_dictation \
        huf.ai.tests.test_voice_language \
        dinext_huf_raven.tests.test_bridge \
        dinext_huf_raven.tests.test_business \
        dinext_huf_raven.tests.test_card_views \
        dinext_huf_raven.tests.test_client_selection \
        dinext_huf_raven.tests.test_conversation_boundaries \
        dinext_huf_raven.tests.test_dictation; do
        report="$artifacts/$module.xml"
        if ! bench --site "$SITE" run-tests --app "${module%%.*}" --module "$module" \
            --skip-test-records --skip-before-tests --junit-xml-output "$report"; then
            failed=1
        fi
        if ! check_junit "$report"; then
            failed=1
        fi
    done
    bench --site "$SITE" execute dinext_huf_raven.tests.acceptance.run \
        | tee "$artifacts/deterministic-server-fixture.log"
    exit "$failed"
fi

# Frappe's dependency tree comes from bench init. Build all Desk/Raven assets
# in the same bench and keep the manifest produced there.
(cd apps/erpnext && yarn install --frozen-lockfile)
(cd apps/raven && yarn install --frozen-lockfile)
(cd apps/huf/frontend && npm ci && npm run build)
bench build --apps frappe,erpnext,raven,dinext_huf_raven

pids=()
cleanup() {
    for pid in "${pids[@]}"; do
        kill -- "-$pid" 2>/dev/null || true
    done
    # The log tee exits when this script closes its output.
    for pid in "${pids[@]}"; do
        wait "$pid" 2>/dev/null || true
    done
}
trap cleanup EXIT
start() {
    local name=$1
    shift
    setsid "$@" > "$artifacts/$name.log" 2>&1 &
    pids+=("$!")
}
start web bench --site "$SITE" serve --port 8000 --noreload
start socketio node apps/frappe/socketio.js
start worker bench worker --queue default,short,long
start scheduler bench schedule
bench --site "$SITE" enable-scheduler

for attempt in {1..60}; do
    if curl --fail --silent --output /dev/null "$BASE_URL/api/method/ping"; then
        break
    fi
    sleep 1
done
curl --fail --silent --show-error "$BASE_URL/api/method/ping"
for pid in "${pids[@]}"; do
    kill -0 "$pid"
done

export DINEXT_AI_BENCH=$bench_dir
export CYPRESS_baseUrl=$BASE_URL
export CYPRESS_adminPassword=ci-admin
failed=0

run_cypress() {
    local project=$1 spec=$2 report=$3 expected=$4
    if ! npx --yes cypress@13.17.0 run --project "$project" --browser electron --headless \
        --spec "$spec" --reporter junit --reporter-options "mochaFile=$report" \
        --config "screenshotsFolder=$artifacts/screenshots"; then
        failed=1
    fi
    if ! check_junit "$report" "$expected"; then
        failed=1
    fi
}

run_cypress "$source_dir" "$source_dir/cypress/integration/upgrade.js" \
    "$artifacts/cypress-huf-upgrade.xml" 1
app_root="$bench_dir/apps/dinext_huf_raven"
run_cypress "$app_root" "$app_root/cypress/integration/raven_assistant.js" \
    "$artifacts/cypress-raven-assistant.xml" 5
exit "$failed"
