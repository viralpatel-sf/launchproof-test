#!/bin/sh
# Regenerates the plan fixtures with real Terraform. Needs terraform, jq and
# internet access for the provider. Uses dummy credentials, never contacts AWS.
set -eu
here=$(cd "$(dirname "$0")" && pwd)/fixtures
work=$(mktemp -d)
export AWS_EC2_METADATA_DISABLED=true CHECKPOINT_DISABLE=1
cp -R "$here/terraform/." "$work"
(cd "$work/basic" && terraform init -input=false >/dev/null)
for d in removed computed; do
  (cd "$work/$d" && terraform init -input=false -plugin-dir="$work/basic/.terraform/providers" >/dev/null)
done
make_plan() { # fixture name, directory, plan arguments
  name=$1; dir=$2; shift 2
  cd "$work/$dir"
  terraform plan -refresh=false -lock=false -input=false -out="$name.bin" "$@" >/dev/null
  terraform show -json "$name.bin" > "$name.raw.json"
  jq 'del(.timestamp)' "$name.raw.json" > "$here/$name.json"
}
tag='default_tags={"aws-apn-id":"ra-abc123def4567"}'
make_plan default_tags basic -var "$tag" & p1=$!
make_plan missing basic & p2=$!
make_plan conflict basic -var "$tag" -var 'bucket_tags={"aws-apn-id":"pc:otherproduct"}' & p3=$!
make_plan removed removed & p4=$!
make_plan computed_defaults computed & p5=$!
for p in $p1 $p2 $p3 $p4 $p5; do wait "$p"; done
echo "Fixtures written. Working files are in $work"
