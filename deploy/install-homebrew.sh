#!/usr/bin/env bash
set -euo pipefail

usage() {
    printf '%s\n' \
        'Usage: deploy/install-homebrew.sh [--codex]' \
        'Install Docsrc server tools with Homebrew. Add --codex for Codex-backed inference.'
}

install_codex=false
for option in "$@"; do
    case "$option" in
        --codex) install_codex=true ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; printf 'Unknown option: %s\n' "$option" >&2; exit 2 ;;
    esac
done

if ! command -v brew >/dev/null 2>&1; then
    printf '%s\n' 'Install Homebrew from https://brew.sh and put brew on PATH, then run this script again.' >&2
    exit 1
fi

tools=(uv git yt-dlp ffmpeg poppler pandoc tesseract)
if ! command -v mutool >/dev/null 2>&1; then
    tools+=(mupdf-tools)
fi
brew install "${tools[@]}"

if "$install_codex"; then
    brew install --cask codex
fi
