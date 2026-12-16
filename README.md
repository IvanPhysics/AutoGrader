# AutoGrader
An automatic AI grader for homework

Run the following command to open GUI on Mac
```
cd "$(dirname "$0")" || exit 1
if [ ! -x ./.venv/bin/autograder ]; then
  echo "AutoGrader is not installed in this folder yet. In Terminal, run:"
  echo
  echo "  cd \"$(pwd)\" && python3 -m venv .venv && ./.venv/bin/pip install -e ."
  echo
  read -n 1 -s -r -p "Press any key to close."
  exit 1
fi
exec ./.venv/bin/autograder gui "$@"
```