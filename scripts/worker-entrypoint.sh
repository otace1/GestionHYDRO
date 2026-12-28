#!/bin/bash

set -e

# Use the worker limits from Django settings and forward shutdown signals directly.
exec celery -A hydrocarbures worker --loglevel=info -E "$@"
