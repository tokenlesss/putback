#!/bin/sh
# Starts putback with a Python that is on this computer already. It downloads and installs nothing.
here=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd) || exit 0
said=$1
[ "$said" = start ] && shift && set -- hook "$@"
for name in python3 python3.15 python3.14 python3.13 python3.12 python3.11 python3.10 python3.9 python; do
  python=$(command -v "$name") || continue
  # On a Mac without Apple's developer tools, this one only opens a window that asks to install them.
  if [ "$python" = /usr/bin/python3 ] && [ "$(uname)" = Darwin ] && ! xcode-select -p >/dev/null 2>&1; then continue; fi
  "$python" -I "$here/lib/start.py" "$@"
  code=$?
  [ $code -eq 99 ] || exit $code # 99: this Python is too old.
done
case $said in
  start) echo '{"systemMessage": "putback needs Python 3.9 or newer and found none on this computer, so there are no undo points. Get it from https://www.python.org/downloads/ and start a new chat."}' ;;
  hook) ;; # It was said at the start of the chat.
  *) echo "putback needs Python 3.9 or newer, and found none on this computer." >&2 && exit 1 ;;
esac
