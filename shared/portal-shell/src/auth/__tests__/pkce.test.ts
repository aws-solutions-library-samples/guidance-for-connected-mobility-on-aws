// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * PKCE (RFC 7636) helper tests.
 *
 * Ported from the CS portal's PKCE tests.
 *
 * The S256 expectation is the test vector from RFC 7636 Appendix B itself, as a
 * literal. That matters: computing the expectation by calling the code under test
 * proves only that the function agrees with itself. An external, authoritative vector
 * proves it computes the algorithm the authorization server will compute.
 *
 * A second, independent re-derivation is included as well. It reaches the same answer
 * through raw Web Crypto without touching pkce.ts, so a bug in our base64url encoder
 * cannot hide behind a matching bug in our expectation.
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { base64urlEncode, computeCodeChallenge, randomBase64url } from "../pkce";
import { STORAGE_KEY_CODE_VERIFIER, STORAGE_KEY_OAUTH_STATE, beginFederateSignIn } from "../session";

// ---------------------------------------------------------------------------
// RFC 7636 Appendix B — the specification's own worked example.
// https://datatracker.ietf.org/doc/html/rfc7636#appendix-B
// ---------------------------------------------------------------------------

const RFC7636_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk";
const RFC7636_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM";

/**
 * Independent reference implementation of base64url(SHA-256(ascii)).
 *
 * Deliberately does NOT import from pkce.ts — it re-derives from raw Web Crypto so
 * this test cannot pass by two matching bugs.
 */
async function referenceChallenge(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(verifier)
  );
  const bytes = new Uint8Array(digest);
  return btoa(Array.from(bytes, (b) => String.fromCharCode(b)).join(""))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=/g, "");
}

// ---------------------------------------------------------------------------
// computeCodeChallenge — the S256 transformation
// ---------------------------------------------------------------------------

describe("computeCodeChallenge — S256", () => {
  it("matches RFC 7636 Appendix B's literal test vector", async () => {
    const challenge = await computeCodeChallenge(RFC7636_VERIFIER);
    expect(
      challenge,
      "The S256 challenge does not match RFC 7636 Appendix B. Cognito computes " +
        "base64url(SHA-256(verifier)) server-side and compares; a mismatch here means " +
        "every token exchange will be rejected as invalid_grant."
    ).toBe(RFC7636_CHALLENGE);
  });

  it("agrees with an independent Web Crypto re-derivation", async () => {
    const [ours, reference] = await Promise.all([
      computeCodeChallenge(RFC7636_VERIFIER),
      referenceChallenge(RFC7636_VERIFIER),
    ]);
    expect(ours).toBe(reference);
  });

  it("is base64url — no '+', '/', or '=' padding", async () => {
    // A base64 (not base64url) challenge is the classic PKCE bug: it round-trips
    // locally and fails only against the real authorization server.
    const challenge = await computeCodeChallenge(RFC7636_VERIFIER);
    expect(challenge).not.toMatch(/[+/=]/);
  });

  it("produces a 43-character challenge (256 bits, base64url, unpadded)", async () => {
    const challenge = await computeCodeChallenge(RFC7636_VERIFIER);
    expect(challenge).toHaveLength(43);
  });

  it("is deterministic for a given verifier", async () => {
    const a = await computeCodeChallenge(RFC7636_VERIFIER);
    const b = await computeCodeChallenge(RFC7636_VERIFIER);
    expect(a).toBe(b);
  });

  it("differs for different verifiers", async () => {
    const a = await computeCodeChallenge(RFC7636_VERIFIER);
    const b = await computeCodeChallenge(`${RFC7636_VERIFIER}x`);
    expect(a).not.toBe(b);
  });
});

// ---------------------------------------------------------------------------
// randomBase64url — verifier and state generation
// ---------------------------------------------------------------------------

describe("randomBase64url", () => {
  it("produces 43 characters from 32 bytes — inside RFC 7636's 43-128 range", () => {
    // RFC 7636 § 4.1: code_verifier is 43-128 characters. 32 random bytes is the
    // minimum that reaches 43 base64url characters.
    expect(randomBase64url(32)).toHaveLength(43);
  });

  it("emits only the RFC 7636 unreserved character set", () => {
    // RFC 7636 § 4.1 permits ALPHA / DIGIT / "-" / "." / "_" / "~".
    // base64url yields a subset: ALPHA / DIGIT / "-" / "_".
    for (let i = 0; i < 32; i++) {
      expect(randomBase64url(32)).toMatch(/^[A-Za-z0-9\-_]+$/);
    }
  });

  it("does not pad", () => {
    expect(randomBase64url(16)).not.toContain("=");
    expect(randomBase64url(32)).not.toContain("=");
  });

  it("returns a different value on each call", () => {
    // A verifier that repeats defeats PKCE: an intercepted code could be replayed
    // with a previously observed verifier.
    const seen = new Set<string>();
    for (let i = 0; i < 64; i++) {
      seen.add(randomBase64url(32));
    }
    expect(
      seen.size,
      "randomBase64url returned a duplicate across 64 calls — it is not drawing " +
        "from a cryptographic source."
    ).toBe(64);
  });

  it("two successive state values differ", () => {
    expect(randomBase64url(16)).not.toBe(randomBase64url(16));
  });
});

// ---------------------------------------------------------------------------
// base64urlEncode — the shared primitive
// ---------------------------------------------------------------------------

describe("base64urlEncode", () => {
  it("maps the base64 '+' and '/' alphabet to '-' and '_'", () => {
    // 0xFB 0xFF encodes to "+/8=" in standard base64 → "-_8" in base64url.
    expect(base64urlEncode(new Uint8Array([0xfb, 0xff]))).toBe("-_8");
  });

  it("strips padding", () => {
    expect(base64urlEncode(new Uint8Array([0x00]))).not.toContain("=");
  });

  it("round-trips a known byte sequence", () => {
    // "Hello" → "SGVsbG8"
    expect(base64urlEncode(new TextEncoder().encode("Hello"))).toBe("SGVsbG8");
  });
});

// ---------------------------------------------------------------------------
// Randomness source: crypto.getRandomValues only
// ---------------------------------------------------------------------------

describe("randomBase64url — draws its bytes from crypto.getRandomValues", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    sessionStorage.clear();
  });

  const fill = (start: number) =>
    (<T extends ArrayBufferView | null>(array: T): T => {
      const view = array as unknown as Uint8Array;
      for (let i = 0; i < view.length; i++) view[i] = (start + i) & 0xff;
      return array;
    }) as typeof crypto.getRandomValues;

  it("asks for a Uint8Array of the requested length and encodes exactly those bytes", () => {
    const spy = vi.spyOn(crypto, "getRandomValues").mockImplementation(fill(0xf0));
    const out = randomBase64url(32);
    expect(spy).toHaveBeenCalledTimes(1);
    const arg = spy.mock.calls[0][0];
    expect(arg).toBeInstanceOf(Uint8Array);
    expect((arg as Uint8Array).length).toBe(32);
    const expected = Uint8Array.from({ length: 32 }, (_, i) => (0xf0 + i) & 0xff);
    // Independent base64url of the known bytes, not via pkce.ts.
    const ref = btoa(String.fromCharCode(...expected)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");
    expect(out).toBe(ref);
  });

  it("beginFederateSignIn takes both the verifier and the state from it", async () => {
    let n = 0;
    const spy = vi
      .spyOn(crypto, "getRandomValues")
      .mockImplementation(((array: Uint8Array) => fill(n++ * 0x40)(array)) as typeof crypto.getRandomValues);
    await beginFederateSignIn({ cognitoClientId: "c", cognitoDomain: "auth.example.invalid" });
    const lengths = spy.mock.calls.map((c) => (c[0] as Uint8Array).length);
    expect(lengths).toEqual([32, 16]);
    const enc = (start: number, len: number) =>
      base64urlEncode(Uint8Array.from({ length: len }, (_, i) => (start + i) & 0xff));
    expect(sessionStorage.getItem(STORAGE_KEY_CODE_VERIFIER)).toBe(enc(0, 32));
    expect(sessionStorage.getItem(STORAGE_KEY_OAUTH_STATE)).toBe(enc(0x40, 16));
  });
});
