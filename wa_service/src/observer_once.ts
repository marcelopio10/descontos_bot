/**
 * Observer em janela diária (2026-11-03).
 *
 * O observer usa o número pessoal do dono. Manter a sessão sempre conectada
 * silencia as notificações no celular, e a Evolution só oferece logout (que
 * obriga a parear de novo). Este comando abre a sessão Baileys, recebe as
 * mensagens que ficaram pendentes desde a última conexão, grava o JSON no
 * formato de `/observer/collect` e fecha o socket SEM logout: o aparelho
 * vinculado continua válido para a próxima janela.
 *
 * Uso:
 *   node dist/observer_once.js pair [--phone 5561999999999]
 *   node dist/observer_once.js collect --out runtime/observer/arquivo.json
 *
 * O WhatsApp desvincula aparelhos sem conexão por cerca de 14 dias: rodar a
 * coleta pelo menos uma vez por semana mantém o pareamento.
 */
import "./log_guard.js";
import makeWASocket, {
  Browsers,
  DisconnectReason,
  fetchLatestBaileysVersion,
  makeCacheableSignalKeyStore,
  useMultiFileAuthState,
  type WAMessage,
  type WASocket,
} from "@whiskeysockets/baileys";
import { Boom } from "@hapi/boom";
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "fs";
import path from "path";
import pino from "pino";
import qrcode from "qrcode-terminal";
import { getObserverConfig, normalizeIncomingMessage, type ObservedMessage } from "./observer.js";
import { getWaVersionOverride } from "./wa.js";

// OBSERVER_DEBUG=1 liga o log do Baileys no stderr para diagnóstico.
const logger = pino({ level: process.env.OBSERVER_DEBUG === "1" ? "debug" : "silent" }, pino.destination(2));

export const EXIT_NOT_PAIRED = 3;
export const EXIT_LOGGED_OUT = 4;
export const EXIT_TIMEOUT = 5;

interface Options {
  mode: "pair" | "collect";
  out: string;
  phone: string;
  maxMinutes: number;
  idleSeconds: number;
  reset: boolean;
  since: Date | null;
  browserKind: BrowserKind;
}

export function parseArgs(argv: string[]): Options {
  const mode = argv[0];
  if (mode !== "pair" && mode !== "collect") {
    throw new Error(
      "Uso: observer_once.js pair [--phone 55DDDNUMERO] [--reset] [--out ARQUIVO --since AAAA-MM-DD] | collect --out ARQUIVO"
    );
  }
  const value = (flag: string, fallback = ""): string => {
    const index = argv.indexOf(flag);
    return index >= 0 && argv[index + 1] ? argv[index + 1] : fallback;
  };
  const phone = value("--phone").replace(/\D/g, "");
  if (phone && (phone.length < 12 || phone.length > 13)) {
    throw new Error("--phone deve ter DDI + DDD + número, só dígitos (ex.: 5561999999999).");
  }
  const sinceRaw = value("--since");
  const since = sinceRaw ? new Date(`${sinceRaw}T00:00:00-03:00`) : null;
  if (since && Number.isNaN(since.getTime())) {
    throw new Error("--since deve estar no formato AAAA-MM-DD.");
  }
  const options: Options = {
    mode,
    out: value("--out"),
    phone,
    maxMinutes: Number.parseInt(value("--max-minutes", "10"), 10) || 10,
    idleSeconds: Number.parseInt(value("--idle-seconds", mode === "pair" ? "120" : "60"), 10) || 60,
    reset: argv.includes("--reset"),
    since,
    // Padrão: Desktop (pede o histórico completo) quando o pareamento é por QR;
    // Chrome quando é por código, que o celular aceita.
    browserKind: (value("--browser") || (phone ? "chrome" : "desktop")) === "chrome" ? "chrome" : "desktop",
  };
  if (mode === "collect" && !options.out) {
    throw new Error("collect exige --out ARQUIVO.");
  }
  return options;
}

export function getObserverAuthDir(): string {
  const dir = path.resolve(process.env.WA_OBSERVER_AUTH_DIR?.trim() || "auth_state_observer");
  const senderDir = path.resolve(process.env.WA_AUTH_DIR?.trim() || "auth_state");
  if (dir === senderDir) {
    // Mesma pasta da sessão de envio corromperia as chaves das duas sessões.
    throw new Error("WA_OBSERVER_AUTH_DIR não pode ser a mesma pasta de WA_AUTH_DIR.");
  }
  return dir;
}

export function isPaired(authDir: string): boolean {
  return isRegistered(authDir);
}

function writeJsonAtomic(filePath: string, payload: unknown): void {
  const dir = path.dirname(path.resolve(filePath));
  if (!existsSync(dir)) mkdirSync(dir, { recursive: true, mode: 0o700 });
  const tmp = `${filePath}.tmp-${process.pid}`;
  writeFileSync(tmp, JSON.stringify(payload, null, 2), { encoding: "utf-8", mode: 0o600 });
  renameSync(tmp, filePath);
}

type BrowserKind = "desktop" | "chrome";

// O tipo de aparelho escolhido no pareamento fica gravado junto da sessão para
// as coletas se identificarem do mesmo jeito.
function readBrowserKind(authDir: string): BrowserKind {
  try {
    const raw = JSON.parse(readFileSync(path.join(authDir, "observer-browser.json"), "utf-8"));
    return raw?.kind === "chrome" ? "chrome" : "desktop";
  } catch {
    return "desktop";
  }
}

function writeBrowserKind(authDir: string, kind: BrowserKind): void {
  if (!existsSync(authDir)) mkdirSync(authDir, { recursive: true, mode: 0o700 });
  writeFileSync(path.join(authDir, "observer-browser.json"), JSON.stringify({ kind }), { mode: 0o600 });
}

export async function openSocket(
  authDir: string,
  { fullHistory = false, browserKind }: { fullHistory?: boolean; browserKind?: BrowserKind } = {}
) {
  if (!existsSync(authDir)) mkdirSync(authDir, { recursive: true, mode: 0o700 });
  const kind = browserKind ?? readBrowserKind(authDir);
  const { state, saveCreds } = await useMultiFileAuthState(authDir);
  const version = getWaVersionOverride() ?? (await fetchLatestBaileysVersion()).version;
  let pendingWrite: Promise<void> = Promise.resolve();
  const sock: WASocket = makeWASocket({
    version,
    auth: { creds: state.creds, keys: makeCacheableSignalKeyStore(state.keys, logger) },
    logger,
    printQRInTerminal: false,
    // Navegador reconhecido pelo WhatsApp: com nome livre ("descontos-bot
    // observer") o código de pareamento era recusado no celular. Tipo
    // "Desktop" + syncFullHistory pede o histórico completo no pareamento.
    // Não usar Browsers.macOS/windows: com syncFullHistory o Baileys declara
    // a subplataforma DARWIN/WIN32 e o servidor encerra a conexão (428) antes
    // de gerar código ou QR (medido em 2026-11-04).
    // "chrome" existe porque o celular recusou o código de pareamento com o
    // tipo Desktop; pelo QR o Desktop é aceito.
    browser: Browsers.ubuntu(kind === "chrome" ? "Chrome" : "Desktop"),
    // Não marca "online": o celular continua recebendo as notificações.
    markOnlineOnConnect: false,
    syncFullHistory: fullHistory,
    // Só o pareamento processa histórico. Na coleta, com histórico ligado o
    // Baileys segura os eventos em buffer até a sincronização de estado terminar,
    // ela expira ("init queries: Timed Out") e as mensagens pendentes nunca
    // chegam ao messages.upsert (medido em 2026-11-04: 85 recibos, 0 mensagens).
    shouldSyncHistoryMessage: () => fullHistory,
  });
  sock.ev.on("creds.update", () => {
    pendingWrite = pendingWrite.then(() => saveCreds()).catch((err) => {
      console.error(`[observer-once] falha ao gravar credenciais: ${err}`);
    });
  });
  const flush = () => pendingWrite;
  return { sock, flush, registered: Boolean(state.creds.registered) };
}

export function statusCode(error: unknown): number | undefined {
  return (error as Boom | undefined)?.output?.statusCode;
}

async function unlinkCurrentSession(authDir: string): Promise<void> {
  // Remove o aparelho da lista do celular antes de parear de novo.
  const { sock, flush } = await openSocket(authDir);
  await new Promise<void>((resolve) => {
    const timer = setTimeout(resolve, 60_000);
    sock.ev.on("connection.update", async ({ connection }) => {
      if (connection === "open") {
        try {
          await sock.logout("re-pareamento do observer");
          console.log("[observer-once] aparelho anterior desvinculado do celular.");
        } catch (err) {
          console.error(`[observer-once] não foi possível desvincular (remova no celular): ${err}`);
        }
        clearTimeout(timer);
        resolve();
      }
      if (connection === "close") {
        clearTimeout(timer);
        resolve();
      }
    });
  });
  await flush();
  sock.end(undefined);
  rmSync(authDir, { recursive: true, force: true });
}

async function pair(options: Options): Promise<number> {
  const authDir = getObserverAuthDir();
  if (isRegistered(authDir)) {
    if (!options.reset) {
      console.log("[observer-once] já pareado. Use --reset para desvincular e parear de novo.");
      return 0;
    }
    await unlinkCurrentSession(authDir);
  }
  if (existsSync(authDir)) {
    // Tentativa anterior interrompida deixa credenciais pela metade; com elas o
    // servidor fecha a conexão na hora e nenhum código/QR é gerado.
    rmSync(authDir, { recursive: true, force: true });
    console.log("[observer-once] tentativa anterior incompleta descartada.");
  }

  // Histórico entregue no pareamento: o WhatsApp manda uma vez só, então tudo
  // dos grupos da allowlist é guardado aqui (o resto é descartado na hora).
  const config = getObserverConfig();
  const allowed = new Set(config.groupJids);
  const collected = new Map<string, ObservedMessage>();
  const subjects = new Map<string, string>();
  const capture = Boolean(options.out) && allowed.size > 0;
  const sinceMs = options.since?.getTime() ?? 0;
  let historyChunks = 0;
  let historyDone = false;
  let lastHistoryAt = 0;

  let attempts = 0;
  let exitCode: number = EXIT_TIMEOUT;
  const deadline = Date.now() + options.maxMinutes * 60_000;
  while (Date.now() < deadline && attempts < 4) {
    attempts += 1;
    writeBrowserKind(authDir, options.browserKind);
    const { sock, flush, registered } = await openSocket(authDir, { fullHistory: true, browserKind: options.browserKind });
    const result = await new Promise<number | "restart">((resolve) => {
      let codeRequested = false;
      let opened = false;
      const timer = setTimeout(() => resolve(opened ? 0 : EXIT_TIMEOUT), Math.max(1, deadline - Date.now()));
      const idleCheck = setInterval(() => {
        if (!opened) return;
        const idleFor = Date.now() - Math.max(lastHistoryAt, 1);
        // Termina quando o celular sinaliza o fim do histórico e as mensagens
        // param, ou depois de um longo silêncio sem novos pacotes.
        if ((historyDone && idleFor >= options.idleSeconds * 1000) || idleFor >= Math.max(options.idleSeconds, 180) * 1000) {
          clearTimeout(timer);
          clearInterval(idleCheck);
          resolve(0);
        }
      }, 5_000);
      if (capture) {
        sock.ev.on("messaging-history.set", ({ messages, isLatest, progress, syncType }) => {
          historyChunks += 1;
          lastHistoryAt = Date.now();
          const recent = sinceMs
            ? (messages ?? []).filter((raw) => Number(raw?.messageTimestamp ?? 0) * 1000 >= sinceMs)
            : messages ?? [];
          const added = collectGroupMessages(recent as WAMessage[], subjects, collected, allowed);
          if (progress === 100 || isLatest) historyDone = true;
          console.log(
            `[observer-once] histórico: pacote ${historyChunks} (tipo ${syncType ?? "?"}, ${progress ?? "?"}%) ` +
              `+${added} dos grupos monitorados, total ${collected.size}`
          );
        });
        sock.ev.on("messages.upsert", ({ messages }) => {
          if (collectGroupMessages(messages ?? [], subjects, collected, allowed)) lastHistoryAt = Date.now();
        });
      }
      sock.ev.on("connection.update", async ({ connection, lastDisconnect, qr }) => {
        if (qr && !registered) {
          if (options.phone && !codeRequested) {
            codeRequested = true;
            try {
              const code = await sock.requestPairingCode(options.phone);
              console.log("\nNo celular: WhatsApp > Aparelhos conectados > Conectar aparelho >");
              console.log("Conectar com número de telefone, e digite o código:\n");
              console.log(`    ${code.slice(0, 4)}-${code.slice(4)}\n`);
            } catch (err) {
              console.error(`[observer-once] não foi possível gerar o código: ${err}`);
            }
          } else if (!options.phone) {
            console.log("\nEscaneie em WhatsApp > Aparelhos conectados > Conectar aparelho:\n");
            qrcode.generate(qr, { small: true });
          }
        }
        if (connection === "open") {
          opened = true;
          lastHistoryAt = Date.now();
          console.log(`[observer-once] pareado e conectado como ${sock.user?.id?.split(":")[0]?.slice(0, 6)}…`);
          if (capture) {
            console.log("[observer-once] recebendo histórico: mantenha o WhatsApp aberto no celular.");
            try {
              const groups = await sock.groupFetchAllParticipating();
              for (const [jid, meta] of Object.entries(groups)) {
                if (allowed.has(jid) && meta.subject) subjects.set(jid, meta.subject);
              }
            } catch (err) {
              console.error(`[observer-once] não foi possível ler os nomes dos grupos: ${err}`);
            }
          } else {
            setTimeout(() => resolve(0), 20_000);
          }
        }
        if (connection === "close") {
          clearTimeout(timer);
          clearInterval(idleCheck);
          const code = statusCode(lastDisconnect?.error);
          console.log(`[observer-once] conexão fechada (código ${code ?? "?"}).`);
          // Depois de parear o servidor pede reinício (515): reabre com as credenciais novas.
          resolve(code === DisconnectReason.loggedOut ? EXIT_LOGGED_OUT : "restart");
        }
      });
    });
    await flush();
    sock.end(undefined);
    if (result === EXIT_LOGGED_OUT && !isRegistered(authDir)) {
      // Código recusado/expirado: recomeça do zero na próxima tentativa.
      rmSync(authDir, { recursive: true, force: true });
      console.log("[observer-once] pareamento recusado. Rode o comando de novo para gerar outro código.");
    }
    if (result === EXIT_TIMEOUT) console.log("[observer-once] tempo esgotado sem concluir o pareamento.");
    if (result !== "restart") {
      exitCode = result;
      break;
    }
  }

  if (capture && isRegistered(authDir)) {
    const messages = [...collected.values()]
      .map((message) => ({ ...message, group_subject: subjects.get(message.group_jid) || message.group_subject }))
      .sort((a, b) => Date.parse(a.sent_at) - Date.parse(b.sent_at));
    writeJsonAtomic(options.out, {
      enabled: true,
      messages,
      window: { kind: "pairing_history", history_chunks: historyChunks, history_done: historyDone },
    });
    const perGroup: Record<string, number> = {};
    for (const message of messages) perGroup[message.group_subject] = (perGroup[message.group_subject] ?? 0) + 1;
    console.log(`[observer-once] histórico gravado: ${messages.length} mensagens de ${Object.keys(perGroup).length} grupos.`);
    for (const [group, count] of Object.entries(perGroup)) console.log(`  ${count}\t${group}`);
  }
  return exitCode;
}

function isRegistered(authDir: string): boolean {
  // Pareamento por código marca `registered`; pelo QR o Baileys só grava `me`
  // e `account`. Um código recusado também deixa `me`, mas sem `account`.
  const credsPath = path.join(authDir, "creds.json");
  if (!existsSync(credsPath)) return false;
  try {
    const creds = JSON.parse(readFileSync(credsPath, "utf-8"));
    return Boolean(creds?.registered || (creds?.me?.id && creds?.account));
  } catch {
    return false;
  }
}

export function collectGroupMessages(
  raws: WAMessage[],
  subjects: Map<string, string>,
  into: Map<string, ObservedMessage>,
  allowed: Set<string>
): number {
  let added = 0;
  for (const raw of raws) {
    const jid = String(raw?.key?.remoteJid ?? "");
    if (!allowed.has(jid)) continue;
    const message = normalizeIncomingMessage(raw as never, subjects.get(jid));
    if (!message) continue;
    const key = `${message.group_jid}:${message.message_id}`;
    if (!into.has(key)) {
      into.set(key, message);
      added += 1;
    }
  }
  return added;
}

async function collect(options: Options): Promise<number> {
  const config = getObserverConfig();
  if (!config.enabled || config.groupJids.length === 0) {
    writeJsonAtomic(options.out, { enabled: false, messages: [] });
    console.log("[observer-once] observer desligado (WA_OBSERVER_ENABLED/WA_OBSERVER_GROUP_JIDS).");
    return 0;
  }
  const authDir = getObserverAuthDir();
  if (!isPaired(authDir)) {
    console.error("[observer-once] sessão não pareada: rode `observer_once.js pair` uma vez.");
    return EXIT_NOT_PAIRED;
  }

  const allowed = new Set(config.groupJids);
  const subjects = new Map<string, string>();
  const collected = new Map<string, ObservedMessage>();
  const startedAt = new Date();
  const deadline = Date.now() + options.maxMinutes * 60_000;
  let reconnects = 0;
  let exitCode: number = EXIT_TIMEOUT;

  while (Date.now() < deadline && reconnects < 3) {
    const { sock, flush } = await openSocket(authDir);
    let lastActivity = Date.now();
    let pendingDone = false;
    let drain: ReturnType<typeof setInterval> | undefined;
    let openedAt = 0;
    const outcome = await new Promise<"done" | "restart" | "logged_out" | "timeout">((resolve) => {
      const hardStop = setTimeout(() => finish("timeout"), Math.max(1, deadline - Date.now()));
      const idleCheck = setInterval(() => {
        // O sinal de fim das pendências nem sempre chega; um minuto conectado
        // sem mensagem nova também encerra.
        const settled = pendingDone || (openedAt > 0 && Date.now() - openedAt >= 60_000);
        if (settled && Date.now() - lastActivity >= options.idleSeconds * 1000) {
          finish("done");
        }
      }, 2_000);
      const finish = (value: "done" | "restart" | "logged_out" | "timeout") => {
        clearTimeout(hardStop);
        clearInterval(idleCheck);
        if (drain) clearInterval(drain);
        sock.ev.flush();
        resolve(value);
      };
      sock.ev.on("messages.upsert", ({ messages }) => {
        if (collectGroupMessages(messages ?? [], subjects, collected, allowed)) lastActivity = Date.now();
      });
      sock.ev.on("messaging-history.set", ({ messages }) => {
        if (collectGroupMessages(messages ?? [], subjects, collected, allowed)) lastActivity = Date.now();
      });
      sock.ev.on("connection.update", async ({ connection, lastDisconnect, receivedPendingNotifications, qr }) => {
        if (qr) {
          // Credenciais existem mas o servidor pediu QR: sessão foi desvinculada.
          finish("logged_out");
          return;
        }
        if (connection === "open") {
          lastActivity = Date.now();
          openedAt = Date.now();
          console.log("[observer-once] conectado; aguardando mensagens pendentes");
          // O Baileys pede um único lote de 100 pendências (offline_batch) e só
          // libera os eventos em buffer quando o servidor sinaliza o fim delas.
          // Com mais de 100 pendentes o fim não chega, e as mensagens processadas
          // (recibo já enviado) ficavam presas no buffer até a conexão fechar.
          // Pede os lotes seguintes e esvazia o buffer periodicamente.
          drain = setInterval(() => {
            if (pendingDone) return;
            sock.ev.flush();
            sock.sendNode({ tag: "ib", attrs: {}, content: [{ tag: "offline_batch", attrs: { count: "100" } }] }).catch(() => undefined);
          }, 8_000);
          try {
            const groups = await sock.groupFetchAllParticipating();
            for (const [jid, meta] of Object.entries(groups)) {
              if (allowed.has(jid) && meta.subject) subjects.set(jid, meta.subject);
            }
            // Só metadados (JID, nome, tamanho) de todos os grupos do número:
            // permite achar o JID de um grupo novo para a allowlist sem outra conexão.
            writeJsonAtomic(path.join(path.dirname(options.out), "grupos-participantes.json"), {
              atualizado_em: new Date().toISOString(),
              grupos: Object.entries(groups)
                .map(([jid, meta]) => ({ jid, nome: meta.subject ?? "", membros: meta.participants?.length ?? null }))
                .sort((a, b) => a.nome.localeCompare(b.nome)),
            });
            for (const message of collected.values()) {
              message.group_subject = subjects.get(message.group_jid) || message.group_subject;
            }
          } catch (err) {
            console.error(`[observer-once] não foi possível ler os nomes dos grupos: ${err}`);
          }
        }
        if (receivedPendingNotifications && !pendingDone) {
          pendingDone = true;
          lastActivity = Date.now();
          console.log(`[observer-once] pendências recebidas; ${collected.size} mensagens até agora`);
        }
        if (connection === "close") {
          const code = statusCode(lastDisconnect?.error);
          console.log(`[observer-once] conexão fechada (código ${code ?? "?"}).`);
          finish(code === DisconnectReason.loggedOut ? "logged_out" : "restart");
        }
      });
    });
    await flush();
    // end() fecha o websocket sem logout: o aparelho vinculado continua válido.
    sock.end(undefined);
    if (outcome === "restart") {
      reconnects += 1;
      continue;
    }
    exitCode = outcome === "logged_out" ? EXIT_LOGGED_OUT : outcome === "done" ? 0 : EXIT_TIMEOUT;
    break;
  }

  const messages = [...collected.values()].sort((a, b) => Date.parse(a.sent_at) - Date.parse(b.sent_at));
  const perGroup: Record<string, number> = {};
  for (const message of messages) perGroup[message.group_subject] = (perGroup[message.group_subject] ?? 0) + 1;
  // Timeout com mensagens coletadas ainda é coleta útil: grava e sinaliza.
  writeJsonAtomic(options.out, {
    enabled: true,
    messages,
    window: { started_at: startedAt.toISOString(), finished_at: new Date().toISOString(), exit_code: exitCode },
  });
  console.log(`[observer-once] ${messages.length} mensagens de ${Object.keys(perGroup).length} grupos; saída=${exitCode}`);
  for (const [group, count] of Object.entries(perGroup)) console.log(`  ${count}\t${group}`);
  return exitCode;
}

async function main(): Promise<void> {
  let options: Options;
  try {
    options = parseArgs(process.argv.slice(2));
  } catch (err) {
    console.error(String(err instanceof Error ? err.message : err));
    process.exit(2);
  }
  const code = options.mode === "pair" ? await pair(options) : await collect(options);
  // Dá tempo para o websocket fechar e as chaves serem gravadas.
  setTimeout(() => process.exit(code), 1_500);
}

const invokedDirectly = process.argv[1] && path.resolve(process.argv[1]).endsWith(path.join("dist", "observer_once.js"));
if (invokedDirectly) {
  main().catch((err) => {
    console.error(`[observer-once] erro: ${err instanceof Error ? err.message : err}`);
    process.exit(1);
  });
}
