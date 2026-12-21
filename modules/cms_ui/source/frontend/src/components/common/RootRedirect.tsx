// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The `/` route: sends the user to the first item of their own nav
// (utils/landingRoute.ts). Rendered inside ProtectedRoute, so the user's
// groups are already decoded from the ID token when it runs.

import React from "react";
import { Navigate } from "react-router-dom";
import { useUserRole } from "../../auth/useUserRole";
import { landingRouteFor } from "../../utils/landingRoute";

export const RootRedirect: React.FC = () => {
  const role = useUserRole();
  return <Navigate to={landingRouteFor(role)} replace />;
};

export default RootRedirect;
