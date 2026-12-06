#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
OUT="$ROOT/deploy/out"
CONFIG="${HM_ENV:-$HERE/hm.env}"

source "$CONFIG"

GROUND_LABEL="hm-ground-$SUFFIX"
GROUND_FQDN="$GROUND_LABEL.$REGION.cloudapp.azure.com"
DRONE_GROUPS="${DRONE_GROUPS:-R1 R2|S1 S2|S3 S4|K1 K2}"
IFS='|' read -ra DGROUPS <<< "$DRONE_GROUPS"
GROUND_SCHEME="${GROUND_SCHEME:-https}"
GROUND_URL="$GROUND_SCHEME://$GROUND_FQDN"
if [[ "$GROUND_SCHEME" == "https" ]]; then SITE_ADDRESS="$GROUND_FQDN"; else SITE_ADDRESS=":80"; fi
IMAGE="ghcr.io/$(echo "$GITHUB_USER" | tr '[:upper:]' '[:lower:]')/hivemind-mesh:latest"
VM_NAME="hm-ground"

aci_name() { echo "hm-drones-$1"; }
aci_label() { echo "hm-drones-$SUFFIX-$1"; }
aci_fqdn() { echo "$(aci_label "$1").$REGION.azurecontainer.io"; }
aci_all() { local i; for ((i = 1; i <= ${#DGROUPS[@]}; i++)); do aci_name "$i"; done; }
drone_hosts() { local i; for ((i = 1; i <= ${#DGROUPS[@]}; i++)); do aci_fqdn "$i"; done; echo localhost 127.0.0.1; }

c_ok() { printf '\033[92m[OK]\033[0m %s\n' "$*"; }
c_info() { printf '\033[96m[..]\033[0m %s\n' "$*"; }
c_err() { printf '\033[91m[!!]\033[0m %s\n' "$*" >&2; }
step() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }

need_config() {
  if [[ "$GITHUB_USER" == "your-github-login" ]]; then
    c_err "впишіть свій логін GitHub у deploy/azure/hm.env (GITHUB_USER=...)"
    exit 1
  fi
}

wait_url() {
  local url="$1" seconds="$2" i
  for ((i = 0; i < seconds; i += 5)); do
    if curl -fsS -m 5 -o /dev/null "$url"; then return 0; fi
    sleep 5
  done
  return 1
}

providers() {
  for ns in Microsoft.Compute Microsoft.Network Microsoft.ContainerInstance; do
    state="$(az provider show -n "$ns" --query registrationState -o tsv 2>/dev/null || echo NotRegistered)"
    if [[ "$state" != "Registered" ]]; then
      c_info "реєструю провайдер $ns (одноразово, до 2 хв)"
      az provider register -n "$ns" --wait -o none
    fi
  done
}

group() {
  az group create -n "$RG" -l "$REGION" -o none
  c_ok "група ресурсів $RG у регіоні $REGION"
}

cloud_init() {
  mkdir -p "$OUT"
  local f="$OUT/ground-cloud-init.yaml"
  {
    echo "#cloud-config"
    echo "package_update: true"
    echo "packages: [docker.io, docker-compose-v2]"
    echo "write_files:"
    for name in docker-compose.yml Caddyfile map-config.json; do
      echo "  - path: /opt/hm-ground/$name"
      echo "    encoding: b64"
      echo "    content: $(base64 -w0 "$ROOT/deploy/ground/$name")"
    done
    echo "  - path: /opt/hm-ground/.env"
    echo "    content: |"
    echo "      SITE_ADDRESS=$SITE_ADDRESS"
    echo "runcmd:"
    echo "  - [sh, -c, 'fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile && echo \"/swapfile none swap sw 0 0\" >> /etc/fstab']"
    echo "  - [systemctl, enable, --now, docker]"
    echo "  - [usermod, -aG, docker, azureuser]"
    echo "  - [sh, -c, 'cd /opt/hm-ground && docker compose pull && docker compose up -d']"
  } > "$f"
  echo "$f"
}

cmd_ground() {
  step "IaaS: віртуальна машина з Communication Control, Redis і Hive Map"
  providers
  group
  if az vm show -g "$RG" -n "$VM_NAME" -o none 2>/dev/null; then
    c_ok "ВМ $VM_NAME вже існує"
  else
    local init size created=""
    init="$(cloud_init)"
    for size in $VM_SIZES; do
      c_info "створюю ВМ $VM_NAME розміру $size (Ubuntu 24.04)..."
      if az vm create -g "$RG" -n "$VM_NAME" -l "$REGION" \
          --image Canonical:ubuntu-24_04-lts:server:latest --size "$size" \
          --admin-username azureuser --generate-ssh-keys \
          --public-ip-sku Standard --public-ip-address-dns-name "$GROUND_LABEL" \
          --os-disk-size-gb 30 --custom-data "$init" -o none; then
        created="$size"; break
      fi
      c_info "розмір $size недоступний, пробую наступний"
    done
    [[ -n "$created" ]] || { c_err "не вдалося створити ВМ (див. помилку вище: регіон або розмір)"; exit 1; }
    c_ok "ВМ створено: $created"
  fi
  az vm open-port -g "$RG" -n "$VM_NAME" --port 80,443 --priority 1010 -o none
  c_ok "у мережевій групі безпеки відкрито порти 80 і 443"
  c_info "чекаю, доки cloud-init поставить Docker і підніме контейнери (3-6 хв)..."
  if wait_url "$GROUND_URL/health" 600; then
    c_ok "наземна станція працює: $GROUND_URL"
    c_ok "Hive Map: $GROUND_URL/    Swagger CC: $GROUND_URL/swagger"
  else
    c_err "за 10 хв $GROUND_URL/health не відповів; подивіться: bash deploy/azure/hm.sh logs ground"
    exit 1
  fi
}

cmd_certs() {
  mkdir -p "$OUT/certs"
  local hosts
  hosts="$(drone_hosts | tr '\n' ' ' | xargs)"
  if [[ -f "$OUT/certs/server.pem" && "$(cat "$OUT/certs/hosts.txt" 2>/dev/null)" == "$hosts" ]]; then
    c_ok "сертифікати дронів уже є: $OUT/certs"
    return 0
  fi
  python3 -c "import cryptography" 2>/dev/null || python3 -m pip install --user -q cryptography
  python3 "$ROOT/scripts/gen_certs.py" --out "$OUT/certs" --hosts $hosts >/dev/null
  echo "$hosts" > "$OUT/certs/hosts.txt"
  c_ok "новий власний CA і сертифікат дронів для: $hosts"
  return 10
}

ca_fp() {
  python3 -c "import sys;from cryptography import x509;from cryptography.hazmat.primitives import hashes;print(x509.load_pem_x509_certificate(open(sys.argv[1],'rb').read()).fingerprint(hashes.SHA256()).hex()[:16])" "$OUT/certs/ca.pem"
}

cmd_render_env() {
  cmd_certs >/dev/null || true
  step "Змінні оточення для Render (HiveMind)"
  echo "HIVE_CC_URL=$GROUND_URL"
  echo "HIVE_TLS_CA_B64=$(base64 -w0 "$OUT/certs/ca.pem")"
  echo
  c_info "відбиток CA: $(ca_fp) — у https://<HiveMind>/api/v1/status поле droneCaFingerprint має бути таким самим"
  c_info "HIVE_TLS_CA_B64 — це публічний сертифікат CA (не секрет): з ним HiveMind перевіряє дронів"
}

cmd_swarm() {
  need_config
  step "CaaS: рій дронів в Azure Container Instances (${#DGROUPS[@]} контейнерні групи)"
  providers
  group
  local rc=0
  cmd_certs || rc=$?
  if [[ $rc -eq 10 ]]; then
    c_err "сертифікати дронів створено заново, тому HiveMind на Render треба дати новий CA:"
    echo "HIVE_TLS_CA_B64=$(base64 -w0 "$OUT/certs/ca.pem")"
    c_info "Render → hm-hive → Environment → HIVE_TLS_CA_B64 → вставте значення вище → Save, rebuild and deploy"
    c_info "коли Render знову Live, запустіть ще раз: bash deploy/azure/hm.sh swarm"
    exit 1
  fi
  if az container show -g "$RG" -n hm-drones -o none 2>/dev/null; then
    az container delete -g "$RG" -n hm-drones --yes -o none
  fi
  local i n drones name label fqdn ports
  for ((i = 1; i <= ${#DGROUPS[@]}; i++)); do
    drones="${DGROUPS[$((i - 1))]}"
    name="$(aci_name "$i")"; label="$(aci_label "$i")"; fqdn="$(aci_fqdn "$i")"
    read -ra list <<< "$drones"
    ports=()
    for ((n = 0; n < ${#list[@]}; n++)); do ports+=("$((9101 + n))" "$((9201 + n))"); done
    if az container show -g "$RG" -n "$name" -o none 2>/dev/null; then
      az container delete -g "$RG" -n "$name" --yes -o none
    fi
    c_info "група $i/${#DGROUPS[@]}: $name, дрони $drones, порти ${ports[*]}"
    az container create -g "$RG" -n "$name" -l "$REGION" \
      --image "$IMAGE" --os-type Linux --cpu 0.5 --memory 1 \
      --ip-address Public --dns-name-label "$label" --ports "${ports[@]}" --protocol TCP \
      --restart-policy Always \
      --command-line "python scripts/cloud_swarm.py" \
      --environment-variables HIVE_URL="$HIVE_URL" CC_URL="$GROUND_URL" PUBLIC_HOST="$fqdn" \
        SWARM_DRONES="$drones" LOG_LEVEL=INFO \
      --secure-environment-variables \
        SWARM_TLS_CERT_B64="$(base64 -w0 "$OUT/certs/server.pem")" \
        SWARM_TLS_KEY_B64="$(base64 -w0 "$OUT/certs/server.key")" \
        SWARM_TLS_CA_B64="$(base64 -w0 "$OUT/certs/ca.pem")" \
      -o none
    c_ok "$name запущена: $fqdn"
  done
  az container list -g "$RG" \
    --query "[?starts_with(name,'hm-drones')].{Group:name, State:provisioningState, FQDN:ipAddress.fqdn, CPU:containers[0].resources.requests.cpu, MemoryGB:containers[0].resources.requests.memoryInGb}" -o table
}

cmd_status() {
  step "Ресурси в $RG"
  az resource list -g "$RG" --query "[].{Type:type, Name:name, Region:location}" -o table || true
  step "Перевірка сервісів"
  curl -fsS -m 8 "$GROUND_URL/health" >/dev/null && c_ok "наземна станція $GROUND_URL" || c_err "наземна станція не відповідає"
  curl -fsS -m 60 "$HIVE_URL/api/v1/ping" >/dev/null && c_ok "HiveMind $HIVE_URL" || c_err "HiveMind не відповідає (Render міг приспати сервіс — відкрийте URL ще раз)"
  local hives
  hives="$(curl -fsS -m 8 "$GROUND_URL/api/v1/client/hive" 2>/dev/null | grep -o '"HiveID"' | wc -l || true)"
  c_info "Communication Control бачить точок на мапі: $hives"
  az container list -g "$RG" --query "[?starts_with(name,'hm-drones')].{Group:name, State:provisioningState}" -o table 2>/dev/null || true
}

cmd_logs() {
  case "${1:-swarm}" in
    swarm) for name in $(aci_all); do echo "== $name"; az container logs -g "$RG" -n "$name" | tail -n "${2:-20}"; done ;;
    ground)
      az vm run-command invoke -g "$RG" -n "$VM_NAME" --command-id RunShellScript \
        --scripts "cloud-init status; cd /opt/hm-ground && docker compose ps && docker compose logs --tail 25" \
        --query "value[0].message" -o tsv ;;
    *) c_err "logs swarm | logs ground"; exit 1 ;;
  esac
}

cmd_ground_mode() {
  local mode="${1:-}" addr
  case "$mode" in
    https) addr="$GROUND_FQDN" ;;
    http) addr=":80" ;;
    *) c_err "ground-mode http | ground-mode https"; exit 1 ;;
  esac
  az vm run-command invoke -g "$RG" -n "$VM_NAME" --command-id RunShellScript \
    --scripts "cd /opt/hm-ground && echo SITE_ADDRESS=$addr > .env && docker compose up -d gateway" -o none
  sed -i "s/^GROUND_SCHEME=.*/GROUND_SCHEME=$mode/" "$CONFIG"
  c_ok "наземна станція тепер працює по $mode: $mode://$GROUND_FQDN (GROUND_SCHEME у hm.env оновлено)"
  c_info "не забудьте оновити HIVE_CC_URL у Render і перезапустити рій: bash deploy/azure/hm.sh swarm"
}

cmd_ssh() { ssh -o StrictHostKeyChecking=accept-new "azureuser@$GROUND_FQDN" "${@}"; }

cmd_restart_swarm() {
  c_info "перезапускаю всі контейнерні групи рою (імітація відмови сегмента)..."
  for name in $(aci_all); do az container restart -g "$RG" -n "$name" --no-wait -o none; done
  c_ok "рій перезапущено; дрони повторно приєднаються до HiveMind за 20-60 с"
}

cmd_stop() {
  for name in $(aci_all); do az container stop -g "$RG" -n "$name" -o none 2>/dev/null || true; done
  c_ok "рій зупинено"
  az vm deallocate -g "$RG" -n "$VM_NAME" -o none && c_ok "ВМ вимкнено (deallocate) — за обчислення не платимо"
}

cmd_start() {
  az vm start -g "$RG" -n "$VM_NAME" -o none && c_ok "ВМ увімкнено"
  wait_url "$GROUND_URL/health" 300 && c_ok "наземна станція працює" || c_err "наземна станція ще не відповідає"
  for name in $(aci_all); do az container start -g "$RG" -n "$name" --no-wait -o none; done
  c_ok "рій запускається"
}

cmd_delete() {
  az group delete -n "$RG" --yes --no-wait
  c_ok "групу $RG видаляю у фоні — разом з ВМ, IP, дисками і контейнерами"
}

cmd_info() {
  echo "Наземна станція (IaaS, Azure VM):    $GROUND_URL"
  echo "HiveMind (PaaS, Render):             $HIVE_URL"
  local i
  for ((i = 1; i <= ${#DGROUPS[@]}; i++)); do
    echo "Рій, група $i (CaaS, Azure ACI):     $(aci_fqdn "$i")  дрони ${DGROUPS[$((i - 1))]}"
  done
  echo "Образ (GitHub Container Registry):   $IMAGE"
}

case "${1:-help}" in
  ground) cmd_ground ;;
  certs) cmd_certs ;;
  render-env) cmd_render_env ;;
  swarm) cmd_swarm ;;
  status) cmd_status ;;
  logs) shift; cmd_logs "$@" ;;
  ssh) shift; cmd_ssh "$@" ;;
  ground-mode) shift; cmd_ground_mode "$@" ;;
  restart-swarm) cmd_restart_swarm ;;
  stop) cmd_stop ;;
  start) cmd_start ;;
  delete) cmd_delete ;;
  info) cmd_info ;;
  *)
    echo "bash deploy/azure/hm.sh ground | render-env | swarm | status | logs swarm|ground | ssh | info | ground-mode http|https | restart-swarm | stop | start | delete"
    ;;
esac
