#!/usr/bin/env bash
#
# Turn an AMS judge host into a cp-judge host as well.
#
# Run as root on Ubuntu 24.04 (x86_64), after cxxprobe-worker is already up.
# The judge fleet's user-data calls this as its last step, in its own bash,
# and ignores a failure: a cp-judge problem here must never take down the
# cxxprobe worker that the same host exists for.
#
# No credentials in this file. The instance role gives AWS access and the
# control-plane key is read from SSM.
set -euxo pipefail

CPJUDGE_REF="${CPJUDGE_REF:-claude/cxxprobe-review-merge-4g5xuu}"
ISOLATE_COMMIT="${ISOLATE_COMMIT:-ab9bd12ab3679e6e9bd7cd9997a874c1511ff31d}"
REGION="${REGION:-ap-south-1}"
ACCOUNT="${ACCOUNT:-362249012864}"
# Set API_URL to an empty string to judge without reporting (host tests).
API_URL="${API_URL-https://api.amsaccess.com}"
Q="https://sqs.${REGION}.amazonaws.com/${ACCOUNT}"
# Priority order: scored submissions, then runs and builds, then rejudges.
QUEUES="${QUEUES:-$Q/cp-submit,$Q/cp-evaluation,$Q/cp-rejudge}"

echo "── cp-judge: toolchains ──────────────────────────────"
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq --no-install-recommends \
  build-essential pkg-config libcap-dev libsystemd-dev libseccomp-dev \
  python3 pypy3 openjdk-21-jdk-headless git ca-certificates

echo "── cp-judge: isolate ─────────────────────────────────"
if ! command -v isolate >/dev/null; then
  rm -rf /opt/isolate-src
  git clone https://github.com/ioi/isolate.git /opt/isolate-src
  git -C /opt/isolate-src checkout --quiet "$ISOLATE_COMMIT"
  make -C /opt/isolate-src -j"$(nproc)" isolate isolate-cg-keeper
  make -C /opt/isolate-src install
fi
id isolate >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin isolate
grep -q '^isolate:' /etc/subuid || echo 'isolate:2000000:100000' >> /etc/subuid
grep -q '^isolate:' /etc/subgid || echo 'isolate:2000000:100000' >> /etc/subgid
install -m 644 /opt/isolate-src/systemd/isolate.slice /etc/systemd/system/isolate.slice
install -m 644 /opt/isolate-src/systemd/isolate.service /etc/systemd/system/isolate.service
systemctl daemon-reload
systemctl enable --now isolate.service
isolate --cg --box-id=0 --init >/dev/null
isolate --cg --box-id=0 --cleanup

echo "── cp-judge: the worker ──────────────────────────────"
command -v uv >/dev/null || curl -fsSL https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
rm -rf /opt/cp-judge
# CPJUDGE_REF may be a branch, a tag or a full commit id; fetching by name
# works for all three, so the fleet can pin an exact commit.
git init -q /opt/cp-judge
cd /opt/cp-judge
git fetch -q --depth 1 https://github.com/Algorithms-Mathematics-Society/cp-judge.git "$CPJUDGE_REF"
git checkout -q FETCH_HEAD
uv sync --frozen --no-dev

echo "── cp-judge: secrets ─────────────────────────────────"
IMDS_TOKEN=$(curl -fsSL -X PUT "http://169.254.169.254/latest/api/token" \
  -H "X-aws-ec2-metadata-token-ttl-seconds: 300")
INSTANCE_ID=$(curl -fsSL -H "X-aws-ec2-metadata-token: $IMDS_TOKEN" \
  http://169.254.169.254/latest/meta-data/instance-id)
API_KEY=$(aws ssm get-parameter --region "$REGION" \
  --name /ams/prod/internal_api_secret --with-decryption \
  --query 'Parameter.Value' --output text)
mkdir -p /etc/cpjudge /var/cache/cpjudge
install -m 600 /dev/null /etc/cpjudge/env
cat > /etc/cpjudge/env <<EOF
CPJUDGE_API_URL=${API_URL}
CPJUDGE_API_KEY=${API_KEY}
CPJUDGE_QUEUES=${QUEUES}
CPJUDGE_WORKER_NAME=cp-${INSTANCE_ID}
CPJUDGE_CGROUPS=1
AWS_DEFAULT_REGION=${REGION}
EOF

echo "── cp-judge: self-test ───────────────────────────────"
# Every language end to end in the real sandbox. A host that cannot judge
# fails here, before it takes a single job, instead of returning SE.
/usr/local/bin/uv run --frozen --no-dev cpjudge doctor

echo "── cp-judge: service ─────────────────────────────────"
cat > /etc/systemd/system/cpjudge.service <<'EOF'
[Unit]
Description=cp-judge worker (Polygon problems)
After=network-online.target isolate.service
Wants=network-online.target
Requires=isolate.service
# A Spot interruption drains cxxprobe-worker; this follows it.
PartOf=cxxprobe-worker.service

[Service]
Type=simple
User=root
WorkingDirectory=/opt/cp-judge
EnvironmentFile=/etc/cpjudge/env
ExecStart=/usr/local/bin/uv run --frozen --no-dev cpjudge worker
Restart=always
RestartSec=5
KillSignal=SIGTERM
TimeoutStopSec=120

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now cpjudge.service

sleep 15
if systemctl is-active --quiet cpjudge; then
  echo "cp-judge alive after 15s"
  journalctl -u cpjudge -n 5 --no-pager -o cat || true
else
  echo "CP-JUDGE FAILED TO STAY UP"
  journalctl -u cpjudge -n 40 --no-pager || true
  exit 1
fi
