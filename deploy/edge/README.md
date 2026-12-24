# cs-edge — nginx і сертифікати сервера

Маленький окремий стек Docker Compose: nginx, через який працюють усі сайти сервера, і certbot, що подовжує їхні сертифікати.

| Адреса | Куди веде |
|---|---|
| `api.pythoncourse.me` | `course-supporter-app:8000` |
| `api.pythoncourse.me/netdata/` | `netdata:19999`, під паролем |
| `restoran-service.pythoncourse.me` | `fest-web:8000` (стек `ukrainiada-fest-menu`) |

| Файл | Що це |
|---|---|
| `docker-compose.edge.yaml` | стек: `nginx` і `certbot` |
| `nginx.conf` | головний конфіг, підключає фрагменти з `deploy/nginx/` |
| `../nginx/course-supporter.conf`, `../nginx/restoran-service.conf` | по одному фрагменту на сайт |
| `renew-certs.sh` | щоденне подовження сертифікатів і `nginx -s reload` |
| `.env.edge.example` | зразок налаштувань; справжній `.env.edge` живе лише на сервері |

**Викладення (`deploy.yml`) цей стек не чіпає.** Воно лише приносить нові файли на сервер (`git pull`); застосовує їх людина — розділ «Зміна конфігу».

Усі команди нижче виконуються з комп'ютера оператора, кожен блок копіюється цілком.

---

## Переїзд зі старого nginx (стек `lms-simply`)

**Коли.** Тихий час, не в годину викладення Course Supporter. Простій у кроці 4 — секунди, але довгі завантаження файлів у цей момент обірвуться.

**До початку.** Запит із цим стеком злито, і після злиття пройшло звичайне викладення — воно приносить файли на сервер. Перевірка:

```bash
ssh course-supporter 'ls /opt/course-supporter/deploy/edge/ && docker ps --filter name=^nginx$ --format "{{.Names}} {{.Status}}"'
```

Чого чекати: у переліку є `docker-compose.edge.yaml`, `nginx.conf`, `renew-certs.sh`; старий `nginx` — `Up`.

Кроки 1–3 нічого не змінюють у роботі сайтів, їх можна зробити заздалегідь.

### Крок 1. Налаштування і пароль netdata

Команда запитає логін для `/netdata/` і двічі — новий пароль. Символи пароля під час введення не показуються. Пароль має бути довгим і випадковим; нікуди, крім власного сховища паролів, його не записувати.

```bash
ssh -t course-supporter 'set -e
mkdir -p ~/cs-edge && chmod 700 ~/cs-edge
cd /opt/course-supporter/deploy/edge
[ -e .env.edge ] || echo "NETDATA_HTPASSWD_FILE=$HOME/cs-edge/netdata.htpasswd" > .env.edge
read -rp "Логін: " login
docker run --rm -it -u "$(id -u):$(id -g)" -v ~/cs-edge:/out httpd:2.4-alpine htpasswd -cB /out/netdata.htpasswd "$login"
chmod 644 ~/cs-edge/netdata.htpasswd
grep ^NETDATA_HTPASSWD_FILE .env.edge
ls -l ~/cs-edge/netdata.htpasswd'
```

Чого чекати: `Adding password for user …`; шлях у `.env.edge` — той самий, що й у файла в останньому рядку.

Чому права 644: файл читає процес nginx без прав root. Від інших користувачів сервера його закриває тека з правами 700.

Щоб змінити пароль пізніше, досить повторити цей блок: nginx перечитує файл на кожен запит. Параметр `-C` (складність хешу) не збільшувати: nginx перевіряє пароль на кожен запит панелі, і повільна перевірка гальмувала б усі сайти.

### Крок 2 (C). Копія сертифікатів

Копіює все зі старого тому в новий, крім `www.pythoncourse.me`: цей домен давно обслуговує Cloudflare, його подовження щоразу падало б. Старий том відкрито лише для читання.

```bash
ssh course-supporter 'bash -s' <<'EOF'
set -e
docker volume create \
  --label com.docker.compose.project=cs-edge \
  --label com.docker.compose.volume=letsencrypt \
  cs-edge_letsencrypt
docker run --rm -v lms-simply_certbot-etc:/old:ro -v cs-edge_letsencrypt:/new alpine sh -euc '
  [ -z "$(ls -A /new)" ] || { echo "СТОП: новий том не порожній"; exit 1; }
  cp -a /old/. /new/
  rm -rf /new/live/www.pythoncourse.me /new/archive/www.pythoncourse.me \
    /new/renewal/www.pythoncourse.me.conf
  ls /new/live /new/renewal'
EOF
```

Чого чекати: у `live` і в `renewal` — лише `api.pythoncourse.me` і `restoran-service.pythoncourse.me` (і файл `README`). Якщо там є ще якийсь домен — зупинитись і з'ясувати, чий він.

Звірка дат: перша команда показує сертифікати в новому томі, друга — ті, що їх зараз віддає сайт.

```bash
ssh course-supporter 'cd /opt/course-supporter && docker compose -p cs-edge --env-file deploy/edge/.env.edge -f deploy/edge/docker-compose.edge.yaml run --rm -T certbot certificates < /dev/null'
```

```bash
for h in api.pythoncourse.me restoran-service.pythoncourse.me; do echo "$h: $(openssl s_client -connect $h:443 -servername $h </dev/null 2>/dev/null | openssl x509 -noout -enddate)"; done
```

Чого чекати: обидва домени `VALID`, дати завершення збігаються.

Якщо між цим кроком і кроком 4 настало перше число місяця (старе подовження працює 1-го о 03:00 UTC) або дати розійшлися, копію треба зробити заново. **Лише поки новий стек не запущено:** `ssh course-supporter 'docker volume rm cs-edge_letsencrypt'` і повторити крок 2.

### Крок 3. Сухий прогін

Перевіряє новий конфіг зі справжніми сертифікатами й справжнім файлом паролів. Портів не займає, старий nginx працює далі.

```bash
ssh course-supporter 'cd /opt/course-supporter && docker compose -p cs-edge --env-file deploy/edge/.env.edge -f deploy/edge/docker-compose.edge.yaml run --rm -T --no-deps nginx nginx -t < /dev/null'
```

Чого чекати: `syntax is ok` і `test is successful`. Попередження `"ssl_stapling" ignored` — відоме, було й на старому nginx.

**Умова зупинки:** будь-що інше. Крок 4 не робити.

### Крок 4 (D). Перемикання

Після запуску команда до 40 секунд чекає, доки новий nginx віддасть `health` 200. Якщо не дочекається, показує його журнал і сама повертає старий.

```bash
ssh course-supporter 'bash -s' <<'EOF'
cd /opt/course-supporter
edge() { docker compose -p cs-edge --env-file deploy/edge/.env.edge -f deploy/edge/docker-compose.edge.yaml "$@" < /dev/null; }
health() { curl -sk -m 3 -o /dev/null -w '%{http_code}' --resolve api.pythoncourse.me:443:127.0.0.1 https://api.pythoncourse.me/health; }
docker stop nginx
edge up -d
ok=
for _ in $(seq 10); do sleep 1; if [ "$(health)" = 200 ]; then ok=1; break; fi; done
if [ -n "$ok" ]; then edge ps; echo "ПЕРЕМКНЕНО: працює cs-edge"
else edge logs --tail 20 nginx; edge down; docker start nginx; echo "ВІДКАТ: працює старий nginx"; fi
EOF
```

Чого чекати: `ПЕРЕМКНЕНО: працює cs-edge`. Якщо `ВІДКАТ` — сайти працюють через старий nginx; причина — у рядках журналу вище.

### Крок 5. Перевірки

```bash
curl -sS -o /dev/null -w 'health: %{http_code}\n' https://api.pythoncourse.me/health
curl -sS -o /dev/null -w 'http -> https: %{http_code} %{redirect_url}\n' http://api.pythoncourse.me/health
curl -sS -o /dev/null -w 'netdata без пароля: %{http_code}\n' https://api.pythoncourse.me/netdata/
curl -sS -o /dev/null -w 'restoran-service: %{http_code}\n' https://restoran-service.pythoncourse.me/
css=$(curl -sS https://restoran-service.pythoncourse.me/ | grep -oE '/static/[^"]+\.css' | head -1)
curl -sS -o /dev/null -w "restoran-service $css: %{http_code}\n" "https://restoran-service.pythoncourse.me$css"
openssl s_client -connect api.pythoncourse.me:443 -servername api.pythoncourse.me -tls1_2 -cipher ECDHE-ECDSA-CHACHA20-POLY1305 </dev/null 2>/dev/null | grep '^New'
```

| Перевірка | Чого чекати |
|---|---|
| `health` | `200` |
| `http -> https` | `301 https://api.pythoncourse.me/health` |
| `netdata без пароля` | `401` |
| `restoran-service` і файл `.css` | `200` і `200` |
| шифр | `Cipher is ECDHE-ECDSA-CHACHA20-POLY1305`. На старому nginx було `(NONE)`: рядок шифрів у його конфігу розірвано |

У браузері:

- портал <https://campus.pythoncourse.me> і панель <https://panel.pythoncourse.me> відкриваються, вхід працює;
- <https://api.pythoncourse.me/netdata/> питає пароль і пускає з новим.

Справжня адреса клієнта (від неї залежать обмеження частоти запитів). Журнал застосунку адрес не пише, тому перевіряються дві ланки, з яких вона складається:

```bash
ssh course-supporter 'bash -s' <<'EOF'
cd /opt/course-supporter
edge() { docker compose -p cs-edge --env-file deploy/edge/.env.edge -f deploy/edge/docker-compose.edge.yaml "$@" < /dev/null; }
echo "== адреси, які бачить nginx"; edge logs --no-log-prefix --since 10m nginx | grep 'GET /health' | grep curl | tail -1 | cut -d' ' -f1
echo "== адреса nginx"; docker inspect -f '{{(index .NetworkSettings.Networks "shared-net").IPAddress}}' "$(edge ps -q nginx)"
echo "== кому довіряє застосунок"; docker exec course-supporter-app printenv FORWARDED_ALLOW_IPS
EOF
```

Чого чекати: перша адреса — зовнішня адреса вашого комп'ютера, а не `172.…`; адреса nginx належить мережі з останнього рядка (`172.20.0.0/16`). Тоді застосунок бере адресу клієнта із заголовка, який ставить nginx. Береться останній запит `health` — той, який крок 5 щойно зробив ззовні; раніші запити зсередини сервера робить сам крок 4.

**Умова зупинки:** будь-яка перевірка не пройшла — відкат, потім розбір.

### Відкат

```bash
ssh course-supporter 'cd /opt/course-supporter && docker compose -p cs-edge --env-file deploy/edge/.env.edge -f deploy/edge/docker-compose.edge.yaml down; docker start nginx && sleep 2 && docker ps --filter name=^nginx$ --format "{{.Names}} {{.Status}}"; curl -sS -o /dev/null -w "health: %{http_code}\n" https://api.pythoncourse.me/health'
```

Старий контейнер зупинено, але не видалено, тому він повертається за секунди. Політики перезапуску в нього немає, тож після перезавантаження сервера сам він не підніметься і портів у `cs-edge` не забере. **Це працює, доки ніхто не виконав `docker system prune`:** він видаляє зупинені контейнери. На сервері його запускають старий cron (1-го числа о 03:00 UTC, крок 7) і кожне викладення `lms-simply`. Тому крок 7 робити того самого дня.

### Крок 6. Щоденне подовження сертифікатів

Репетиція: certbot проходить увесь шлях перевірки доменів через новий nginx, але сертифікатів не змінює.

```bash
ssh course-supporter '/opt/course-supporter/deploy/edge/renew-certs.sh --dry-run --no-random-sleep-on-renew'
```

Чого чекати: `all simulated renewals succeeded`, обидва домени `(success)`, останній рядок — `renew-certs: done`.

Рядок у cron користувача, під яким працює викладення (щодня о 04:17 UTC):

```bash
ssh course-supporter 'bash -s' <<'EOF'
line='17 4 * * * /opt/course-supporter/deploy/edge/renew-certs.sh >> $HOME/cs-edge/renew.log 2>&1'
{ crontab -l 2>/dev/null | grep -v renew-certs.sh; echo "$line"; } | crontab -
crontab -l
EOF
```

Наступного дня перевірити журнал:

```bash
ssh course-supporter 'tail -20 ~/cs-edge/renew.log'
```

Чого чекати: `certbot renew: exit code 0`, `nginx reload: exit code 0`, `done`. Certbot подовжує сертифікат приблизно за 30 днів до кінця; у решту днів пише `not yet due for renewal`. Коли подовжувати час, скрипт спершу чекає випадкову паузу до 8 хвилин.

Про збій подовження ніхто не сповіщає: рядок `FAILED` видно лише в цьому журналі.

### Крок 7. Прибрати старий рядок cron

Старе завдання подовжувало б уже нікому не потрібний том, намагалося б запустити старий nginx і видалило б його контейнер разом із можливістю швидкого відкату.

На сервері, під користувачем, якому належить тека `lms-simply` (не той, під яким працює викладення):

```bash
crontab -l > ~/crontab.before-cs-edge && crontab -l | grep -v renew-certbot.sh | crontab - ; crontab -l
```

Чого чекати: рядка з `renew-certbot.sh` більше немає, решта — на місці. Повернути, якщо був відкат: `crontab ~/crontab.before-cs-edge`.

Прибирання самого стека `lms-simply` — окремий крок, не раніше ніж за годину спостереження. Том `lms-simply_certbot-etc` новому стеку не потрібен.

---

## Зміна конфігу

Змінювати файли лише запитом у репозиторій: CI перевіряє їх командою `nginx -t`. Після злиття й викладення файли вже на сервері, але nginx працює зі старими. Застосувати — перевірка і, лише якщо вона пройшла, перестворення контейнера (1–2 секунди без nginx):

```bash
ssh course-supporter 'bash -s' <<'EOF'
cd /opt/course-supporter
edge() { docker compose -p cs-edge --env-file deploy/edge/.env.edge -f deploy/edge/docker-compose.edge.yaml "$@" < /dev/null; }
edge run --rm -T --no-deps nginx nginx -t && edge up -d --force-recreate nginx && sleep 3 && edge ps
EOF
```

`nginx -s reload` тут не допоможе: контейнер бачить ті файли, з якими стартував. Зате перезапуск контейнера чи сервера підхопить нові, тож зміну краще застосувати одразу після викладення, а не лишати до випадкового перезапуску.
