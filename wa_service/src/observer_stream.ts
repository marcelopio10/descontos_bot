/**
 * Observer contínuo (2026-12-08).
 *
 * Mantém a sessão Baileys do observer (wa_service/auth_state_observer) sempre
 * conectada e grava cada mensagem nova dos grupos da allowlist numa fila em
 * disco (JSON Lines, um arquivo por dia UTC). O importador do Django
 * (`manage.py import_observer_stream`, a cada 5 min) lê só o que foi gravado
 * depois da última leitura.
 *
 * Notificações do celular do dono: o que as silencia é o aparelho vinculado
 * se declarar "online" (presence available). Aqui `markOnlineOnConnect` é
 * false, a presença é anunciada como `unavailable` a cada conexão e nada é
 * marcado como lido (sem `readMessages`, sem `sendReceipt` de leitura).
 * Mensagens de conversas pessoais são descartadas em memória: só os grupos de
 * `WA_OBSERVER_GROUP_JIDS` chegam ao disco.
 *
 * Uso: node dist/observer_stream.js --spool-dir ../runtime/observer/stream
 * Saídas: 3 não pareado, 4 sessão desvinculada (parear de novo); qualquer
 * outra queda é reconectada aqui mesmo com espera crescente.
 */
import "./log_guard.js";
import { appendFileSync, chmodSync, existsSync, mkdirSync, renameSync, writeFileSync } from "fs";
import path from "path";
import { DisconnectReason, type WAMessage } from "@whiskeysockets/baileys";
import { getObserverConfig, type ObservedMessage } from "./observer.js";
import {
  EXIT_LOGGED_OUT,
  EXIT_NOT_PAIRED,
  collectGroupMessages,
  getObserverAuthDir,
  isPaired,
  openSocket,
  statusCode,
} from "./observer_once.js";

const SUBJECT_REFRESH_MS = 6 * 60 * 60_000;
const STATUS_EVERY_MS = 30_000;
const MAX_BACKOFF_MS = 5 * 60_000;
const SEEN_LIMIT = 20_000;

interface StreamStatus {
  state: "connecting" | "open" | "closed" | "logged_out" | "stopped";
  pid: number;
  started_at: string;
  updated_at: string;
  connected_since: string | null;
  last_message_at: string | null;
  last_close_code: number | null;
  reconnects: number;
  written_total: number;
  written_by_group: Record<string, number>;
}

function parseSpoolDir(argv: string[]): string {
  const index = argv.indexOf("--spool-dir");
  const value = index >= 0 ? argv[index + 1] : "";
  if (!value) throw new Error("Uso: observer_stream.js --spool-dir DIRETORIO");
  return path.resolve(value);
}

function ensureDir(dir: string): void {
  if (!existsSync(dir)) mkdirSync(dir, { recursive: true, mode: 0o700 });
}

function writeStatus(dir: string, status: StreamStatus): void {
  status.updated_at = new Date().toISOString();
  const target = path.join(dir, "status.json");
  const tmp = `${target}.tmp-${process.pid}`;
  writeFileSync(tmp, JSON.stringify(status, null, 2), { encoding: "utf-8", mode: 0o600 });
  renameSync(tmp, target);
}

export function spoolFileFor(dir: string, when: Date = new Date()): string {
  return path.join(dir, `spool-${when.toISOString().slice(0, 10).replace(/-/g, "")}.jsonl`);
}

function appendMessages(dir: string, messages: ObservedMessage[]): void {
  if (messages.length === 0) return;
  const file = spoolFileFor(dir);
  const created = !existsSync(file);
  // Uma linha por mensagem, gravadas de uma vez: o importador só lê linhas
  // completas (terminadas em \n), então nunca pega uma linha pela metade.
  appendFileSync(file, messages.map((message) => JSON.stringify(message)).join("\n") + "\n", { encoding: "utf-8", mode: 0o600 });
  if (created) chmodSync(file, 0o600);
}

async function main(): Promise<number> {
  const spoolDir = parseSpoolDir(process.argv.slice(2));
  ensureDir(spoolDir);
  const config = getObserverConfig();
  if (!config.enabled || config.groupJids.length === 0) {
    console.log("[observer-stream] observer desligado (WA_OBSERVER_ENABLED/WA_OBSERVER_GROUP_JIDS).");
    return 0;
  }
  const authDir = getObserverAuthDir();
  if (!isPaired(authDir)) {
    console.error("[observer-stream] sessão não pareada: rode scripts/observer_pair.sh.");
    return EXIT_NOT_PAIRED;
  }

  const allowed = new Set(config.groupJids);
  const subjects = new Map<string, string>();
  const seen = new Set<string>();
  const status: StreamStatus = {
    state: "connecting",
    pid: process.pid,
    started_at: new Date().toISOString(),
    updated_at: "",
    connected_since: null,
    last_message_at: null,
    last_close_code: null,
    reconnects: 0,
    written_total: 0,
    written_by_group: {},
  };
  writeStatus(spoolDir, status);

  let stopping = false;
  let currentEnd: (() => void) | null = null;
  const stop = () => {
    stopping = true;
    status.state = "stopped";
    writeStatus(spoolDir, status);
    currentEnd?.();
  };
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);

  const record = (raws: WAMessage[]) => {
    const batch = new Map<string, ObservedMessage>();
    collectGroupMessages(raws, subjects, batch, allowed);
    const fresh: ObservedMessage[] = [];
    for (const [key, message] of batch) {
      if (seen.has(key)) continue;
      seen.add(key);
      fresh.push(message);
      const name = subjects.get(message.group_jid) || message.group_subject;
      status.written_by_group[name] = (status.written_by_group[name] ?? 0) + 1;
    }
    if (seen.size > SEEN_LIMIT) {
      // Só serve para descartar repetição imediata; o importador deduplica de vez.
      const keep = [...seen].slice(-SEEN_LIMIT / 2);
      seen.clear();
      keep.forEach((key) => seen.add(key));
    }
    if (fresh.length) {
      appendMessages(spoolDir, fresh);
      status.written_total += fresh.length;
      status.last_message_at = new Date().toISOString();
    }
  };

  let backoff = 5_000;
  let exitCode = 0;
  while (!stopping) {
    status.state = "connecting";
    writeStatus(spoolDir, status);
    const { sock, flush } = await openSocket(authDir);
    let pendingDone = false;
    let drain: ReturnType<typeof setInterval> | undefined;
    let subjectTimer: ReturnType<typeof setInterval> | undefined;
    const statusTimer = setInterval(() => writeStatus(spoolDir, status), STATUS_EVERY_MS);

    const refreshSubjects = async () => {
      try {
        const groups = await sock.groupFetchAllParticipating();
        for (const [jid, meta] of Object.entries(groups)) {
          if (allowed.has(jid) && meta.subject) subjects.set(jid, meta.subject);
        }
        const target = path.join(path.dirname(spoolDir), "grupos-participantes.json");
        const tmp = `${target}.tmp-${process.pid}`;
        writeFileSync(
          tmp,
          JSON.stringify(
            {
              atualizado_em: new Date().toISOString(),
              grupos: Object.entries(groups)
                .map(([jid, meta]) => ({ jid, nome: meta.subject ?? "", membros: meta.participants?.length ?? null }))
                .sort((a, b) => a.nome.localeCompare(b.nome)),
            },
            null,
            2
          ),
          { encoding: "utf-8", mode: 0o600 }
        );
        renameSync(tmp, target);
      } catch (err) {
        console.error(`[observer-stream] não foi possível ler os nomes dos grupos: ${err}`);
      }
    };

    const outcome = await new Promise<"restart" | "logged_out" | "stopped">((resolve) => {
      let finished = false;
      const finish = (value: "restart" | "logged_out" | "stopped") => {
        if (finished) return;
        finished = true;
        if (drain) clearInterval(drain);
        if (subjectTimer) clearInterval(subjectTimer);
        clearInterval(statusTimer);
        try {
          sock.ev.flush();
        } catch {
          /* socket já fechado */
        }
        resolve(value);
      };
      currentEnd = () => finish("stopped");

      sock.ev.on("messages.upsert", ({ messages }) => record((messages ?? []) as WAMessage[]));
      sock.ev.on("connection.update", async ({ connection, lastDisconnect, receivedPendingNotifications, qr }) => {
        if (qr) {
          finish("logged_out");
          return;
        }
        if (connection === "open") {
          backoff = 5_000;
          status.state = "open";
          status.connected_since = new Date().toISOString();
          writeStatus(spoolDir, status);
          console.log(`[observer-stream] conectado ${status.connected_since}`);
          // Presença "indisponível": o celular continua mostrando notificações.
          sock.sendPresenceUpdate("unavailable").catch(() => undefined);
          // Pendências acima de 100 não liberam o buffer do Baileys sozinhas
          // (ver observer_once.ts); pede os lotes seguintes até o fim.
          drain = setInterval(() => {
            if (pendingDone) {
              if (drain) clearInterval(drain);
              return;
            }
            sock.ev.flush();
            sock.sendNode({ tag: "ib", attrs: {}, content: [{ tag: "offline_batch", attrs: { count: "100" } }] }).catch(() => undefined);
          }, 8_000);
          await refreshSubjects();
          subjectTimer = setInterval(refreshSubjects, SUBJECT_REFRESH_MS);
        }
        if (receivedPendingNotifications && !pendingDone) {
          pendingDone = true;
          sock.ev.flush();
          console.log(`[observer-stream] pendências recebidas; total gravado ${status.written_total}`);
        }
        if (connection === "close") {
          const code = statusCode(lastDisconnect?.error) ?? null;
          status.last_close_code = code;
          console.log(`[observer-stream] conexão fechada (código ${code ?? "?"}).`);
          finish(code === DisconnectReason.loggedOut ? "logged_out" : "restart");
        }
      });
    });

    await flush();
    try {
      sock.end(undefined);
    } catch {
      /* já encerrado */
    }
    if (outcome === "stopped") break;
    if (outcome === "logged_out") {
      status.state = "logged_out";
      writeStatus(spoolDir, status);
      console.error("[observer-stream] sessão desvinculada pelo WhatsApp: rode scripts/observer_pair.sh.");
      exitCode = EXIT_LOGGED_OUT;
      break;
    }
    status.state = "closed";
    status.reconnects += 1;
    writeStatus(spoolDir, status);
    console.log(`[observer-stream] reconectando em ${Math.round(backoff / 1000)}s`);
    await new Promise((resolve) => setTimeout(resolve, backoff));
    backoff = Math.min(backoff * 2, MAX_BACKOFF_MS);
  }
  writeStatus(spoolDir, status);
  return exitCode;
}

const invokedDirectly = process.argv[1] && path.resolve(process.argv[1]).endsWith(path.join("dist", "observer_stream.js"));
if (invokedDirectly) {
  main()
    .then((code) => setTimeout(() => process.exit(code), 1_500))
    .catch((err) => {
      console.error(`[observer-stream] erro: ${err instanceof Error ? err.stack ?? err.message : err}`);
      process.exit(1);
    });
}
