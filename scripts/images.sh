#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mode=${1:-build}
component=${2:-all}
version=${JRM_VERSION:-1.1.0}
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?$ ]] || { echo "无效的镜像版本" >&2; exit 2; }
case "$component" in
  all) targets=(client server worker) ;;
  client|server|worker) targets=("$component") ;;
  *) echo "用法：$0 [build|publish] [all|client|server|worker]" >&2; exit 2 ;;
esac
case "$mode" in
  build) output=--load; namespace=${JRM_IMAGE_PREFIX:-} ;;
  publish)
    output=--push
    : "${ACR_REGISTRY:?需要容器镜像仓库地址}"
    : "${ACR_NAMESPACE:?需要容器镜像命名空间}"
    namespace="${ACR_REGISTRY%/}/${ACR_NAMESPACE}/"
    ;;
  *) echo "用法：$0 [build|publish] [all|client|server|worker]" >&2; exit 2 ;;
esac
metadata=$(mktemp -d)
trap 'rm -r "$metadata"' EXIT
for item in "${targets[@]}"; do
  if [[ $item == client ]]; then
    if [[ $mode == publish ]]; then platforms=${JRM_CLIENT_PLATFORMS:-linux/amd64,linux/arm64}
    else platforms=${JRM_CLIENT_PLATFORMS:-linux/amd64}; fi
  else platforms=linux/amd64; fi
  image="${namespace}jrm-share-${item}"
  tag_prefix=
  if [[ $mode == publish ]]; then
    if [[ $item == client ]]; then
      image="${namespace}${ACR_CLIENT_REPOSITORY:-jrm-share}"
    else
      image="${namespace}${ACR_SERVER_REPOSITORY:-jrm-share-server}"
      tag_prefix="$item-"
    fi
  fi
  args=(--platform "$platforms" -f "$item/Dockerfile" -t "$image:$tag_prefix$version" "$output" --metadata-file "$metadata/$item.json")
  if [[ $mode == publish ]]; then args+=(--provenance=false); fi
  if [[ $item != worker ]]; then args+=(--build-arg "JRM_RELEASE_VERSION=$version"); fi
  if [[ $item == server ]]; then args+=(--build-arg "JRM_WORKER_RELEASE_VERSION=${JRM_WORKER_VERSION:-$version}"); fi
  if [[ $item == worker && -n ${JRM_WORKER_BASE:-} ]]; then args+=(--build-arg "WORKER_BASE=$JRM_WORKER_BASE"); fi
  for key in HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy; do
    if [[ -n ${!key:-} ]]; then args+=(--build-arg "$key"); fi
  done
  if [[ $mode == publish && $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    args+=(-t "$image:$tag_prefix${version%.*}")
    if [[ ${JRM_PUBLISH_LATEST:-0} == 1 ]]; then args+=(-t "${image}:${tag_prefix}latest"); fi
  fi
  if [[ -n ${JRM_CACHE_FROM:-} ]]; then args+=(--cache-from "${JRM_CACHE_FROM},scope=jrm-$item"); fi
  if [[ -n ${JRM_CACHE_TO:-} ]]; then args+=(--cache-to "${JRM_CACHE_TO},scope=jrm-$item"); fi
  docker buildx build "${args[@]}" .
  python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(sys.argv[2],d.get("containerimage.digest","已载入本地镜像"))' "$metadata/$item.json" "$image:$tag_prefix$version"
done
