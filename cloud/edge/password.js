import {scryptSync} from 'node:crypto';
export const SCRYPT = Object.freeze({N: 512, r: 8, p: 1, maxmem: 32 * 1024 * 1024});
export function passwordHash(password, salt) {
  return scryptSync(password, Buffer.from(salt, 'hex'), 64, SCRYPT).toString('hex');
}
