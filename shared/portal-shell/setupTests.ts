// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import "@testing-library/jest-dom";

// Minimal runtime config so SignIn and AuthCallback can mount. Values are placeholders and
// are never sent anywhere. Tests that need other values set their own.
(window as unknown as { runtimeConfig: unknown }).runtimeConfig = {
  cognitoUserPoolId: "<user-pool-id>",
  cognitoClientId: "testclientid00000001",
  cognitoDomain: "portal.example.invalid",
};
