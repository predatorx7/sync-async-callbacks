#!/usr/bin/env bash
# Builds the two arm64 images of one release and pushes them to ECR:
#
#   <repository>:<tag>          the application (service/Dockerfile)
#   <repository>:<tag>-migrate  its database migrations (deploy/migrate.Dockerfile)
#
# Usage: deploy/push-image.sh <repository-url> [tag]
#
#   repository-url  The ecr_repository_url output of OpenTofu, for example
#                   123456789012.dkr.ecr.ap-south-1.amazonaws.com/callbacks.
#   tag             Defaults to the short hash of the current commit.
#
# The last line of output, and the only one on stdout, is the tag. Pass it to
# OpenTofu as image_tag.
#
# You need Docker with buildx, and the AWS CLI with credentials that can push
# to the repository. On a machine that isn't arm64, Docker builds under
# emulation, which is slow but works.
set -euo pipefail

repository=${1:?Usage: deploy/push-image.sh <repository-url> [tag]}
root=$(cd "$(dirname "$0")/.." && pwd)

if [ $# -ge 2 ]; then
  tag=$2
else
  # A tag that names a commit must contain exactly that commit.
  if [ -n "$(git -C "$root" status --porcelain -- service)" ]; then
    echo "service/ has uncommitted changes. Commit them, or pass a tag of your own." >&2
    exit 1
  fi
  tag=$(git -C "$root" rev-parse --short=12 HEAD)
fi

# 123456789012.dkr.ecr.ap-south-1.amazonaws.com/callbacks: the registry is
# the part before the first slash, and the region is its fourth label.
registry=${repository%%/*}
region=$(echo "$registry" | cut -d. -f4)

aws ecr get-login-password --region "$region" |
  docker login --username AWS --password-stdin "$registry" >&2

# --provenance=false makes each tag one plain image. With provenance, buildx
# pushes an index with an extra manifest, which counts as another image in
# the repository's lifecycle policy.
#
# The repository's tags are immutable. If a push fails because the tag
# exists, that commit is already pushed: use the tag as it is.
docker buildx build --platform linux/arm64 --provenance=false \
  --tag "$repository:$tag" --push "$root/service" >&2

docker buildx build --platform linux/arm64 --provenance=false \
  --file "$root/deploy/migrate.Dockerfile" \
  --tag "$repository:$tag-migrate" --push "$root/service/db" >&2

echo "$tag"
