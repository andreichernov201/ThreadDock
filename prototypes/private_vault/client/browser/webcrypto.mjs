// The HPKE package also supports Node. A browser build uses only native Web Crypto.
export const webcrypto = globalThis.crypto;
