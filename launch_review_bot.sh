#!/usr/bin/env bash
# Copyright (c) 2022-2026, The Isaac Lab Project Developers (https://github.com/isaac-sim/IsaacLab/blob/main/CONTRIBUTORS.md).
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

set -euo pipefail

: "${HOME:?HOME must be set}"

readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
bot_entrypoint="local_review_bot.py"
bot_environment="${ISAACLAB_REVIEW_BOT_ENV_FILE:-${HOME}/.config/isaaclab-review-bot/environment}"
if [[ "${1:-}" == "--lifecycle" ]]; then
    bot_entrypoint="pr_lifecycle.py"
    bot_environment="${ISAACLAB_LIFECYCLE_ENV_FILE:-${HOME}/.config/isaaclab-pr-lifecycle/environment}"
    shift
fi
readonly REVIEW_BOT_ENV_FILE="${bot_environment}"

fail() {
    printf 'isaaclab-review-bot: %s\n' "$1" >&2
    exit 1
}

if [[ "${bot_entrypoint}" == "local_review_bot.py" ]]; then
    command -v uv >/dev/null 2>&1 || fail "uv is not installed or is not on PATH"
fi
command -v stat >/dev/null 2>&1 || fail "stat is not installed or is not on PATH"
[[ -f "${REVIEW_BOT_ENV_FILE}" ]] || fail "environment file not found: ${REVIEW_BOT_ENV_FILE}"
[[ -r "${REVIEW_BOT_ENV_FILE}" ]] || fail "environment file is not readable: ${REVIEW_BOT_ENV_FILE}"

env_file_mode="$(stat -c '%a' -- "${REVIEW_BOT_ENV_FILE}")"
if (( (8#${env_file_mode} & 8#077) != 0 )); then
    fail "environment file must be owner-only; run: chmod 600 ${REVIEW_BOT_ENV_FILE}"
fi

# Never allow a personal GitHub credential inherited from the interactive shell
# or accidentally added to the private environment file into the bot process.
unset GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN
set -a
# shellcheck disable=SC1090
source "${REVIEW_BOT_ENV_FILE}"
set +a
unset GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN

if (( $# == 0 )); then
    set -- --watch
fi

if [[ "${bot_entrypoint}" == "pr_lifecycle.py" ]]; then
    [[ -x "${SCRIPT_DIR}/.venv/bin/python" ]] || fail "run uv sync --locked in the lifecycle checkout first"
    exec "${SCRIPT_DIR}/.venv/bin/python" -u "${SCRIPT_DIR}/${bot_entrypoint}" "$@"
fi
exec uv --directory "${SCRIPT_DIR}" run --no-project python -u "${SCRIPT_DIR}/${bot_entrypoint}" "$@"
