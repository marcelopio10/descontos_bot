#!/usr/bin/env bash
# Renova ML_COOKIE e ML_CSRF_TOKEN no .env sem exibir os valores (2026-11-06).
#
# Jeito 1 — arquivo JSON exportado pela extensão de cookies (Cookie-Editor e
# similares), com o navegador logado na conta de afiliado:
#   scripts/ml_session_update.sh --json /caminho/cookies.json
#   Monta o cabeçalho Cookie com todos os cookies de mercadolivre.com.br, tenta ler
#   o token CSRF da página do gerador de links e, se não achar, pede o valor do
#   cabeçalho x-csrf-token. O arquivo JSON é apagado no fim.
#
# Jeito 2 — colar os cabeçalhos (F12 > Rede > requisição "links" ao gerar um link
# em https://www.mercadolivre.com.br/afiliados/linkbuilder):
#   scripts/ml_session_update.sh
#   ML_COOKIE = cabeçalho "cookie"; ML_CSRF_TOKEN = cabeçalho "x-csrf-token".
#   Os dois valores precisam vir da MESMA requisição "links".
#
# 2026-11-26: leitura sem o limite de 4095 caracteres do terminal, limpeza de
# prefixos/aspas, diagnóstico sem valores e pré-teste antes de mexer no .env.
# HTTP 403 do ML = CSRF não confere com o cookie _csrf; HTTP 302 = sessão vencida.
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"
JSON_FILE=""
if [ "${1:-}" = "--json" ]; then
  JSON_FILE="${2:-}"
  [ -f "$JSON_FILE" ] || { echo "Arquivo não encontrado: $JSON_FILE" >&2; exit 2; }
fi

TTY_STATE=""
restore_tty() { [ -n "$TTY_STATE" ] && stty "$TTY_STATE" 2>/dev/null; TTY_STATE=""; }
trap restore_tty EXIT INT TERM

# Lê um valor sem eco. Em terminal, desliga o modo canônico: no modo canônico o
# Linux corta a linha colada em 4095 caracteres e o cookie chegava truncado.
read_secret() {
  local prompt="$1" value=""
  printf '%s' "$prompt" >&2
  if [ -t 0 ]; then
    TTY_STATE="$(stty -g)"
    stty -echo -icanon min 1 time 0
    IFS= read -r value || true
    restore_tty
  else
    IFS= read -r value || true
  fi
  printf '\n' >&2
  printf '%s' "$value"
}

# Remove espaços, CR, aspas e o nome do cabeçalho se vier junto ("cookie: ...").
clean_value() {
  python3 -c '
import re, sys
value = sys.stdin.read().replace("\r", "").replace("\n", "").strip()
if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'"'"'":
    value = value[1:-1].strip()
value = re.sub(r"^(cookie|x-csrf-token)\s*:\s*", "", value, flags=re.I)
print(value, end="")
'
}

if [ -n "$JSON_FILE" ]; then
  ML_COOKIE_NEW="$(python3 - "$JSON_FILE" <<'EOF'
import json, sys
cookies = json.load(open(sys.argv[1], encoding='utf-8'))
pairs, seen = [], set()
for cookie in cookies:
    domain = str(cookie.get('domain') or '').lstrip('.')
    name, value = cookie.get('name'), cookie.get('value')
    if not domain.endswith('mercadolivre.com.br') or not name or value in (None, '') or name in seen:
        continue
    seen.add(name)
    pairs.append(f'{name}={value}')
print('; '.join(pairs))
EOF
)"
  echo "Cookies lidos do arquivo: $(echo "$ML_COOKIE_NEW" | tr ';' '\n' | grep -c '=' || true)"
  ML_CSRF_NEW=""
else
  ML_COOKIE_NEW="$(read_secret 'Cole o ML_COOKIE e tecle Enter: ' | clean_value)"
  ML_CSRF_NEW="$(read_secret 'Cole o ML_CSRF_TOKEN e tecle Enter: ' | clean_value)"
fi

if [ "${#ML_COOKIE_NEW}" -lt 100 ]; then
  echo "Cookie curto demais (${#ML_COOKIE_NEW} caracteres); nada foi alterado." >&2
  exit 2
fi

# Produto de teste: o ML ativo visto por último no banco. Um produto fixo envelhece
# e o ML passa a responder HTTP 400 (erro 1008) mesmo com a sessão boa (29/11).
FALLBACK_URL='https://www.mercadolivre.com.br/raquete-eletrica-fixa-rqt-001-snel-cor-branco/p/MLB47241184'
TEST_URL="$(sqlite3 -readonly "$ROOT/data/descontos_bot.db" \
  "SELECT product_url FROM offers_offer WHERE is_active = 1 AND product_url LIKE 'https://www.mercadolivre.com.br/%/p/MLB%' ORDER BY last_seen_at DESC LIMIT 1;" 2>/dev/null || true)"
if ! [[ "$TEST_URL" =~ ^https://www\.mercadolivre\.com\.br/[A-Za-z0-9._~%/-]+$ ]]; then
  TEST_URL="$FALLBACK_URL"
fi
export ML_TEST_URL="$TEST_URL"
echo "Produto de teste: ${TEST_URL##*/p/}"

# Pré-teste com os valores novos, antes de tocar no .env. Diagnóstico vai para a
# tela sem valores; a saída padrão traz só o token CSRF que funcionou.
echo "Testando a sessão nova no Mercado Livre..."
PROBE_STATUS=0
ML_CSRF_OK="$(ML_COOKIE_NEW="$ML_COOKIE_NEW" ML_CSRF_NEW="$ML_CSRF_NEW" PYTHONPATH="$ROOT" \
    "$ROOT/.venv/bin/python3" - <<'EOF'
import os, re, sys
from scrapers.base import build_impersonated_session

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36')
ENDPOINT = 'https://www.mercadolivre.com.br/affiliate-program/api/v2/stripe/user/links'
PRODUCT = os.environ['ML_TEST_URL']
cookie = os.environ['ML_COOKIE_NEW']
csrf = os.environ.get('ML_CSRF_NEW', '')
tag = ''
for line in open('.env', encoding='utf-8'):
    key, _, value = line.rstrip('\n').partition('=')
    if key.strip() == 'ML_AFFILIATE_TAG':
        tag = value.strip().strip('"\'')


def say(text):
    print(text, file=sys.stderr)


names = [part.split('=', 1)[0].strip() for part in cookie.split(';') if '=' in part]
say(f'  cookie: {len(cookie)} caracteres, {len(names)} pares; cookie _csrf presente: '
    f'{"sim" if "_csrf" in names else "NÃO"}; ssid presente: {"sim" if "ssid" in names else "NÃO"}')
if csrf:
    say(f'  x-csrf-token: {len(csrf)} caracteres (o habitual é 36)')
    if csrf == cookie or ';' in csrf:
        say('  ATENÇÃO: o x-csrf-token colado parece ser o cookie de novo (área de '
            'transferência não foi atualizada). Vou tentar o token da página.')
if len(cookie) in (4095, 4096):
    say('  ATENÇÃO: cookie com exatamente 4095/4096 caracteres; pode ter sido truncado.')


def post(token):
    response = build_impersonated_session('chrome124').post(
        ENDPOINT,
        headers={
            'accept': 'application/json, text/plain, */*',
            'content-type': 'application/json',
            'cookie': cookie,
            'origin': 'https://www.mercadolivre.com.br',
            'referer': PRODUCT,
            'user-agent': UA,
            'x-csrf-token': token,
        },
        json={'url': PRODUCT, 'tag': tag},
        timeout=15,
        allow_redirects=False,
    )
    ok = False
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        body = {}
    if 200 <= response.status_code < 300 and isinstance(body, dict):
        ok = bool(body.get('short_url'))
    if response.status_code == 400 and isinstance(body, dict):
        error = body.get('error') if isinstance(body.get('error'), dict) else {}
        say(f'  HTTP 400 do ML (erro {error.get("error_code", "?")}: {error.get("message", "")}). '
            'A sessão e o CSRF foram aceitos; o ML recusou o produto de teste.')
    return response.status_code, ok


def page_csrf():
    response = build_impersonated_session('chrome124').get(
        'https://www.mercadolivre.com.br/afiliados/linkbuilder',
        headers={'cookie': cookie, 'user-agent': UA},
        timeout=20,
        allow_redirects=False,
    )
    if response.status_code != 200:
        return response.status_code, ''
    for pattern in (r'name="csrf-token"\s+content="([^"]+)"', r'"csrfToken"\s*:\s*"([^"]+)"',
                    r'"csrf"\s*:\s*"([^"]+)"', r'"_csrf"\s*:\s*"([^"]+)"'):
        match = re.search(pattern, response.text)
        if match:
            return 200, match.group(1)
    return 200, ''


if csrf:
    status, ok = post(csrf)
    if ok:
        say('  Gerador de links: OK com o x-csrf-token colado.')
        print(csrf, end='')
        sys.exit(0)
    if status == 302:
        say('  HTTP 302: o ML mandou para o login. O cookie colado não está logado '
            '(sessão vencida ou cookie de outra aba/conta).')
        sys.exit(3)
    if status == 403:
        say('  HTTP 403: o x-csrf-token não confere com o cookie _csrf. '
            'Tentando ler o token da página do gerador de links...')
    else:
        say(f'  HTTP {status} com o x-csrf-token colado. Tentando o token da página...')

status, token = page_csrf()
if status == 302:
    say('  A página do gerador de links redirecionou para o login: o cookie não está logado.')
    sys.exit(3)
if not token:
    say(f'  Não achei o token CSRF na página (HTTP {status}).')
    sys.exit(4)
status, ok = post(token)
if ok:
    say('  Gerador de links: OK com o token CSRF lido da página.')
    print(token, end='')
    sys.exit(0)
say(f'  O token da página também foi recusado (HTTP {status}).')
sys.exit(5)
EOF
)" || PROBE_STATUS=$?

if [ "$PROBE_STATUS" -ne 0 ] || [ -z "$ML_CSRF_OK" ]; then
  if [ -n "$JSON_FILE" ] && [ "$PROBE_STATUS" -eq 4 ]; then
    echo "Rode de novo sem --json, colando cookie e x-csrf-token da mesma requisição \"links\"." >&2
  fi
  echo "Sessão nova recusada no pré-teste; o .env NÃO foi alterado." >&2
  echo "Refaça a cópia: F12 > Rede, gere um link, clique na requisição POST \"links\" e" >&2
  echo "copie os valores de \"cookie\" e \"x-csrf-token\" dessa MESMA requisição." >&2
  exit 1
fi
ML_CSRF_NEW="$ML_CSRF_OK"
unset ML_CSRF_OK

BACKUP="$ROOT/.env.bak-$(date +%Y%m%d-%H%M%S)"
cp -p .env "$BACKUP"
chmod 600 "$BACKUP"

ML_COOKIE_NEW="$ML_COOKIE_NEW" ML_CSRF_NEW="$ML_CSRF_NEW" python3 - <<'EOF'
import os
path = '.env'
lines = open(path, encoding='utf-8').read().splitlines()
values = {'ML_COOKIE': os.environ['ML_COOKIE_NEW'], 'ML_CSRF_TOKEN': os.environ['ML_CSRF_NEW']}
seen = set()
out = []
for line in lines:
    key = line.split('=', 1)[0].strip()
    if key in values:
        out.append(f'{key}={values[key]}')
        seen.add(key)
    else:
        out.append(line)
out += [f'{key}={value}' for key, value in values.items() if key not in seen]
open(path, 'w', encoding='utf-8').write('\n'.join(out) + '\n')
EOF
unset ML_COOKIE_NEW ML_CSRF_NEW
if [ -n "$JSON_FILE" ]; then
  shred -u "$JSON_FILE" 2>/dev/null || rm -f "$JSON_FILE"
  echo "Arquivo JSON apagado."
fi

echo "Validando a sessão no gerador de links do Mercado Livre (mesmo código do bot)..."
if systemd-run --user --wait --pipe --quiet \
    -p WorkingDirectory="$ROOT" -p EnvironmentFile="$ROOT/.env" \
    -p "Environment=PATH=$ROOT/.venv/bin:/usr/bin:/bin" -p Environment=DJANGO_SETTINGS_MODULE=core.settings \
    -p "Environment=ML_TEST_URL=$TEST_URL" \
    "$ROOT/.venv/bin/python3" -c "
import os
import django; django.setup()
from scrapers import mercado_livre
result = mercado_livre.build_from_env()._affiliate_adapter.generate_result(os.environ['ML_TEST_URL'])
raise SystemExit(0 if result.generated else 1)
"; then
  echo "Sessão válida. Backup do .env anterior: $BACKUP"
  echo "Reinicie o bot para usar a sessão nova:  systemctl --user restart run-bot.service"
  echo "(reiniciar fora da janela 23h-08h dispara um ciclo de envio na hora)"
else
  cp -p "$BACKUP" .env
  echo "A sessão passou no pré-teste, mas o bot a recusou; o .env anterior foi restaurado." >&2
  echo "Provável problema de aspas/caracteres no .env; avise o Hermes." >&2
  exit 1
fi
