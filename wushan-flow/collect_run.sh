#!/bin/sh
case "$1" in
  near) exec /srv/apphub/envs/python-shared/bin/python collect.py --mode near ;;
  mid) exec /srv/apphub/envs/python-shared/bin/python collect.py --mode mid ;;
  far) exec /srv/apphub/envs/python-shared/bin/python collect.py --mode far ;;
  near-digest) exec /srv/apphub/envs/python-shared/bin/python collect.py --mode near ;;
  *) echo "unknown mode: $1" >&2; exit 2 ;;
esac
