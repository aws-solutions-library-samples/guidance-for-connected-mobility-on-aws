// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * PKCE (Proof Key for Code Exchange, RFC 7636) helpers.
 *
 * Shared copy of the two portals' `auth/pkce.ts`. The two copies had the same code and
 * differed only in comments and quote style; see RECONCILE.md.
 *
 * Web Crypto only, no third-party dependency. Free of application concerns so the
 * algorithms can be tested against RFC 7636 Appendix B's published vector
 * (`__tests__/pkce.test.ts` asserts a literal rather than re-deriving it from this module).
 */

/**
 * Base64url-encode a byte array without padding (RFC 4648 § 5).
 *
 * The `-`/`_` alphabet and the missing `=` padding are both required. A standard base64
 * `code_challenge` works locally and is rejected only by the real authorization server.
 */
export const base64urlEncode = (bytes: Uint8Array): string =>
  btoa(String.fromCharCode(...bytes))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=/g, "");

/**
 * Generate a cryptographically random base64url string from `byteLength` bytes.
 *
 * Used for the PKCE `code_verifier` (32 bytes gives 43 characters, the minimum of RFC 7636
 * § 4.1's 43 to 128 range) and the OAuth `state` (16 bytes).
 *
 * `crypto.getRandomValues` only. A non-cryptographic generator must never be used here: a
 * predictable verifier defeats PKCE and a predictable `state` defeats the CSRF check.
 */
export const randomBase64url = (byteLength: number): string =>
  base64urlEncode(crypto.getRandomValues(new Uint8Array(byteLength)));

/**
 * Compute `base64url(SHA-256(codeVerifier))`, the PKCE `code_challenge`.
 *
 * Async because `SubtleCrypto.digest` is. The `code_challenge_method` is always `S256`;
 * RFC 7636 also allows `plain`, which gives no protection and is never used here.
 */
export const computeCodeChallenge = async (codeVerifier: string): Promise<string> => {
  const data = new TextEncoder().encode(codeVerifier);
  const hashBuffer = await crypto.subtle.digest("SHA-256", data);
  return base64urlEncode(new Uint8Array(hashBuffer));
};
