#!/bin/sh

CDPATH= cd -- "$(dirname -- "$0")" || exit 1
export MINIKUBE_VERSION_FROM=v1.38.0

status=0
images_config="$PWD/images.json"
(
    cd /root/go/src/github.com/AliyunContainerService/image-syncer &&
        ./image-syncer --auth=auth.json --images="$images_config" --days=15 --proc=8
) || status=$?

/usr/bin/python3 -I sync_kubernetes_release.py || status=$?
/usr/bin/python3 -I sync_minikube_kicbase.py || status=$?
/usr/bin/python3 -I sync_minikube_preloads.py || status=$?
exit "$status"
