import assert from 'node:assert/strict';
import { test } from 'node:test';

import { evolutionErrorMessage, evolutionImageFileName } from '../src/evolutionClient.js';

test('nome da imagem enviado à Evolution é sempre .jpg (ela reconverte para JPEG)', () => {
  assert.equal(evolutionImageFileName('D_Q_NP_2X_744777-MLA118142201652_102026-O.webp'), 'D_Q_NP_2X_744777-MLA118142201652_102026-O.jpg');
  assert.equal(evolutionImageFileName('61VS-qUdSiL._AC_UL320_.jpg'), '61VS-qUdSiL._AC_UL320_.jpg');
  assert.equal(evolutionImageFileName('offer.png'), 'offer.jpg');
  assert.equal(evolutionImageFileName(''), 'offer.jpg');
});

test('erro 500 da Evolution leva status e causa real do Prisma', () => {
  const payload = {
    status: 500,
    error: 'Internal Server Error',
    response: {
      message: "\nInvalid `this.prismaRepository.integrationSession.findFirst()` invocation in\n/evolution/dist/main.js:316:73385\n\n  313   '[]'::jsonb\n→ 316 ${e}`,this.logger\nCan't reach database server at `postgres:5432`\n\nPlease make sure your database server is running at `postgres:5432`.",
    },
  };
  const message = evolutionErrorMessage(500, payload);
  assert.match(message, /^Evolution API HTTP 500: Internal Server Error — /);
  assert.match(message, /Can't reach database server at `postgres:5432`/);
  assert.ok(message.length < 450);
});

test('erro sem response.message mantém o detalhe e o status', () => {
  assert.equal(
    evolutionErrorMessage(400, { error: 'Bad Request' }),
    'Evolution API HTTP 400: Bad Request',
  );
  assert.equal(evolutionErrorMessage(502, {}), 'Evolution API HTTP 502: erro sem detalhe');
});

test('response.message em lista (validação) vira trecho legível', () => {
  const message = evolutionErrorMessage(400, {
    error: 'Bad Request',
    response: { message: ['number must be a string'] },
  });
  assert.equal(message, 'Evolution API HTTP 400: Bad Request — number must be a string');
  assert.equal(
    evolutionErrorMessage(400, {
      error: 'Bad Request',
      response: { message: [{ exists: false, number: '5500000000000' }] },
    }),
    'Evolution API HTTP 400: Bad Request — {"exists":false,"number":"5500000000000"}',
  );
});
