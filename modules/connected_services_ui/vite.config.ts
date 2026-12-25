// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/// <reference types="vitest" />

import { fileURLToPath } from "node:url";

import react from "@vitejs/plugin-react";
import { defineConfig, searchForWorkspaceRoot, type Plugin } from "vite";
import viteTsconfigPaths from "vite-tsconfig-paths";

/**
 * devRuntimeConfig — serve /runtime-config.js on the dev server ONLY.
 *
 * `index.html` loads `<script src="/runtime-config.js">`, and in a deployed
 * environment that file is written by `ConnectedServicesUiStack`'s dedicated
 * no-cache BucketDeployment. Nothing produces it locally, so before T9.1 the
 * 404 was harmless — no code read `window.runtimeConfig` during boot.
 *
 * T9.1 changed that: an unauthenticated visitor now renders `SignIn`, which
 * calls `getRuntimeConfig()` to build the Hosted UI authorize URL. With the
 * file missing, `npm start` throws at boot instead of showing a sign-in screen,
 * which breaks local UI iteration — the whole point of running the dev server.
 *
 * Why a dev-server middleware rather than the two obvious alternatives:
 *
 *  - **Not a `public/runtime-config.js`.** Vite copies `public/` into `dist/`,
 *    so a placeholder would become a real artifact competing with the stack's
 *    BucketDeployment. Whether the real values or the placeholder win would
 *    depend on upload ordering — and a portal silently running on placeholder
 *    Cognito config is DMS lesson F6 exactly.
 *  - **Not a fallback inside `getRuntimeConfig()`.** That function throws by
 *    design so a missing config fails loudly at boot rather than as a confusing
 *    auth failure later, and `src/__tests__/env.test.ts` asserts the throw.
 *    Weakening it to fix local dev would trade a real production guard for
 *    developer convenience.
 *
 * This middleware exists only in `configureServer`, so it runs for `vite` /
 * `vite preview` and contributes nothing to `vite build`. The values below are
 * deliberately non-functional: sign-in can be *rendered* locally, but the
 * redirect goes nowhere, because a working local Federate round-trip would need
 * a real client id and `http://localhost:5178/auth/callback` registered on the
 * shared pool — which is not something a dev server should require.
 */
function devRuntimeConfig(): Plugin {
  const body = `// Served by vite.config.ts devRuntimeConfig() — DEV ONLY, never built into dist/.
window.runtimeConfig = {
  "cognitoUserPoolId": "<local-dev-pool-id>",
  "cognitoClientId": "<local-dev-client-id>",
  "cognitoRegion": "us-west-2",
  "cognitoDomain": "local-dev.auth.invalid",
  "apiEndpoint": "https://api.example.invalid",
  "callbackOrigin": "http://localhost:5178"
};
`;
  return {
    name: "connected-services-dev-runtime-config",
    apply: "serve",
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        if (req.url?.split("?")[0] !== "/runtime-config.js") return next();
        res.setHeader("Content-Type", "application/javascript");
        res.setHeader("Cache-Control", "no-store");
        res.end(body);
      });
    },
  };
}

/**
 * The VSS 6.1 renames file (old path -> new path) has one copy in source,
 * `deployment/config/vss/renames-6.1.json` (spec 2026-12-07-vss-6-1-signal-alignment
 * D5/D8). `src/api/vssRenames.ts` imports it through this alias so the build, the
 * dev server and vitest all read the canonical file; no copy is committed under
 * `modules/`. Typed by `src/vss-renames.d.ts`.
 */
const VSS_RENAMES_PATH = fileURLToPath(
  new URL("../../deployment/config/vss/renames-6.1.json", import.meta.url),
);

export default defineConfig({
  plugins: [react(), viteTsconfigPaths(), devRuntimeConfig()],
  resolve: {
    alias: {
      "@vss/renames-6.1.json": VSS_RENAMES_PATH,
    },
  },
  build: {
    // Must output to dist/ — deployment/stacks/connected_services_ui_stack.py
    // reads the built artifact from modules/connected_services_ui/dist/.
    outDir: "dist",
    emptyOutDir: true,
    chunkSizeWarningLimit: 4000,
  },
  test: {
    globals: true,
    environment: "jsdom",
    setupFiles: "./setupTests.ts",
    pool: "threads",
    coverage: {
      provider: "v8",
      reporter: ["lcov", "text"],
      exclude: [
        "**/node_modules/**",
        "**/dist/**",
        "**/.{git,tmp}/**",
        "src/index.tsx",
      ],
    },
    exclude: ["**/node_modules/**", "**/dist/**", "**/.{git,tmp}/**"],
  },
  server: {
    port: 5178,
    host: true,
    open: true,
    // Setting fs.allow replaces Vite's default, so keep the workspace root and
    // add only the renames file, which sits outside this module.
    fs: {
      allow: [searchForWorkspaceRoot(fileURLToPath(new URL(".", import.meta.url))), VSS_RENAMES_PATH],
    },
  },
});
