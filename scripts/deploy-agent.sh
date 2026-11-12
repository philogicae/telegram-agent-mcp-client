#!/bin/bash
set -e

# Run in subshell to contain environment variables
(
	SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
	source "$SCRIPT_DIR/load-env.sh"
	# .env supplies client-side settings (DOCKER_HOST) first; .env.main then
	# overlays the deployment paths (DATA_DIR, CONFIG_DIR, ...).
	load_env ".env"
	ENV_FILE="${AGENT_ENV_FILE:-.env.main}"
	[ -f "$ENV_FILE" ] || ENV_FILE=".env"
	load_env "$ENV_FILE"

	echo "🚀 Starting docker compose deployment ($ENV_FILE)..."
	if [ -n "$DOCKER_HOST" ]; then
		echo "   Using Docker host: $DOCKER_HOST"
	fi
	# No --remove-orphans: the extended.yaml services share this compose project.
	AGENT_ENV_FILE="$ENV_FILE" docker compose --env-file "$ENV_FILE" -f compose.yaml up -d --build
)
