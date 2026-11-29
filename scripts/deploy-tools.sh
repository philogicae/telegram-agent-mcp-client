#!/bin/bash
set -eo pipefail

ensure_docker_credentials() {
	local config_file missing_helpers fallback
	config_file="${DOCKER_CONFIG:-$HOME/.docker}/config.json"
	[ -f "$config_file" ] || return 0
	command -v python3 >/dev/null 2>&1 || return 0

	missing_helpers="$(
		python3 - "$config_file" <<'PY'
import json
import shutil
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        config = json.load(handle)
except (OSError, ValueError):
    raise SystemExit(0)

if not isinstance(config, dict):
    raise SystemExit(0)

helpers = set()
store = config.get("credsStore")
if isinstance(store, str) and store:
    helpers.add(store)
cred_helpers = config.get("credHelpers") or {}
if isinstance(cred_helpers, dict):
    helpers.update(value for value in cred_helpers.values() if isinstance(value, str))
for helper in sorted(helpers):
    if not shutil.which(f"docker-credential-{helper}"):
        print(helper)
PY
	)"
	[ -n "$missing_helpers" ] || return 0

	echo "⚠ Missing Docker credential helper(s): ${missing_helpers//$'\n'/, }"
	echo "⚠ Using a temporary anonymous Docker config for public image pulls."
	fallback="$(mktemp -d "${TMPDIR:-/tmp}/docker-config.XXXXXX")"
	printf '{}\n' >"$fallback/config.json"
	DOCKER_CONFIG_FALLBACK="$fallback"
	trap 'rm -rf "$DOCKER_CONFIG_FALLBACK"' EXIT
	export DOCKER_CONFIG="$fallback"
}

# Deploy tools with automatic script execution

# Run in subshell to contain environment variables
(
	SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
	# shellcheck source=scripts/load-env.sh
	source "$SCRIPT_DIR/load-env.sh"
	load_env ".env"

	DOCKER_ENVS_DIR="docker-envs"
	echo "🚀 Deploying containers..."
	if [ -n "$DOCKER_HOST" ]; then
		echo "   host: $DOCKER_HOST"
	fi
	ensure_docker_credentials
	docker compose -f extended.yaml up -d --build

	echo ""
	echo "🔍 Running container scripts..."

	# Find all script files matching pattern: <container>.script.<index>.<name>.<ext>
	# Sort by container name and index to ensure proper execution order
	find "$DOCKER_ENVS_DIR" -name "*.script.*" -type f | sort | while read -r script; do
		filename=$(basename "$script")

		# Parse: <container>.script.<index>.<rest>
		container_name=$(echo "$filename" | cut -d'.' -f1)
		script_index=$(echo "$filename" | cut -d'.' -f3)

		if [ -n "$container_name" ] && [ -n "$script_index" ]; then

			# Check if container is running
			if ! docker ps --format '{{.Names}}' | grep -q "^${container_name}$"; then
				echo "   ⚠ $container_name not running, skipping $filename"
				continue
			fi

			# Determine how to execute based on file extension
			# Temporarily disable set -e to capture exit code
			if [[ $filename == *.py ]]; then
				echo "   ▶ [$container_name:$script_index] $filename"
				set +e
				python3 "$script"
				exit_code=$?
				set -e
			elif [[ $filename == *.sh ]]; then
				echo "   ▶ [$container_name:$script_index] $filename"
				chmod +x "$script"
				set +e
				bash "$script"
				exit_code=$?
				set -e
			else
				echo "   ⚠ Unknown script type, skipping $filename"
				continue
			fi

			if [ "$exit_code" -eq 0 ]; then
				echo "   ✅ $filename done"
			else
				echo "   ❌ $filename failed (exit $exit_code)"
				exit 1
			fi
		else
			echo "   ⚠ Could not parse: $filename"
		fi
	done

	echo ""
	echo "✅ All tasks completed!"
)
