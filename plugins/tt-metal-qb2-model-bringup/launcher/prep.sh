#!/bin/bash
# prep.sh run.env : prepares this host once: tt-metal at TT_METAL_REF, or the checkout CHECKOUT at its HEAD (a branch
# bringup-RUN, submodules, build, python_env), the
# weights at HF_REVISION, and a device smoke test. Each step is skipped when already done. Runs as a user service
# (survives logout); follow it with: tail -f $WORK/prep.log
# If the host has no build tools (clang-20, cmake, ninja), everything is built and run inside tt-metal's dev container
# (TT_DEV_IMAGE), started here with the same paths; launch.sh then runs Claude inside it through $WORK/claude-ctr.
set -euo pipefail
# shellcheck disable=SC2034
D=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null
source "${1:?usage: prep.sh run.env}"
CCD=${RUN_CLAUDE_CONFIG:-${CLAUDE_CONFIG_DIR:-}}   # the Claude config the container must see
CK=${CHECKOUT:-$WORK/tt-metal}
mkdir -p "$WORK"; cat > "$WORK/prep-steps.sh" <<EOS
#!/bin/bash
set -uo pipefail
ts(){ echo "\$(date -u +%FT%TZ) \$*"; }
fail(){ ts "FAILED: \$*"; exit 1; }
cd $WORK
export HF_HOME=$WORK/hf HF_TOKEN_PATH=${HF_TOKEN_PATH:-\$HOME/.cache/huggingface/token}
if [ ! -e $CK/.git ]; then ts clone; git clone https://github.com/tenstorrent/tt-metal.git $CK || fail clone; fi
cd $CK
if ! git rev-parse -q --verify bringup-$RUN >/dev/null; then
  if [ -n "${CHECKOUT:-}" ]; then [ -z "\$(git status --porcelain -uno)" ] || fail "uncommitted changes in $CK (commit them, or use a worktree as CHECKOUT)"; git checkout -b bringup-$RUN || fail branch
  else git fetch -q origin $TT_METAL_REF && git checkout -b bringup-$RUN FETCH_HEAD || fail "checkout $TT_METAL_REF"; fi
fi
git submodule update --init --recursive || fail submodules
git log -1 --format='tt-metal %H %cd %s'
[ -f .prep-built ] || { ts build; nice -n 15 ./build_metal.sh || fail build_metal; touch .prep-built; }
[ -x python_env/bin/python ] || { ts venv; PYTHON_ENV_DIR=\$PWD/python_env nice -n 15 ./create_venv.sh || fail create_venv; }
source python_env/bin/activate
ts weights; python -m pip -q install 'huggingface_hub[hf_xet]' >/dev/null 2>&1 || true
python - <<'PY' || fail weights
import json, os, struct
from huggingface_hub import snapshot_download
p = snapshot_download("$HF_MODEL", revision="$HF_REVISION", max_workers=8)
idx = os.path.join(p, "model.safetensors.index.json")
shards = sorted(set(json.load(open(idx))["weight_map"].values())) if os.path.exists(idx) else [f for f in os.listdir(p) if f.endswith(".safetensors")]
for s in shards:
    with open(os.path.join(p, s), "rb") as f: json.loads(f.read(struct.unpack("<Q", f.read(8))[0]))
print("weights ok:", p, len(shards), "shards")
PY
ts smoke
lsof /dev/tenstorrent/* >/dev/null 2>&1 && fail "boards busy"
TT_METAL_HOME=\$PWD PYTHONPATH=\$PWD timeout 600 python - <<'PY' || fail smoke
import ttnn
n = ttnn.get_num_devices(); m = ttnn.open_mesh_device(ttnn.MeshShape(1, n)); print("smoke ok:", n, "devices"); ttnn.close_mesh_device(m)
PY
df -BG --output=avail $WORK | tail -1 | awk '{print "free disk", \$1}'
ts PREP_DONE "checkout for launch.sh: $CK"
EOS
CTR=bringup-$RUN IMG=${TT_DEV_IMAGE:-ghcr.io/tenstorrent/tt-metal/tt-metalium/ubuntu-22.04-dev-amd64:latest}
cat > "$WORK/ctr.sh" <<EOS
#!/bin/bash
# starts the build container $CTR (same paths inside and out) and writes the claude wrapper $WORK/claude-ctr
set -e
if ! docker inspect $CTR >/dev/null 2>&1; then
  docker pull $IMG
  O=(); [ -d /dev/hugepages-1G ] && O+=(--volume /dev/hugepages-1G:/dev/hugepages-1G)
  if [ -n "$CCD" ]; then O+=(--volume $CCD:$CCD); else O+=(--volume \$HOME/.claude:\$HOME/.claude --volume \$HOME/.claude.json:\$HOME/.claude.json); fi
  [ -d /usr/libexec/docker/cli-plugins ] && O+=(--volume /usr/libexec/docker/cli-plugins:/usr/libexec/docker/cli-plugins:ro)
  docker run -d --name $CTR --init --restart unless-stopped --network host --ipc host --shm-size 32g \\
    --ulimit nofile=65536:65536 --user \$(id -u):\$(id -g) --group-add \$(getent group docker | cut -d: -f3) \\
    --device /dev/tenstorrent "\${O[@]}" --env HOME=\$HOME --env PATH=\$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin \\
    --env XDG_CACHE_HOME=$WORK/.cache --env CCACHE_DIR=$WORK/.cache/ccache --env TT_METAL_CACHE=$WORK/.cache/tt-metal-cache \\
    --volume $WORK:$WORK --volume /tmp:/tmp --volume \$HOME/.local/bin:\$HOME/.local/bin:ro \\
    --volume \$HOME/.local/share/claude:\$HOME/.local/share/claude:ro \\
    --volume \$HOME/.cache/huggingface:\$HOME/.cache/huggingface:ro \\
    --volume /var/run/docker.sock:/var/run/docker.sock --volume \$(command -v docker):/usr/local/bin/docker:ro \\
    --workdir $WORK --entrypoint sleep $IMG infinity
fi
docker start $CTR >/dev/null
cat > $WORK/claude-ctr <<'EOW'
#!/bin/bash
T=; [ -t 0 ] && T=-t
exec docker exec -i \$T -w "\$PWD" -e CLAUDE_CONFIG_DIR -e CLAUDE_CODE_OAUTH_TOKEN -e HF_HOME -e HF_TOKEN_PATH \\
  -e TERM -e COLORTERM -e VIRTUAL_ENV -e PATH $CTR \$HOME/.local/bin/claude "\$@"
EOW
chmod +x $WORK/claude-ctr
EOS
chmod +x "$WORK/prep-steps.sh" "$WORK/ctr.sh"
systemd-run --user --unit="prep-$RUN" --collect bash -c "if command -v clang++-20 && command -v cmake && command -v ninja; then $WORK/prep-steps.sh; else echo 'no build tools on the host: building in $IMG'; $WORK/ctr.sh && docker exec -w $WORK $CTR bash $WORK/prep-steps.sh; fi >> $WORK/prep.log 2>&1"
echo "prep started: tail -f $WORK/prep.log (ends with PREP_DONE or FAILED)"
