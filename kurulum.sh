#!/usr/bin/env bash
# ytauto kurulum başlatıcısı (Linux ve macOS).
#
#   bash kurulum.sh
#
# Python 3.10+, git ve GitHub CLI'yi (gh) bulur; macOS'ta Homebrew varsa eksikleri kurmayı
# teklif eder, Linux'ta kurulum komutlarını gösterir. Sonra kurulum sihirbazını
# (scripts/kurulum.py) başlatır. macOS'ta KURULUM.command dosyasına çift tıklamak da bunu
# çalıştırır. Not: macOS'taki /bin/bash 3.2'dir; bu dosya ona uyumlu yazılmıştır.
set -euo pipefail

cd "$(dirname "$0")"

OS_NAME="$(uname -s)"

say() {
  printf '  %s\n' "$*"
}

# Apple's /usr/bin/python3 and /usr/bin/git are stubs until the Command Line Tools are
# installed; running them pops up an installer dialog. Treat them as missing then.
is_apple_stub() {
  [ "$OS_NAME" = "Darwin" ] || return 1
  case "$1" in
    /usr/bin/*) ! xcode-select -p >/dev/null 2>&1 ;;
    *) return 1 ;;
  esac
}

find_python() {
  local cand path
  for cand in python3.15 python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
    path="$(command -v "$cand" 2>/dev/null)" || continue
    if is_apple_stub "$path"; then
      continue
    fi
    if "$path" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
      printf '%s\n' "$path"
      return 0
    fi
  done
  return 1
}

have_git() {
  local path
  path="$(command -v git 2>/dev/null)" || return 1
  if is_apple_stub "$path"; then
    return 1
  fi
  return 0
}

have_gh() {
  command -v gh >/dev/null 2>&1
}

# Sets MISSING to a space-separated list of the missing tools and PY to the Python to use.
check_tools() {
  MISSING=""
  PY="$(find_python || true)"
  [ -n "$PY" ] || MISSING="$MISSING python"
  have_git || MISSING="$MISSING git"
  have_gh || MISSING="$MISSING gh"
  MISSING="${MISSING# }"
}

print_missing() {
  echo
  say "Kurulum için şu programlar gerekli ama bulunamadı: $MISSING"
  echo
}

print_links() {
  say "Python 3.10+ : https://www.python.org/downloads/"
  say "Git          : https://git-scm.com/downloads"
  say "GitHub CLI   : https://cli.github.com"
}

if [ ! -f scripts/kurulum.py ]; then
  say "scripts/kurulum.py bulunamadı. Bu dosyayı projenin klasöründen çalıştırın."
  exit 1
fi

check_tools
if [ -n "$MISSING" ]; then
  print_missing
  case "$OS_NAME" in
    Darwin)
      if command -v brew >/dev/null 2>&1; then
        answer=""
        read -r -p "  Homebrew ile şimdi kurayım mı? (E/h): " answer || answer="h"
        case "$answer" in
          [hHnN]*)
            print_links
            exit 1
            ;;
        esac
        formulas=""
        for tool in $MISSING; do
          formulas="$formulas $tool"
        done
        # shellcheck disable=SC2086  # word splitting of the formula list is intended
        brew install $formulas
        hash -r
        check_tools
        if [ -n "$MISSING" ]; then
          say "Kurulumdan sonra hâlâ eksik: $MISSING"
          say "Terminal penceresini kapatıp KURULUM.command dosyasına tekrar çift tıklayın."
          exit 1
        fi
      else
        say "En kolay yol Homebrew'dur. https://brew.sh adresindeki tek satırlık komutu"
        say "Terminal'e yapıştırıp çalıştırın, ekrandaki 'Next steps' komutlarını da çalıştırın,"
        say "sonra bu kurulumu tekrar başlatın. Ya da programları tek tek kurun:"
        print_links
        exit 1
      fi
      ;;
    Linux)
      say "Debian / Ubuntu:"
      say "  sudo apt update && sudo apt install -y python3 python3-venv git"
      say "Fedora:"
      say "  sudo dnf install -y python3 git gh"
      say "GitHub CLI (gh) için resmî kurulum talimatları (apt'deki sürüm eski olabilir):"
      say "  https://github.com/cli/cli/blob/trunk/docs/install_linux.md"
      say "Python 3.10 veya daha yenisi gerekir (python3 --version ile kontrol edin)."
      say "Kurduktan sonra tekrar çalıştırın: bash kurulum.sh"
      exit 1
      ;;
    *)
      print_links
      exit 1
      ;;
  esac
fi

exec "$PY" scripts/kurulum.py ${1+"$@"}
