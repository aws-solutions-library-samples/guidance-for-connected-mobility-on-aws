# Reconciling the two portals' auth code

Sources, read from the CMS worktree on 2026-12-17:

- CS portal: `modules/connected_services_ui/src/auth/{pkce,fetchInterceptor}.ts`, `src/auth.ts`,
  `src/components/{RequireAuth,SignIn,AuthCallback}.tsx`.
- Fleet console: `modules/cms_ui/source/frontend/src/auth/{pkce,fetchInterceptor}.ts` and the OAuth and password
  paths in `src/auth/SimpleAuthProvider.tsx`.

Rule applied: every check either side makes is kept. Where the two behave differently, the difference is an
option and the default is the safer side. Neither portal is changed by this directory; each portal adopts the
shell in a later task and passes the options that keep its current behaviour.

## `auth/pkce.ts`

| Hunk | CS portal | Fleet console | Shared copy | Why |
|---|---|---|---|---|
| Code | `base64urlEncode`, `randomBase64url`, `computeCodeChallenge` | Same three functions, same logic | Same logic | The copies differ only in comments, quote style, and one temporary `TextEncoder` variable. Nothing to reconcile in behaviour. |
| Comments | Long provenance block, RFC notes, warning about non-crypto PRNG | Two-line summary | Shorter CS comments, provenance dropped | The RFC and `getRandomValues` notes explain checks; the provenance names a repo history that does not apply here. |

## `auth/fetchInterceptor.ts`

| Hunk | CS portal | Fleet console | Shared copy | Why |
|---|---|---|---|---|
| Which bases are stamped | One: `simulationApiEndpoint`, through `getSimulationApiBase()` | Five runtime-config keys: `apiEndpoint`, `dataProcessingApiEndpoint`, `vsaApiEndpoint`, `simulationApiEndpoint`, `commandsApiEndpoint` | `bases: () => string[]`, required, read on every request | The base list is portal configuration. Required with no default, so a portal cannot stamp anything it did not name. |
| Base normalization | Trim and drop one trailing `/` (through `getSimulationApiBase`) | Raw values | Always trim and drop one trailing `/`; empty and whitespace bases ignored | The CS fix: a base with a stray space made the interceptor stamp nothing while the client still called it (silent 401). Applying it to the fleet bases only removes that failure. |
| Config not loaded | `getRuntimeConfig()` throws; caught, stamps nothing | `rc?.[key]`, stamps nothing | `bases()` that throws stamps nothing and does not throw | Same outcome on both sides. |
| Origin and path check | `matchesBase`: same origin, `/` path boundary, relative or malformed URL false | Identical `matchesBase` | Identical, exported | Both had it. Kept as is; mutant 2 shows a test fails without it. |
| Header form | `Bearer <idToken>` | Raw `<idToken>` | `headerScheme: "bearer" \| "raw"`, default `"bearer"` | Both forms are in production. The CS form has a measured HTTP 200 against the simulation API; the raw form has no measurement against that API. Neither portal's comment allows changing a form without a live probe, so the fleet console passes `"raw"` until one is done. |
| Token storage | `sessionStorage` only, read in `try/catch` | `localStorage`, then `sessionStorage`, no `try/catch` | `tokenStorage: "session" \| "local-then-session"`, default `"session"`; reads never throw | A token in `localStorage` outlives the tab. The fleet console needs `"local-then-session"` for its "remember me" sign-in. The `try/catch` is kept for both settings. |
| Token key | `STORAGE_KEY_ID_TOKEN` (`"idToken"`) | Literal `"idToken"` | `tokenKey`, default `"idToken"` | Same value; the option exists only so a portal with another key need not fork. |
| No-overwrite | `if (!headers.has("Authorization"))` | Same | Same | Both had it. |
| Installation | Module side effect on import, plus exported `installSimulationFetchInterceptor` | Module side effect on import, plus exported `installCmsFetchInterceptor` | No side effect. `installFetchInterceptor(options)` returns an uninstall function; `createAuthFetch` returns a wrapper without touching `window.fetch` | A shared library that patches `window.fetch` on import would install a second wrapper in any module that imports it. Each portal calls `installFetchInterceptor` once from its entry point, and keeps its own "entry point installs it" test. |
| 401 handling | None in the interceptor | None in the interceptor | None | Neither side handles 401 here. Expiry is handled by the route guard instead; see the "Expiry while mounted" row under the OAuth flow. |
| Token logging | None | None | None, guarded by `no-token-logging.test.ts` over every shell source file plus a behavioural console spy | The fleet console's test guarded `SimpleAuthProvider`; the shell has no equivalent file, so the test runs over all shell sources instead. |
| Portal-file guards | Section 7 parses `connected_services_ui_stack.py`; another test reads `index.tsx` | Section 7 parses `ui_stack.py`; another test reads component files | Not ported | They check a portal's own stack and entry point, not the shell. They stay in each portal. |

## OAuth flow (`auth/session.ts` from CS `auth.ts`, compared with `SimpleAuthProvider.tsx`)

The state check lives here, not in `pkce.ts`, in both portals.

| Hunk | CS portal | Fleet console | Shared copy | Why |
|---|---|---|---|---|
| State check | Fails closed on absent incoming, absent stored, or mismatch, before the token request | Same check | Same | Both had it. Mutant 1 shows seven tests fail without it. |
| Single use | Reads and removes state and verifier together before checking | Removes state, checks it, then reads and removes the verifier; a state mismatch leaves the verifier in storage | CS order | Discarding the verifier on every callback, accepted or not, is stricter. Tested. |
| Verifier missing | Throws | Shows an error | Throws | Same check. |
| Redirect URI | `<origin>/auth/callback` | `VITE_REDIRECT_URI` build variable, else `<origin>/auth/callback` | `callbackPath` option, default `/auth/callback`, must be a same-origin path (throws otherwise) | A build variable could point the code at another origin. A path cannot. |
| Token endpoint body | Non-JSON body throws; no `access_token` throws | `.json()` failure goes to a generic error | CS behaviour | Same outcome, clearer error. |
| Return path | `safeReturnPath`: starts with `/`, not `//` | Same inline check | Same, plus refuses `\` | Browsers read `/\host` as `//host`. Added check, tested. |
| Callback error text | Generic ("Sign-in could not be completed") | Names the cause ("invalid OAuth state") | Generic | Does not disclose the reason to whoever reached the URL. |
| Password sign-in storage | `sessionStorage` | `localStorage` when "remember me", else `sessionStorage` | `remember` option, default `false` (`sessionStorage`) | Same reasoning as `tokenStorage`. |
| Password sign-in logging | `console.error("signInWithPassword failed", err)` | Logged email, pool, client id and the error | `console.error("signInWithPassword failed", name)`: the error name only | An unknown SDK error object can carry request details; its name is enough to diagnose. |
| Sign-out | Clears `sessionStorage` keys | Clears both storages | Clears both storages (`clearAuthStorage`) | A token left in `localStorage` after sign-out would keep the session alive. |
| Group check | `isAuthorized` with CS groups built in, plus OTA-only rules | Role checks elsewhere | `isAuthorized(session, allowedGroups)`; an empty list admits nobody. Per-path rules are `RequireAuth`'s `pathPolicy` prop | Group names and the OTA rule are CS policy. The CS OTA test is ported as a `pathPolicy` test. |
| Expiry while mounted | `exp` checked only when `getSession` runs (each render of `RequireAuth`) | `SimpleAuthProvider` re-checks `exp` every 60 s, then signs out and shows a "Your session ended" notice | `RequireAuth` sets a timer for just after `exp` and re-renders, so the sign-in screen appears without a navigation. Storage is not cleared and no notice is shown | The fleet console's check is kept and runs at `exp` rather than up to 60 s later. The notice is not ported: a portal that wants it passes its own `signIn` element. Tested with fake timers. |
| Token without `exp` | Accepted with no expiry check (`getSession`) | Accepted (`!!token`) | Refused: no session | A token that never expires would stay valid in the tab forever. Cognito ID tokens always carry `exp`, so neither portal loses a real session. Security review p464 G2 S1. |

## Fleet console behaviours the shell does not copy

Found by the cycle 1 review. In each case the shell is the same or stricter, so adopting the shell changes what the
fleet console does. None is changed here; the row says which option, if any, keeps the fleet behaviour.

| Item | Fleet console | Shared copy | Option that keeps the fleet behaviour |
|---|---|---|---|
| (a) Password result without an ID token | `login()` accepts a result with only an access token and writes only `authToken` | `signInWithPassword` requires both tokens and fails otherwise | None. Without an ID token the interceptor stamps nothing and `RequireAuth` finds no session, so the fleet's case gives a signed-in screen whose API calls fail. |
| (b) Sign-in error text | Shows `err.message` from the SDK, which can tell whether an account exists | Maps errors to fixed messages ("Incorrect email or password.") | None. The fixed text avoids account enumeration. |
| (c) Cognito region | `region` prop on the provider | `cognitoRegion` in config, else the prefix of `cognitoUserPoolId`, else fails | Pass the same value as `cognitoRegion`. |
| (d) Hosted UI domain | Runtime config `cognitoDomain`, else the `VITE_COGNITO_DOMAIN` build variable | Runtime config only | None in the shell. The portal puts the domain in runtime config (or copies the build variable into the config object it passes). |
| (e) Single sign-on button with no domain | Hidden when no domain is configured | `SignIn` always shows it | Pass a custom `signIn` element to `RequireAuth`. |
| (f) Stale tokens on boot | Clears both storages when `authToken` has no `idToken`, or the token is expired or unparseable | `getSession` returns `null` and leaves storage as it is | None. The portal can call `clearAuthStorage()` from its entry point if it wants the old cleanup. An expired token left in storage is still stamped by the interceptor until it is replaced; the API rejects it. |
| (g) What counts as signed in | Access token present (`!!token`) | A valid, unexpired ID token | None. The ID token carries the groups and `exp` the guard checks. |
| (h) "Remember me" extras | Also writes `userEmail` and `rememberMe` to `localStorage` and pre-fills the form from them | `remember: true` writes only the two tokens; `SignIn` has no remember control | A custom `signIn` element that stores the email itself and calls `signInWithPassword` with `remember`, with `tokenStorage: "local-then-session"` on `RequireAuth` and the interceptor. `clearAuthStorage` does not remove the two extra keys. |
