#!/usr/bin/env bash

prepare_native_venv() {
  local venv_dir=$1
  if [[ ! -x $venv_dir/bin/python ]]; then
    if ! python3 -m venv "$venv_dir"; then
      echo 'Could not create the Worker virtual environment. On Ubuntu, install python3-venv for the matching Python version and retry.' >&2
      return 1
    fi
  fi
  if ! "$venv_dir/bin/python" -m pip --version >/dev/null 2>&1; then
    if ! "$venv_dir/bin/python" -m ensurepip --upgrade; then
      echo 'Could not restore pip in the Worker virtual environment. On Ubuntu, install python3-venv for the matching Python version and retry.' >&2
      return 1
    fi
  fi
}
