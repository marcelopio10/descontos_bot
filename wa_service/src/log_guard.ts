/**
 * libsignal (dependência do Baileys) imprime o objeto inteiro da sessão em
 * console.info/warn ("Closing session:", "Opening session:", ...), com as
 * chaves privadas em texto. Os logs do observer vão para arquivos em logs/,
 * então só o texto da mensagem é mantido: argumentos que são objetos somem.
 */
const SESSION_NOISE = /session/i;

function guard(original: (...args: unknown[]) => void): (...args: unknown[]) => void {
  return (...args: unknown[]) => {
    const first = args[0];
    if (typeof first === "string" && SESSION_NOISE.test(first) && args.slice(1).some((arg) => typeof arg === "object" && arg !== null)) {
      original(first.trim());
      return;
    }
    original(...args);
  };
}

console.info = guard(console.info.bind(console));
console.warn = guard(console.warn.bind(console));
console.log = guard(console.log.bind(console));

export {};
