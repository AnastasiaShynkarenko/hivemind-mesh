# HiveMind Mesh — лабораторні роботи 1–5 і РГР

Варіант «**HiveMind Mesh**» курсу «Проєктування розподілених систем».
HiveMind працює як майстер-вузол і ретранслятор для рою дронів, будує mesh-топологію,
доставляє команди конкретному дрону найкращим маршрутом і стежить за зв'язністю рою.

| ЛР | Тема | Стан |
|----|------|------|
| 1 | Опис рішення і WBS: доменна модель, діаграми, прототип алгоритмів | ✅ |
| 2 | Сервіс Drone: під'єднання до HiveMind, під'єднання до інших дронів (+ каркас HiveMind) | ✅ |
| 3 | Передача даних HiveMind ↔ Drone, найкоротший зв'язок | ✅ |
| 4 | Перебудова топології за запитом (mesh, star, double star, tree, custom) | ✅ |
| 5 | Деградація зв'язків: емуляція, виявлення, РЕБ з Hive Map, самовідновлення топології | ✅ |
| РГР | Розгортання в хмарах: Azure VM (IaaS) + Render (PaaS) + Azure Container Instances (CaaS) | ✅ |

---

## 1. Що встановити (один раз)

1. **Python 3.11 або новіший** — <https://www.python.org/downloads/>
   (на Windows поставте галочку **«Add python.exe to PATH»**).
2. **Visual Studio Code** + розширення **Python** (Microsoft).
3. **Docker Desktop** — для Communication Control, Redis і Hive Map (ЛР2+).
   Без Docker рій можна запустити з вбудованим mock CC (див. нижче), але без мапи.

## 2. Відкрити проєкт і встановити залежності

1. Розпакуйте архів, у VS Code: **File → Open Folder…** → папка `hivemind-mesh`.
2. `Ctrl+Shift+P` → **Python: Create Environment** → **Venv** → Python 3.11+ →
   галочка `requirements.txt` → OK.

Або вручну (меню Terminal → New Terminal):

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1        # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

> PowerShell пише «running scripts is disabled» → один раз виконайте
> `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.

## 3. ЛР2 — запуск рою

### Крок 1. Communication Control, Redis і Hive Map (Docker)

```powershell
docker compose -f docker/docker-compose.yml up -d
```

* **Hive Map** — <http://127.0.0.1:3000>
* **Communication Control (Swagger)** — <http://127.0.0.1:8080/swagger>

Образи беруться з реєстру курсу (`registry.gitlab.com/kzotkin/hiveemulator/...`).

### Крок 2. HiveMind + 8 дронів

У VS Code: *Run and Debug* (`Ctrl+Shift+D`) → **«ЛР2: рій — HiveMind + 8 дронів (CC у Docker)»** → **F5**.
Або в терміналі:

```powershell
python scripts/run_swarm.py
```

Скрипт запускає HiveMind і кожен дрон **окремим процесом**, генерує сертифікати для HTTPS
(папка `certs/`) і показує логи всіх процесів з кольоровими префіксами. `Ctrl+C` зупиняє все.

На Hive Map з'являться точка `HIVE-01` і дрони `HIVE-01.R1`, `HIVE-01.S1` … Клік на мапі → Move:
HiveMind летить у точку, а дрони рухаються за ним, зберігаючи стрій.

> Windows може запитати дозвіл брандмауера для Python — дозвольте для приватних мереж,
> інакше CC з Docker не зможе надіслати команду HiveMind.

### Без Docker (mock CC)

```powershell
python scripts/run_swarm.py --mock-cc
```

Піднімається сумісна заглушка Communication Control на порту 8080 (той самий протокол, що й справжній модуль).

### Корисні команди (в іншому терміналі)

```powershell
python scripts/meshctl.py drones         # дрони та якість їхніх з'єднань
python scripts/meshctl.py routes         # маршрути HiveMind → кожен дрон
python scripts/meshctl.py connectivity   # покриття, мости, точки зчленування
python scripts/meshctl.py move 48.70 38.10
python scripts/meshctl.py stop
```

Документація API (Swagger): HiveMind — <http://127.0.0.1:5149/docs>, дрон R1 — <https://127.0.0.1:9101/docs>.

### Опції run_swarm.py

| Опція | Що робить |
|---|---|
| `--mock-cc` | запустити mock CC замість Docker |
| `--drones R1 S1 K1` | запустити лише вказані дрони |
| `--no-tls` | HTTP замість HTTPS між HiveMind і дронами |
| `--no-map` | не показувати дрони на Hive Map |
| `--telemetry-interval-ms 5000` | інтервал телеметрії HiveMind (CC за замовч. дає 30 с) |

## 3а. ЛР3 — передача команд дронам через mesh

HiveMind будує найкращий маршрут (Дейкстра за добутком якостей зв'язків) і передає команду
по ланцюжку дронів (source routing). Відповідь із телеметрією повертається тим самим шляхом.
Якщо проміжний дрон не може передати далі, він повертає NACK — HiveMind перебудовує маршрут в обхід.

```powershell
python scripts/meshctl.py routes                 # найкращі маршрути до всіх дронів
python scripts/meshctl.py route K2               # найкращий, найменше хопів, 3 альтернативи (Yen)
python scripts/meshctl.py send K2 telemetry      # команда і відповідь через mesh, з таблицею хопів
python scripts/meshctl.py shift S4 3 2           # S4 летить на 3 км на схід і 2 км на північ
python scripts/meshctl.py send S4 follow         # повернутися у стрій
python scripts/meshctl.py fault S2 S3 on         # «зламати» радіозв'язок S2 -> S3
python scripts/meshctl.py send K2 telemetry      # NACK і доставка обхідним маршрутом
python scripts/meshctl.py fault S2 S3 off
python scripts/meshctl.py poll                   # GetTelemetry до всіх дронів паралельно
python scripts/meshctl.py deliveries             # журнал доставок
```

API HiveMind: `POST /api/v1/mesh/drones/{id}/command`, `GET /api/v1/mesh/routes/{id}`,
`POST /api/v1/mesh/poll`, `GET /api/v1/mesh/deliveries`. API дрона: `POST /api/v1/mesh/relay`,
`POST /api/v1/drone/faults`, `GET /api/v1/drone/telemetry`. Команди від CC (мапа) для HiveMind можна
адресувати дрону полем `targetDroneId`.

## 3б. ЛР4 — перебудова топології за запитом

HiveMind будує план топології (mesh, star, double-star, tree, custom) з урахуванням радіусу зв'язку
і перебудовує рій у дві фази «make-before-break»: спершу дрони створюють нові зв'язки (add),
потім рвуть зайві (prune). План надсилається кожному дрону командою `SetTopology` через mesh (ЛР3);
дрони, до яких під час перебудови немає маршруту, отримують план з відповіді на свій звіт.

Сторінка **Mesh View**: http://127.0.0.1:5149/mesh/view — граф рою наживо, кнопки перебудови, метрики.

```powershell
python scripts/meshctl.py compare                    # метрики всіх топологій до перебудови
python scripts/meshctl.py preview star               # які зв'язки будуть у плані
python scripts/meshctl.py rebuild tree               # перебудувати і показати фази та метрики
python scripts/meshctl.py rebuild star
python scripts/meshctl.py rebuild double-star R1,S2,S3
python scripts/meshctl.py rebuild custom HIVE-01:R1 R1:S2 S2:S3 HIVE-01:R2 R2:S4
python scripts/meshctl.py plan                       # поточний план і чи відповідає йому рій
python scripts/meshctl.py history                    # журнал перебудов
python scripts/meshctl.py rebuild mesh               # повернутися до самоорганізації
```

API HiveMind: `POST /api/v1/mesh/topology/rebuild`, `POST /api/v1/mesh/topology/preview`,
`GET /api/v1/mesh/topology/status`, `GET /api/v1/mesh/topology/history`, `GET /api/v1/mesh/view-data`.

## 3в. ЛР5 — деградація зв'язків

Кожен дрон має endpoint емуляції деградації (вимога HMM-3):
`PUT /api/v1/drone/links/{peer}/degradation` з полями `qualityFactor`, `lossRate`, `latencyMs`, `durationS`, `source`;
`DELETE` того самого шляху знімає деградацію, `GET /api/v1/drone/degradation` показує стан.
Дрон вимірює доставку пінгів (EWMA) і визначає стан зв'язку з гістерезисом: Active → Degraded при q < 0,30,
назад лише при q ≥ 0,35; Down при q < 0,05 або 3 пропущених пінгах.

HiveMind стежить за станами зв'язків, пише події, а для керованої топології (tree, star, double-star)
перебудовує план, якщо зв'язок плану деградував (самовідновлення). Зони РЕБ, поставлені на Hive Map
(кнопка Place Interference), приходять від Communication Control командою SetInterference, і HiveMind
погіршує зв'язки дронів усередині зони.

```powershell
python scripts/meshctl.py health                 # стан усіх зв'язків, зони РЕБ, недосяжні дрони
python scripts/meshctl.py degrade R1 S2 0.25     # якість x0.25 (+ втрати, затримка: degrade R1 S2 0.5 0.3 80)
python scripts/meshctl.py watch R1 S2 15         # стан зв'язку щосекунди
python scripts/meshctl.py cut R1 S2              # 100 % втрат — зв'язок Down
python scripts/meshctl.py restore R1 S2          # зняти емуляцію (restore all — усі)
python scripts/meshctl.py jam 5.4 2.4 1.5        # локальна зона РЕБ без Hive Map (схід, північ, радіус, км)
python scripts/meshctl.py unjam                  # прибрати локальні зони
python scripts/meshctl.py heal off               # вимкнути самовідновлення (on — увімкнути)
python scripts/meshctl.py events                 # журнал подій деградації
```

API HiveMind: `GET /api/v1/mesh/degradation`, `POST|DELETE /api/v1/mesh/degradation/links`,
`PUT /api/v1/mesh/degradation/policy`, `POST|DELETE /api/v1/mesh/degradation/zones`,
`GET /api/v1/mesh/degradation/events`. На Mesh View є картка «Деградація зв'язків» і журнал подій.

## 3г. РГР — розгортання в хмарах

Система розкладена на три хмарні сегменти з різними моделями обслуговування:

| Сегмент | Що всередині | Модель | Де | Адреса |
|---|---|---|---|---|
| Наземна станція | Communication Control, Redis, Hive Map, шлюз Caddy (HTTPS) | IaaS | Azure Virtual Machine, Ubuntu 24.04 + Docker Compose | `https://hm-ground-<суфікс>.<регіон>.cloudapp.azure.com` |
| HiveMind | майстер-вузол mesh, Mesh View, API | PaaS | Render (Docker web service) | `https://hm-hive-….onrender.com` |
| Рій дронів | 8 дронів в одному контейнері | CaaS | Azure Container Instances | `hm-drones-<суфікс>.<регіон>.azurecontainer.io:9101-9108` |

Образ збирає GitHub Actions (`.github/workflows/ci.yml`: тести → образ у GitHub Container Registry).
Render збирає HiveMind з того самого `Dockerfile` (`render.yaml`), ACI бере готовий образ з GHCR.

Зв'язки між сегментами:
- HiveMind → CC і дрони → CC: `https://<наземна станція>/api/v1/hive/...` (сертифікат Let's Encrypt від Caddy);
- CC → HiveMind: `https://hm-hive-….onrender.com:443/api/v1/command` (TLS платформи Render);
- дрони → HiveMind: HTTPS з публічним сертифікатом Render;
- HiveMind → дрони: HTTPS на порти 9101-9108 з власним CA (сертифікат CA передається в Render змінною `HIVE_TLS_CA_B64`,
  ключ дронів — у захищені змінні ACI);
- дрони одного сегмента між собою — напряму через `127.0.0.1` (спільна мережа контейнерної групи);
- CC → дрони (кнопки Hive Map): `http://<рій>:9201-9208`.

Розгортання (деталі — у тексті захисту):

```bash
# Azure Cloud Shell (Bash)
git clone https://github.com/<логін>/hivemind-mesh.git && cd hivemind-mesh
bash deploy/azure/hm.sh ground        # ВМ + Docker + CC/Redis/Hive Map/Caddy (IaaS)
bash deploy/azure/hm.sh render-env    # значення HIVE_CC_URL і HIVE_TLS_CA_B64 для Render
# Render → New → Blueprint → цей репозиторій (PaaS), потім HIVE_URL у deploy/azure/hm.env
bash deploy/azure/hm.sh swarm         # рій у Azure Container Instances (CaaS)
bash deploy/azure/hm.sh status        # стан усіх сегментів
bash deploy/azure/hm.sh stop          # після захисту: вимкнути ВМ і рій (delete — видалити все)
```

```powershell
# на своєму ПК
python scripts/cloud_check.py                         # перевірка всіх трьох сегментів і наскрізна команда
$env:HM_HIVE = "https://hm-hive-….onrender.com"
python scripts/meshctl.py routes                      # meshctl працює з хмарним HiveMind
```

## 4. Тести

```powershell
python -m pytest -v
```

86 тестів: алгоритми ЛР1, протокол CC, інтеграційні сценарії ЛР2–ЛР5 зі справжніми HTTP-сервісами
(підключення з повторами, телеметрія, команди, втрата і відновлення CC, приєднання дронів,
рукостискання, рух у строю, втрата дрона, повторне приєднання після перезапуску HiveMind,
маршрутизація через mesh, NACK, планувальник топологій, двофазна перебудова, синхронізація зі звітів,
хмарний режим: змінні Render, довіра до публічних і власного CA, прямий зв'язок дронів одного сегмента).

## 4а. Перевірка перед записом захисту

```powershell
python scripts/preflight.py --fix            # швидко: середовище, Docker, CC, мапа, порти
python scripts/preflight.py --full --tests   # репетиція: пробний рій, Move/Stop через CC, тести
```

Останній рядок має бути **«ГОТОВО ДО ЗАПИСУ»**; на кожну проблему скрипт підказує, що зробити.

## 5. Структура проєкту

```
hivemind_mesh/
├── domain/          доменна модель (Drone, LinkInfo, GeoPoint, MeshCommand ...)
├── mesh/            граф рою, маршрутизація, зв'язність, топології, реєстр дронів
├── cc/              протокол і клієнт Communication Control, mock CC
├── hive/            сервіс HiveMind: стан, рух, логіка, HTTP API, точка входу
├── drone/           сервіс Drone: логіка, HTTP API, точка входу
├── config.py        налаштування (JSON / змінні середовища / аргументи)
├── net.py           HTTP(S)-клієнт, запуск серверів
└── logging_config.py
scripts/  run_swarm.py, meshctl.py, preflight.py, gen_certs.py, cloud_swarm.py, cloud_check.py
docker/   docker-compose.yml (Redis + CC + Hive Map) для локального запуску
deploy/   ground/ (Compose + Caddy для ВМ), azure/hm.sh і hm.env (Azure CLI)
Dockerfile, render.yaml, .github/workflows/ci.yml   образ, Render Blueprint, CI/CD
tests/    pytest
docs/     звіти, діаграми
```

## 6. Протокол реального Communication Control

Під час ЛР2 протокол звірено з вихідним кодом модуля (репозиторій `hiveemulator`); він відрізняється від методички:

| | Методичка | Реальний CC |
|---|---|---|
| Підключення | `POST /api/v1/connect` | `POST /api/v1/hive/connect` + поле `HiveSchema` |
| Телеметрія | `POST /api/v1/telemetry` | `POST /api/v1/hive/telemetry` |
| Формат JSON | camelCase, `Lat/Long` | PascalCase, `Latitude/Longitude` |
| Стан | рядок Stop/Move/Error | число: 1 Stop, 2 Move, 3 Error |
| Команди | `commandType` + `commandPayload` | `commandType` + `Destination` / `Interference` ... |
| Ping CC | `GET /ping` | відсутній → перевірка через `GET /api/v1/client/hive/{id}` |

HiveMind приймає обидва формати команд.
