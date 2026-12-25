#!/bin/bash
set -e

APP_DIR=/home/ubuntu/SoftSpend/Python
LOG_DIR=/var/log/softspend
SERVICE_NAME=softspend

echo "Atualizando pacotes do sistema..."
sudo apt update

echo "Instalando dependencias de build para Pillow..."
sudo apt install -y \
    python3-venv \
    libjpeg-dev \
    libpng-dev \
    libwebp-dev \
    libtiff-dev \
    zlib1g-dev \
    libfreetype6-dev \
    liblcms2-dev \
    libopenjp2-7-dev \
    libharfbuzz-dev \
    libfribidi-dev

# Em distros com Python 3.14 (ex: Ubuntu 26.04 resolute), wheels oficiais do
# Pillow ainda nao estao disponiveis. Instalar python3-pil do sistema e criar
# a venv com acesso aos pacotes do sistema evita compilacao do source.
sudo apt install -y python3-pil

echo "Criando diretorio de logs..."
sudo mkdir -p "$LOG_DIR"
sudo chown ubuntu:ubuntu "$LOG_DIR"

echo "Criando virtualenv (com acesso a pacotes do sistema)..."
python3 -m venv "$APP_DIR/.venv" --system-site-packages

echo "Instalando dependencias Python..."
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "Instalando service systemd..."
sudo cp "$(dirname "$0")/$SERVICE_NAME.service" /etc/systemd/system/
sudo systemctl daemon-reload

echo "Instalando logrotate..."
sudo cp "$(dirname "$0")/logrotate-softspend" /etc/logrotate.d/softspend

echo "Habilitando e iniciando servico..."
sudo systemctl enable "$SERVICE_NAME"
sudo systemctl restart "$SERVICE_NAME"

# ---------------------------------------------------------------------------
# Backup diario do MySQL (docs/backup-mysql.md, §3 e §12)
#
# Instala o timer, mas so o liga quando /etc/softspend/backup.env tem o
# bucket e /etc/softspend/backup.cnf existe (criados pelo roteiro do §12).
# Nunca sobrescreve esses dois arquivos.
# ---------------------------------------------------------------------------
echo "Instalando backup do MySQL..."
BACKUP_ETC=/etc/softspend
sudo install -d -m 700 -o root -g root "$BACKUP_ETC"
sudo install -d -m 700 -o root -g root /var/backups/softspend
if [ ! -f "$BACKUP_ETC/backup.env" ]; then
    sudo install -m 600 -o root -g root "$(dirname "$0")/backup.env.example" "$BACKUP_ETC/backup.env"
fi
# Log criado como ubuntu para o logrotate (que roda como ubuntu) conseguir
# compactar; o root so acrescenta linhas.
sudo touch "$LOG_DIR/backup.log"
sudo chown ubuntu:ubuntu "$LOG_DIR/backup.log"
sudo chmod 640 "$LOG_DIR/backup.log"
sudo cp "$(dirname "$0")/softspend-backup.service" "$(dirname "$0")/softspend-backup.timer" /etc/systemd/system/
sudo systemctl daemon-reload
if ! command -v mysqldump >/dev/null; then
    echo "AVISO: mysqldump nao encontrado; o backup nao vai funcionar."
fi
if sudo grep -Eq '^BACKUP_S3_BUCKET=[^[:space:]]+' "$BACKUP_ETC/backup.env" \
        && sudo test -f "$BACKUP_ETC/backup.cnf"; then
    sudo systemctl enable --now softspend-backup.timer
    echo "Timer do backup ligado: systemctl list-timers softspend-backup.timer"
else
    echo "AVISO: backup instalado mas desligado. Preencha BACKUP_S3_BUCKET em"
    echo "      $BACKUP_ETC/backup.env e crie $BACKUP_ETC/backup.cnf"
    echo "      (docs/backup-mysql.md §12) e rode este script de novo."
fi

# ---------------------------------------------------------------------------
# Teste mensal de restauração do backup (docs/backup-mysql.md, §8.2 e §12)
#
# Instala o timer, mas só o liga quando /etc/softspend/restore.cnf existe
# (criado pelo roteiro do §12). Nunca cria nem sobrescreve esse arquivo.
# ---------------------------------------------------------------------------
echo "Instalando teste mensal de restauração do backup..."
sudo cp "$(dirname "$0")/softspend-backup-teste.service" "$(dirname "$0")/softspend-backup-teste.timer" /etc/systemd/system/
sudo systemctl daemon-reload
if sudo test -f "$BACKUP_ETC/restore.cnf"; then
    sudo systemctl enable --now softspend-backup-teste.timer
    echo "Timer do teste de restauração ligado: systemctl list-timers softspend-backup-teste.timer"
else
    echo "AVISO: teste de restauração instalado mas desligado. Crie o usuário"
    echo "      softspend_restore e o $BACKUP_ETC/restore.cnf"
    echo "      (docs/backup-mysql.md §12) e rode este script de novo."
fi

# ---------------------------------------------------------------------------
# Conciliação diária das assinaturas (docs/assinatura.md §2.7)
#
# Instala o timer, mas só o liga quando o .env da API tem as variáveis APPLE_*
# completas (e Python/certificados_apple/ tem os certificados raiz) OU tem
# GOOGLE_PLAY_CREDENCIAIS (docs/assinatura.md §9.6). O job roda só a loja
# configurada.
# ---------------------------------------------------------------------------
echo "Instalando conciliação diária das assinaturas..."
APP_ENV="$APP_DIR/.env"
touch "$LOG_DIR/assinaturas.log"
sudo cp "$(dirname "$0")/softspend-assinaturas.service" "$(dirname "$0")/softspend-assinaturas.timer" /etc/systemd/system/
sudo systemctl daemon-reload
apple_ok=true
for var in APPLE_BUNDLE_ID APPLE_APP_ID APPLE_ISSUER_ID APPLE_KEY_ID; do
    if ! grep -Eq "^${var}=[^[:space:]]+" "$APP_ENV" 2>/dev/null; then
        apple_ok=false
    fi
done
if ! grep -Eq '^APPLE_PRIVATE_KEY(_PATH)?=[^[:space:]]+' "$APP_ENV" 2>/dev/null; then
    apple_ok=false
fi
if ! ls "$APP_DIR"/certificados_apple/*.cer >/dev/null 2>&1; then
    apple_ok=false
fi
google_ok=false
if grep -Eq '^GOOGLE_PLAY_CREDENCIAIS=[^[:space:]]+' "$APP_ENV" 2>/dev/null; then
    google_ok=true
fi
if [ "$apple_ok" = true ] || [ "$google_ok" = true ]; then
    sudo systemctl enable --now softspend-assinaturas.timer
    echo "Timer das assinaturas ligado (Apple: $apple_ok, Google: $google_ok):"
    echo "      systemctl list-timers softspend-assinaturas.timer"
else
    sudo systemctl disable --now softspend-assinaturas.timer 2>/dev/null || true
    echo "AVISO: conciliação das assinaturas instalada mas desligada. Preencha"
    echo "      APPLE_* em $APP_ENV e os certificados em"
    echo "      $APP_DIR/certificados_apple/ (docs/assinatura.md §2.2), ou"
    echo "      GOOGLE_PLAY_CREDENCIAIS (§9.4), e rode este script de novo."
fi

# ---------------------------------------------------------------------------
# Alerta por e-mail quando uma unidade diária falha (docs/backup-mysql.md §7)
#
# O template softspend-alerta@.service é chamado pelo OnFailure= do backup e
# das assinaturas, e publica no tópico SNS de ALERTA_SNS_TOPICO. Com a
# variável vazia o alerta não publica nada. Nunca sobrescreve o alerta.env.
# ---------------------------------------------------------------------------
echo "Instalando alerta por e-mail..."
sudo cp "$(dirname "$0")/softspend-alerta@.service" /etc/systemd/system/
if [ ! -f "$BACKUP_ETC/alerta.env" ]; then
    sudo install -m 600 -o root -g root "$(dirname "$0")/alerta.env.example" "$BACKUP_ETC/alerta.env"
fi
sudo systemctl daemon-reload
if sudo grep -Eq '^ALERTA_SNS_TOPICO=[^[:space:]]+' "$BACKUP_ETC/alerta.env"; then
    echo "Alertas ligados: o OnFailure do backup e das assinaturas publica no SNS."
else
    echo "AVISO: alertas desligados. Preencha ALERTA_SNS_TOPICO em"
    echo "      $BACKUP_ETC/alerta.env (docs/backup-mysql.md §4.2) e rode"
    echo "      este script de novo."
fi

# ---------------------------------------------------------------------------
# nginx + TLS
#
# A config final referencia os certificados do Let's Encrypt. Numa maquina nova
# eles ainda nao existem, e instalar essa config direto deixa o nginx sem subir
# (`nginx -t` falha), o que por sua vez impede o certbot de responder ao desafio
# HTTP-01. Por isso o fluxo e: config HTTP-only -> certbot -> config final.
# ---------------------------------------------------------------------------
echo "Instalando nginx e certbot..."
sudo apt install -y nginx certbot python3-certbot-nginx

NGINX_CONF="$(dirname "$0")/nginx-softspend.conf"
DOMAIN="${DOMAIN:-softspend.com.br}"
ACME_WEBROOT=/var/www/certbot

if [ ! -f "$NGINX_CONF" ]; then
    echo "AVISO: $NGINX_CONF nao encontrado; nginx nao foi configurado."
    exit 0
fi

sudo mkdir -p "$ACME_WEBROOT"

# Paginas estaticas (/termos, /privacidade, /suporte), servidas direto pelo
# nginx de /var/www/softspend, sem passar pelo uvicorn.
SITE_DIR=/var/www/softspend
sudo mkdir -p "$SITE_DIR"
sudo cp "$(dirname "$0")/../site/"*.html "$SITE_DIR/"

# Config minima: serve o desafio ACME e faz proxy da API sobre HTTP. Sem
# referencia a certificado, entao o nginx sempre sobe.
sudo tee /etc/nginx/sites-available/softspend > /dev/null <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name $DOMAIN www.$DOMAIN;
    client_max_body_size 20M;

    location /.well-known/acme-challenge/ {
        root $ACME_WEBROOT;
    }

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 180s;
        proxy_send_timeout 180s;
    }
}
EOF

sudo rm -f /etc/nginx/sites-enabled/default
sudo ln -sf /etc/nginx/sites-available/softspend /etc/nginx/sites-enabled/softspend
sudo nginx -t
sudo systemctl enable nginx
sudo systemctl restart nginx

CERT_DIR="/etc/letsencrypt/live/$DOMAIN"
if [ ! -f "$CERT_DIR/fullchain.pem" ]; then
    if [ -n "${CERTBOT_EMAIL:-}" ]; then
        echo "Obtendo certificado SSL para $DOMAIN..."
        sudo certbot certonly --webroot -w "$ACME_WEBROOT" \
            -d "$DOMAIN" --agree-tos --non-interactive \
            --email "$CERTBOT_EMAIL" || true
    else
        echo "AVISO: CERTBOT_EMAIL nao definido; certificado nao foi emitido."
    fi
fi

# So troca para a config com TLS se o certificado realmente existir. Caso
# contrario o nginx segue no ar em HTTP — degradado, mas nao fora do ar.
if [ -f "$CERT_DIR/fullchain.pem" ]; then
    echo "Aplicando config nginx com TLS..."
    sudo cp /etc/nginx/sites-available/softspend /tmp/softspend-nginx-http.bak
    sudo cp "$NGINX_CONF" /etc/nginx/sites-available/softspend

    if sudo nginx -t; then
        sudo systemctl reload nginx
        echo "TLS ativo em https://$DOMAIN"
    else
        echo "ERRO: config TLS invalida; revertendo para HTTP."
        sudo cp /tmp/softspend-nginx-http.bak /etc/nginx/sites-available/softspend
        sudo nginx -t && sudo systemctl reload nginx
        exit 1
    fi
else
    echo "AVISO: sem certificado em $CERT_DIR; nginx segue apenas em HTTP."
    echo "      Depois de apontar o DNS para esta instancia, rode:"
    echo "      sudo certbot certonly --webroot -w $ACME_WEBROOT -d $DOMAIN"
    echo "      e execute este script novamente."
fi

echo "Pronto. Logs em: $LOG_DIR"
echo "Comandos uteis:"
echo "  sudo systemctl status $SERVICE_NAME"
echo "  sudo journalctl -u $SERVICE_NAME -f"
echo "  tail -f $LOG_DIR/app.log"
