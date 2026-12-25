// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/// <reference types="vitest" />

import react from "@vitejs/plugin-react";

import * as path from "path";

import { defineConfig } from "vite";
import viteTsconfigPaths from "vite-tsconfig-paths";
import polyfillNode from "rollup-plugin-polyfill-node";
import commonjs from "@rollup/plugin-commonjs";

export default defineConfig({
  plugins: [react(), viteTsconfigPaths()],
  build: {
    outDir: "build",
    chunkSizeWarningLimit: 4000,
    minify: 'terser',
    terserOptions: {
      keep_classnames: /Command$/,
      keep_fnames: true
    },
    rollupOptions: {
      plugins: [polyfillNode()],
    },
    commonjsOptions: {
      include: [/node_modules/],
      transformMixedEsModules: true,
      requireReturnsDefault: 'auto',
      esmExternals: true
    }
  },
  resolve: {
    alias: [
      { find: "@", replacement: path.resolve(__dirname, "./src") },
      { find: "os", replacement: "os-browserify/browser" },
      { find: "process", replacement: "process/browser" },
      { find: "stream", replacement: "stream-browserify" },
      { find: "util", replacement: "util/" },
      { find: "path", replacement: "path-browserify" },
      { find: "buffer", replacement: "buffer/" },
      { find: "crypto", replacement: "crypto-browserify" },
      { find: "balanced-match", replacement: "balanced-match/index.js" },
      // @aws/amazon-location-utilities-auth-helper's ESM entry imports this package.
      // From 3.1xxx its `browser` field is an object keyed on the extensionless
      // "./dist-es/index", which Vite 7 doesn't apply to the package entry, so the
      // build took the Node index (ini/sso/login providers) and failed on `node:fs`
      // (p471). Anchored so only the bare specifier is rewritten.
      {
        find: /^@aws-sdk\/credential-providers$/,
        replacement: "@aws-sdk/credential-providers/dist-es/index.browser.js",
      },
    ],
  },
  define: {
    global: "globalThis",
    "process.env": {},
  },
  optimizeDeps: {
    include: [
      '@cloudscape-design/components',
      '@cloudscape-design/design-tokens',
      '@cloudscape-design/global-styles',
      '@aws-sdk/client-location',
      '@aws-sdk/client-cognito-identity',
      '@aws-sdk/credential-provider-cognito-identity',
      'react',
      'react/jsx-runtime',
      'react-dom',
      'react-router-dom',
      'react-oauth2-code-pkce',
      'react-is',
      'react-map-gl/maplibre',
      'maplibre-gl',
      'buffer',
      'process',
      'balanced-match',
      'prop-types'
    ],
    exclude: [
      '@cloudscape-design/board-components'
    ],
    esbuildOptions: {
      target: 'es2020'
    },
    force: true
  },
  esbuild: {
    target: 'es2020'
  },
  test: {
    globals: true,
    environment: "jsdom",
    setupFiles: "./setupTests.ts",
    // pool: "threads" — the default `forks` pool pays a cold module-transform
    // cost per worker process. For heavy import chains (VehicleDetailView.tsx is
    // ~1900 lines on top of a large Cloudscape graph) an ISOLATED single-file run
    // exceeds vitest's default 10s hook timeout, because nothing has warmed the
    // transform cache. A full-suite run amortises that cost across files and
    // passes either way — so this is a developer-iteration fix, not a CI fix.
    // Measured on the vehicle-detail directory: 9 files / 125 tests, 8.7s.
    // See issues/2026-09-02-campaign-alert-suite-hangs-on-import.
    pool: "threads",
    coverage: {
      provider: "v8",
      reporter: ["lcov", "text"],
      exclude: [
        "**/node_modules/**",
        "**/build/**",
        "**/.{git,tmp}/**",
        "**/interfaces/**",
        "src/__test__/**",
        "coverage/**",
        "test/*.js",
        "src/App.tsx",
        "src/index.tsx",
      ],
    },
    // scripts/tests/ holds node:test suites for the build scripts; vitest can't
    // bundle `node:test`, so collecting them failed the run. They run with
    // `yarn test:scripts` (node --test), in CI too (cms-ui-vitest).
    exclude: ["**/node_modules/**", "**/build/**", "**/.{git,tmp}/**", "scripts/tests/**"],
  },
  server: {
    port: 5177,
    host: true,
    open: true,
    fs: {
      strict: false
    }
  },
});
