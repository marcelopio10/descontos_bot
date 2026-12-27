/**
 * GET /api/go?code=<código>
 *
 * Encurtador próprio do descontos.bot para o convite do grupo do WhatsApp.
 * Os links curtos (ex.: descontos-bot.vercel.app/st) chegam aqui por rewrite
 * no vercel.json. Cada código identifica a origem da divulgação:
 *
 *   st  Status do WhatsApp do Marcelo
 *   ig  Instagram (link da bio)
 *   fb  Facebook
 *   ct  convite direto para contatos
 *   gr  indicação feita dentro do próprio grupo
 *   dir diretórios de grupos
 *   ads anúncio pago (fase 2)
 *   dm  resposta automática do Instagram (campanha QUERO)
 *
 * Registra o clique na lista `go:events` do Vercel KV (código, horário,
 * user-agent, IP ofuscado) e redireciona (302) para o convite. Falha do KV
 * nunca bloqueia o redirecionamento. Código desconhecido vai para o convite
 * do mesmo jeito, registrado como `outro`.
 */
import { kv } from '@vercel/kv';

const EVENTS_KEY = 'go:events';
const GROUP_INVITE = 'https://chat.whatsapp.com/EKf4vnNG8MdLurY9xKrqAm';
const CODES = new Set(['st', 'ig', 'fb', 'ct', 'gr', 'dir', 'ads', 'dm']);

async function handle(request) {
  const { searchParams } = new URL(request.url);
  const raw = (searchParams.get('code') || '').toLowerCase();
  const code = CODES.has(raw) ? raw : 'outro';

  const event = {
    code,
    clicked_at: new Date().toISOString(),
    user_agent: request.headers.get('user-agent') || '',
    referer: request.headers.get('referer') || '',
    ip_hash: hashIp(clientIp(request)),
  };

  try {
    await kv.rpush(EVENTS_KEY, JSON.stringify(event));
  } catch {
    // falha silenciosa: o redirecionamento vale mais que o registro
  }

  return new Response(null, {
    status: 302,
    headers: {
      Location: GROUP_INVITE,
      'Cache-Control': 'no-store',
      'X-Robots-Tag': 'noindex',
    },
  });
}

export const GET = handle;
export const HEAD = handle;

function clientIp(request) {
  return (
    request.headers.get('x-forwarded-for')?.split(',')[0]?.trim() ||
    request.headers.get('x-real-ip') ||
    'unknown'
  );
}

function hashIp(ip) {
  // mesmo ofuscamento do /api/click: evita guardar IP em claro
  let hash = 0;
  const str = `descontos.bot:${ip}:go`;
  for (let i = 0; i < str.length; i++) {
    hash = ((hash << 5) - hash) + str.charCodeAt(i);
    hash |= 0;
  }
  return Math.abs(hash).toString(16).padStart(8, '0');
}
